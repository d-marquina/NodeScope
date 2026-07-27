"""OpcUaManager: all the OPC UA client logic of NodeScope in one class.

The manager wraps ``asyncua.Client`` and exposes *plain attributes*
(``connected``, ``status_text``, ``subscribed_rows``, ...) that the
NiceGUI layer can bind to directly. Nothing in this file imports the UI:
you can drive the whole class from a headless script, which is exactly
how it is tested.

Error-handling contract (see project plan, section 3.2):

* Every operation catches the expected low-level errors (``ua.UaError``,
  timeouts, socket errors), writes a line to the protocol log, and then
  raises a single exception type, :class:`OpcUaManagerError`, with a
  human-readable message. The UI catches that one type in one place and
  shows the message with ``ui.notify`` — so the UI can never hang or
  crash because of a misbehaving server.
* Timeouts are explicit everywhere, so no ``await`` can block forever.
"""

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime

from asyncua import Client, Node, ua

logger = logging.getLogger("nodescope.manager")

CONNECT_TIMEOUT = 5.0        # seconds allowed for the whole connect sequence
REQUEST_TIMEOUT = 4.0        # seconds allowed per OPC UA request
MAX_BROWSE_CHILDREN = 100    # protects the UI tree from huge address spaces
SUBSCRIPTION_PERIOD_MS = 500  # server publish interval for subscriptions
TREND_BUFFER_SIZE = 120      # samples kept per node (~60 s at 500 ms)
LOG_SIZE = 200               # protocol log lines kept in memory


class OpcUaManagerError(Exception):
    """The only exception OpcUaManager raises to its callers."""


def coerce_value(value, variant_type: ua.VariantType):
    """Convert ``value`` (possibly a string) to a Python value matching
    the OPC UA ``variant_type``.

    UI widgets produce strings ("21.5", "true"), so both the client's
    write dialog and the practice server's add-variable form funnel
    through this one function. Raises ValueError/TypeError on nonsense.
    """
    if variant_type == ua.VariantType.Boolean:
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "on", "yes")
        return bool(value)
    if variant_type in (ua.VariantType.Double, ua.VariantType.Float):
        return float(value)
    if variant_type in (
        ua.VariantType.SByte, ua.VariantType.Byte,
        ua.VariantType.Int16, ua.VariantType.UInt16,
        ua.VariantType.Int32, ua.VariantType.UInt32,
        ua.VariantType.Int64, ua.VariantType.UInt64,
    ):
        return int(value)
    if variant_type == ua.VariantType.String:
        return str(value)
    return value  # anything exotic is passed through as-is


class OpcUaManager:
    """Owns the OPC UA session and all state the UI observes."""

    def __init__(self) -> None:
        self.client: Client | None = None

        # --- Observable state (the UI binds to these attributes) ---
        self.connected: bool = False
        self.status_text: str = "Disconnected"
        # One dict per subscribed node, updated in place on every data
        # change: {node_id, name, value, timestamp, quality}
        self.subscribed_rows: list[dict] = []
        # node_id -> deque of (datetime, float) samples for the trend chart
        self.trend_buffers: dict[str, deque] = {}
        # Protocol log: newest lines are appended at the end
        self.log_lines: deque[str] = deque(maxlen=LOG_SIZE)
        # Optional hook the UI sets to receive each new log line live
        # (e.g. manager.on_log = ui_log.push). Kept as a plain callable
        # so this module stays free of any UI import.
        self.on_log: Callable[[str], None] | None = None

        # --- Internal bookkeeping for subscriptions ---
        self._subscription = None            # single asyncua subscription
        self._sub_handles: dict[str, int] = {}   # node_id -> monitored item
        self._node_names: dict[str, str] = {}    # node_id -> browse name

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    async def connect(self, url: str) -> None:
        """Open a session with the server at ``url``."""
        if self.connected:
            await self.disconnect()

        self.status_text = f"Connecting to {url} ..."
        client = Client(url, timeout=REQUEST_TIMEOUT)
        try:
            await asyncio.wait_for(client.connect(), CONNECT_TIMEOUT)
        except (ua.UaError, OSError, asyncio.TimeoutError, ValueError) as exc:
            self.status_text = "Connection failed"
            raise self._error(f"Could not connect to {url}", exc)

        self.client = client
        self.connected = True
        self.status_text = f"Connected to {url}"
        self._log(f"Connected to {url}")

    async def disconnect(self) -> None:
        """Close the session. Never raises: errors only go to the log."""
        if self.client is None:
            return
        try:
            if self._subscription is not None:
                await self._subscription.delete()
            await self.client.disconnect()
        except (ua.UaError, OSError, asyncio.TimeoutError) as exc:
            # The session is gone anyway; report and carry on.
            self._log(f"Error while disconnecting: {type(exc).__name__}: {exc}")
        finally:
            self.client = None
            self.connected = False
            self.status_text = "Disconnected"
            self._subscription = None
            self._sub_handles.clear()
            self._node_names.clear()
            self.subscribed_rows.clear()
            self.trend_buffers.clear()
            self._log("Disconnected")

    # ------------------------------------------------------------------
    # Browse / read / write
    # ------------------------------------------------------------------

    async def browse(self, node_id: str) -> list[dict]:
        """Return the children of ``node_id`` (for lazy tree loading).

        Each child is a dict: {node_id, name, node_class}. ``node_class``
        is a string such as "Object" or "Variable" — the UI uses it to
        decide which context-menu actions make sense for the node.
        """
        node = self._get_node(node_id)
        try:
            # The Browse service silently returns nothing for unknown
            # nodes, so read an attribute first: this raises a proper
            # BadNodeIdUnknown if the node does not exist.
            await node.read_browse_name()
            children = await node.get_children()
            if len(children) > MAX_BROWSE_CHILDREN:
                self._log(
                    f"Browse of {node_id}: showing first {MAX_BROWSE_CHILDREN} "
                    f"of {len(children)} children"
                )
                children = children[:MAX_BROWSE_CHILDREN]
            result = []
            for child in children:
                browse_name = await child.read_browse_name()
                node_class = await child.read_node_class()
                result.append({
                    "node_id": child.nodeid.to_string(),
                    "name": browse_name.Name,
                    "node_class": node_class.name,
                })
            return result
        except (ua.UaError, OSError, asyncio.TimeoutError) as exc:
            raise self._error(f"Browse of {node_id} failed", exc)

    async def read(self, node_id: str) -> dict:
        """Read one node: {node_id, value, type, timestamp, quality}."""
        node = self._get_node(node_id)
        try:
            data_value = await node.read_data_value(raise_on_bad_status=False)
        except (ua.UaError, OSError, asyncio.TimeoutError) as exc:
            raise self._error(f"Read of {node_id} failed", exc)

        variant = data_value.Value
        return {
            "node_id": node_id,
            "value": variant.Value,
            "type": variant.VariantType.name,
            "timestamp": data_value.SourceTimestamp,
            "quality": self._quality(data_value),
        }

    async def write(self, node_id: str, value) -> None:
        """Write ``value`` to a node, converting to the node's data type.

        Accepts real Python values *and* strings (the UI dialog produces
        strings), e.g. "21.5" for a Double or "true" for a Boolean.
        """
        node = self._get_node(node_id)
        try:
            variant_type = await node.read_data_type_as_variant_type()
            coerced = coerce_value(value, variant_type)
            await node.write_value(ua.Variant(coerced, variant_type))
        except (ua.UaError, OSError, asyncio.TimeoutError, ValueError, TypeError) as exc:
            raise self._error(f"Write to {node_id} failed", exc)
        self._log(f"Wrote {coerced!r} ({variant_type.name}) to {node_id}")

    # ------------------------------------------------------------------
    # Subscriptions
    # ------------------------------------------------------------------

    async def subscribe(self, node_id: str) -> None:
        """Start monitoring a node; updates arrive via data changes."""
        if node_id in self._sub_handles:
            self._log(f"Already subscribed to {node_id}")
            return
        node = self._get_node(node_id)
        try:
            # Remember the browse name so table rows are human-readable.
            browse_name = await node.read_browse_name()
            self._node_names[node_id] = browse_name.Name

            # All monitored items share one subscription, created lazily.
            # The manager itself is the handler: asyncua will call our
            # datachange_notification() method.
            if self._subscription is None:
                self._subscription = await self.client.create_subscription(
                    SUBSCRIPTION_PERIOD_MS, handler=self
                )
            handle = await self._subscription.subscribe_data_change(node)
        except (ua.UaError, OSError, asyncio.TimeoutError) as exc:
            raise self._error(f"Subscribe to {node_id} failed", exc)

        self._sub_handles[node_id] = handle
        self._log(f"Subscribed to {node_id}")

    async def unsubscribe(self, node_id: str) -> None:
        """Stop monitoring a node and drop its row and trend buffer."""
        handle = self._sub_handles.pop(node_id, None)
        if handle is None:
            return
        try:
            await self._subscription.unsubscribe(handle)
        except (ua.UaError, OSError, asyncio.TimeoutError) as exc:
            raise self._error(f"Unsubscribe from {node_id} failed", exc)
        finally:
            self.subscribed_rows[:] = [
                row for row in self.subscribed_rows if row["node_id"] != node_id
            ]
            self.trend_buffers.pop(node_id, None)
            self._node_names.pop(node_id, None)
        self._log(f"Unsubscribed from {node_id}")

    def datachange_notification(self, node: Node, value, data) -> None:
        """asyncua callback: a monitored node changed value.

        Runs inside the client's receive loop, so it must stay quick and
        must not await anything: it only updates in-memory state that the
        UI reads via binding.
        """
        node_id = node.nodeid.to_string()
        data_value = data.monitored_item.Value
        timestamp = data_value.SourceTimestamp or datetime.now()
        quality = self._quality(data_value)

        # Update the table row for this node (or create it on first change).
        for row in self.subscribed_rows:
            if row["node_id"] == node_id:
                row["value"] = value
                row["timestamp"] = timestamp.strftime("%H:%M:%S")
                row["quality"] = quality
                break
        else:
            self.subscribed_rows.append({
                "node_id": node_id,
                "name": self._node_names.get(node_id, node_id),
                "value": value,
                "timestamp": timestamp.strftime("%H:%M:%S"),
                "quality": quality,
            })

        # Numeric values also feed the trend chart (bool is excluded:
        # it is an int in Python, but charting True/False is unhelpful).
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            buffer = self.trend_buffers.setdefault(
                node_id, deque(maxlen=TREND_BUFFER_SIZE)
            )
            buffer.append((timestamp, float(value)))

        self._log(f"Data change: {node_id} = {value!r} [{quality}]")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_node(self, node_id: str) -> Node:
        """Common entry check for node operations."""
        if not self.connected or self.client is None:
            raise self._error(f"Operation on {node_id} failed",
                              OpcUaManagerError("not connected"))
        try:
            return self.client.get_node(node_id)
        except (ua.UaError, ValueError) as exc:
            # e.g. a malformed NodeId string like "banana"
            raise self._error(f"Invalid node id {node_id!r}", exc)

    @staticmethod
    def _quality(data_value: ua.DataValue) -> str:
        """OPC UA quality of a DataValue as text ("Good", "Bad...", ...).

        An absent status code means Good by convention.
        """
        status = data_value.StatusCode
        return status.name if status is not None else "Good"

    def _error(self, message: str, exc: Exception) -> OpcUaManagerError:
        """Log a failure and build the single error type callers see."""
        detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        self._log(f"ERROR - {message} ({detail})")
        logger.warning("%s (%s)", message, detail)
        return OpcUaManagerError(f"{message} ({detail})")

    def _log(self, message: str) -> None:
        """Append a timestamped line to the protocol log."""
        line = f"{datetime.now().strftime('%H:%M:%S')} {message}"
        self.log_lines.append(line)
        logger.debug(message)
        if self.on_log is not None:
            self.on_log(line)
