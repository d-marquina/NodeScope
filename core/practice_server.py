"""PracticeServer: the NodeScope practice OPC UA server as a reusable class.

Two consumers share this class (project plan, section 3.1):

* the **Server tab** of the GUI, which embeds it in the very same asyncio
  event loop as NiceGUI and the OPC UA client (no threads, no queues);
* ``server.py``, a thin console wrapper for running it without any GUI.

Every variable — factory ones like Temperature and dynamic ones created at
runtime — is described by the same :class:`SimulatedVariable` record: a
*profile* (how the value evolves) plus an *update interval*. One single
simulation loop ticks twice a second and updates whichever variables are
due. Dynamic variables live in memory only: stopping the server wipes
them, exactly like a real server whose address space is built in RAM.

Profiles:

=========  =================  ==========================================
profile    allowed types      behaviour
=========  =================  ==========================================
static     any                never updated by the server (clients may
                              write it if the variable is writable)
sine       Double, Int32      initial + sine wave + a little noise
ramp       Double, Int32      sawtooth: initial -> initial+span, reset
random     Double, Int32      initial + gaussian noise
toggle     Boolean            flips between True and False
=========  =================  ==========================================
"""

import asyncio
import logging
import math
import random
from dataclasses import dataclass

from asyncua import Node, Server, ua

from .opcua_manager import coerce_value

logger = logging.getLogger("nodescope.practice_server")

NAMESPACE_URI = "http://nodescope.demo"
DEFAULT_PORT = 4840

TICK_INTERVAL = 0.5        # resolution of the simulation clock, seconds
MIN_INTERVAL = 0.1         # fastest per-variable update interval allowed
MAX_INTERVAL = 3600.0      # slowest per-variable update interval allowed

SINE_AMPLITUDE = 5.0       # height of the sine wave around the initial value
SINE_PERIOD = 60.0         # seconds for one full oscillation
SINE_NOISE = 0.2           # standard deviation of the noise added to sine
RAMP_SPAN = 2.0            # a ramp climbs this far above the initial value
RAMP_STEPS = 40            # ...in this many updates, then snaps back
RANDOM_SIGMA = 1.0         # standard deviation of the "random" profile

SUPPORTED_TYPES: dict[str, ua.VariantType] = {
    "Double": ua.VariantType.Double,
    "Boolean": ua.VariantType.Boolean,
    "Int32": ua.VariantType.Int32,
    "String": ua.VariantType.String,
}
NUMERIC_TYPES = ("Double", "Int32")
PROFILES = ("static", "sine", "ramp", "random", "toggle")


class PracticeServerError(Exception):
    """The only exception PracticeServer raises to its callers."""


@dataclass
class SimulatedVariable:
    """Bookkeeping for one served variable (factory or dynamic)."""

    node: Node
    name: str
    type_name: str      # key of SUPPORTED_TYPES
    profile: str        # key of PROFILES
    interval: float     # seconds between updates (ignored for "static")
    writable: bool
    initial: object     # baseline the profiles evolve around
    value: object       # last value the simulation wrote
    elapsed: float = 0.0  # simulated seconds lived (drives the sine phase)
    due_in: float = 0.0   # countdown until this variable's next update


class PracticeServer:
    """Owns the asyncua Server, its address space and the simulation."""

    def __init__(self) -> None:
        self._server: Server | None = None
        self._plant: Node | None = None
        self._namespace_index: int | None = None
        self._variables: dict[str, SimulatedVariable] = {}
        self._simulation_task: asyncio.Task | None = None

        # --- Observable state (the UI binds to these attributes) ---
        self.running: bool = False
        self.status_text: str = "Stopped"
        self.port: int = DEFAULT_PORT

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, port: int = DEFAULT_PORT) -> None:
        """Build the address space and start serving on ``port``."""
        if self.running:
            raise PracticeServerError("Server is already running")

        server = Server()
        await server.init()
        server.set_endpoint(f"opc.tcp://0.0.0.0:{port}")
        server.set_server_name("NodeScope Practice Server")
        self._server = server
        self._namespace_index = await server.register_namespace(NAMESPACE_URI)
        self._plant = await server.nodes.objects.add_object(
            self._namespace_index, "Plant"
        )
        await self._add_factory_variables()

        try:
            await server.start()
        except OSError as exc:
            # Typically "port already in use" — clean up and explain.
            await self._reset()
            raise PracticeServerError(
                f"Could not start on port {port} — is it already in use? ({exc})"
            )

        self._simulation_task = asyncio.create_task(self._run_simulation())
        self.running = True
        self.port = port
        self.status_text = f"Running on opc.tcp://0.0.0.0:{port}"
        logger.info("Practice server started on port %d", port)

    async def stop(self) -> None:
        """Stop serving and forget everything (dynamic variables too)."""
        if self._server is None:
            return
        if self._simulation_task is not None:
            self._simulation_task.cancel()
        try:
            await self._server.stop()
        except Exception as exc:  # noqa: BLE001 — shutdown must not fail
            logger.warning("Error while stopping server: %s", exc)
        await self._reset()
        logger.info("Practice server stopped")

    async def _reset(self) -> None:
        self._server = None
        self._plant = None
        self._namespace_index = None
        self._variables.clear()
        self._simulation_task = None
        self.running = False
        self.status_text = "Stopped"

    # ------------------------------------------------------------------
    # Variables
    # ------------------------------------------------------------------

    async def _add_factory_variables(self) -> None:
        """The classic Plant demo, expressed with the generic machinery."""
        await self._register("Temperature", "Double", 20.0,
                             profile="sine", interval=1.0, writable=False)
        await self._register("Pressure", "Double", 1.0,
                             profile="ramp", interval=1.0, writable=False)
        await self._register("TestLed", "Boolean", False,
                             profile="toggle", interval=3.0, writable=False)
        await self._register("Setpoint", "Double", 50.0,
                             profile="static", interval=1.0, writable=True)
        await self._register("Pump", "Boolean", False,
                             profile="static", interval=1.0, writable=True)

    async def add_variable(self, name: str, type_name: str, initial,
                           profile: str = "static",
                           interval: float = 1.0) -> None:
        """Create a variable under Plant at runtime (Server tab form).

        Dynamic variables are always client-writable — they exist for
        experimenting. They are NOT persisted: a server restart forgets
        them.
        """
        if not self.running:
            raise PracticeServerError("Start the server before adding variables")
        name = (name or "").strip()
        if not name:
            raise PracticeServerError("Variable name must not be empty")
        if name in self._variables:
            raise PracticeServerError(f"A variable named {name!r} already exists")
        if type_name not in SUPPORTED_TYPES:
            raise PracticeServerError(
                f"Unsupported type {type_name!r} (choose from "
                f"{', '.join(SUPPORTED_TYPES)})")
        if profile not in PROFILES:
            raise PracticeServerError(
                f"Unknown profile {profile!r} (choose from {', '.join(PROFILES)})")
        if profile in ("sine", "ramp", "random") and type_name not in NUMERIC_TYPES:
            raise PracticeServerError(
                f"Profile {profile!r} needs a numeric type (Double or Int32)")
        if profile == "toggle" and type_name != "Boolean":
            raise PracticeServerError("Profile 'toggle' needs type Boolean")
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            raise PracticeServerError(f"Invalid interval {interval!r}")
        if not MIN_INTERVAL <= interval <= MAX_INTERVAL:
            raise PracticeServerError(
                f"Interval must be between {MIN_INTERVAL} and {MAX_INTERVAL} seconds")
        try:
            initial = coerce_value(initial, SUPPORTED_TYPES[type_name])
        except (TypeError, ValueError):
            raise PracticeServerError(
                f"Initial value {initial!r} is not a valid {type_name}")

        await self._register(name, type_name, initial,
                             profile=profile, interval=interval, writable=True)
        logger.info("Added variable %s (%s, %s, every %.1fs)",
                    name, type_name, profile, interval)

    async def _register(self, name: str, type_name: str, initial, *,
                        profile: str, interval: float,
                        writable: bool) -> None:
        """Create the OPC UA node and start tracking it."""
        node = await self._plant.add_variable(
            self._namespace_index, name, initial, SUPPORTED_TYPES[type_name]
        )
        if writable:
            await node.set_writable()
        self._variables[name] = SimulatedVariable(
            node=node, name=name, type_name=type_name, profile=profile,
            interval=interval, writable=writable, initial=initial,
            value=initial, due_in=interval,
        )

    async def variables_info(self) -> list[dict]:
        """Current state of every variable, for the Server tab table."""
        info = []
        for var in self._variables.values():
            info.append({
                "name": var.name,
                "type": var.type_name,
                "value": await var.node.read_value(),
                "profile": var.profile,
                "interval": var.interval,
                "writable": var.writable,
            })
        return info

    # ------------------------------------------------------------------
    # Simulation
    # ------------------------------------------------------------------

    async def _run_simulation(self) -> None:
        """One loop for all variables: tick, update whoever is due."""
        while True:
            await asyncio.sleep(TICK_INTERVAL)
            for var in self._variables.values():
                if var.profile == "static":
                    continue
                var.due_in -= TICK_INTERVAL
                if var.due_in > 1e-9:
                    continue
                var.due_in = var.interval
                var.elapsed += var.interval
                var.value = self._next_value(var)
                await var.node.write_value(
                    ua.Variant(var.value, SUPPORTED_TYPES[var.type_name])
                )

    @staticmethod
    def _next_value(var: SimulatedVariable):
        """Compute a variable's next value according to its profile."""
        if var.profile == "sine":
            value = (float(var.initial)
                     + SINE_AMPLITUDE * math.sin(2 * math.pi * var.elapsed / SINE_PERIOD)
                     + random.gauss(0.0, SINE_NOISE))
        elif var.profile == "ramp":
            step = RAMP_SPAN / RAMP_STEPS
            value = float(var.value) + step
            if value >= float(var.initial) + RAMP_SPAN:
                value = float(var.initial)
        elif var.profile == "random":
            value = float(var.initial) + random.gauss(0.0, RANDOM_SIGMA)
        elif var.profile == "toggle":
            return not var.value
        else:  # pragma: no cover — "static" never reaches here
            return var.value
        return round(value) if var.type_name == "Int32" else value
