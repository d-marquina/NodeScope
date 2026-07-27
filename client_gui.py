"""NodeScope client GUI (NiceGUI).

Phase 3 scope: connection bar, lazy-loading address-space tree, on-demand
value reads, protocol log and notifications. Subscriptions, writes and
trend charts arrive in Phase 4.

Everything runs in ONE asyncio event loop: NiceGUI's UI events and the
asyncua client share it, so there are no threads and no queues — an
event handler simply ``await``s the OPC UA operation it needs.

Run:

    python client_gui.py                   # native window (pywebview)
    python client_gui.py --browser         # no window: http://localhost:8080
    python client_gui.py --browser --port 9000

The tree is lazy (project plan, section 3.3): a freshly discovered node
gets a fake "Loading ..." child so the expand arrow shows up; the first
time the user expands it we browse the real children and replace the
placeholder. Nodes the server reports as childless lose the arrow.

A subtlety worth learning: the OPC UA address space is a *graph*, not a
tree — the same node may be referenced by several parents, so its NodeId
can appear at more than one place in our tree. Tree widgets need unique
keys per row, therefore each tree entry's ``id`` is its *path* of NodeIds
from the root ("i=84/i=85/ns=2;i=1"), while the real NodeId used for OPC
UA calls is kept separately in the entry's ``node_id`` field.
"""

import argparse

from nicegui import app, ui

from core import OpcUaManager, OpcUaManagerError

DEFAULT_URL = "opc.tcp://localhost:4840"
ROOT_NODE_ID = "i=84"                # the standard OPC UA "Root" folder
PLACEHOLDER_SUFFIX = "::placeholder"  # marks fake "Loading ..." tree entries

manager = OpcUaManager()

# ---------------------------------------------------------------------------
# Tree model (plain data, no UI): the ui.tree widget renders this list and
# every mutation becomes visible after tree.update(). Kept UI-free so the
# Phase 3 verification script can exercise the exact same code headless.
# ---------------------------------------------------------------------------

tree_nodes: list[dict] = []


def make_placeholder(parent_key: str) -> dict:
    """Fake child that gives an unexplored node its expand arrow."""
    return {
        "id": parent_key + PLACEHOLDER_SUFFIX,
        "node_id": None,
        "label": "Loading ...",
        "node_class": "Placeholder",
        "children": [],
    }


def to_tree_node(info: dict, parent_key: str) -> dict:
    """Convert one browse() result dict into a tree entry.

    ``id`` is the unique path key ("<parent path>/<node id>"); ``node_id``
    is the real OPC UA NodeId used for browse/read calls.
    """
    key = f"{parent_key}/{info['node_id']}" if parent_key else info["node_id"]
    return {
        "id": key,
        "node_id": info["node_id"],
        "label": info["name"],
        "node_class": info["node_class"],
        "children": [make_placeholder(key)],
        "loaded": False,
    }


def find_tree_node(nodes: list[dict], key: str) -> dict | None:
    """Depth-first search for a tree entry by its path key."""
    for node in nodes:
        if node["id"] == key:
            return node
        found = find_tree_node(node.get("children", []), key)
        if found is not None:
            return found
    return None


async def ensure_children_loaded(key: str) -> None:
    """Replace an entry's placeholder with its real children (once)."""
    node = find_tree_node(tree_nodes, key)
    if node is None or node.get("loaded"):
        return
    children = await manager.browse(node["node_id"])  # may raise
    node["children"] = [to_tree_node(child, node["id"]) for child in children]
    node["loaded"] = True


def reset_tree(show_root: bool) -> None:
    """Start over: either a single collapsed Root node, or nothing."""
    tree_nodes.clear()
    if show_root:
        tree_nodes.append(
            to_tree_node({"node_id": ROOT_NODE_ID, "name": "Root",
                          "node_class": "Object"}, parent_key="")
        )


# ---------------------------------------------------------------------------
# Event handlers. Every OPC UA call is wrapped in the same try/except:
# OpcUaManagerError is the single error type the core raises, and here is
# the single place where it becomes a red toast (project plan, section 3.2).
# ---------------------------------------------------------------------------

selection = {"node_id": None}  # node currently shown in the details panel


def refresh_tree() -> None:
    """Push the current tree model to the browser.

    NiceGUI 3.x only sends props it saw being *assigned*: mutating the
    ``tree_nodes`` list in place goes unnoticed. Re-assigning the public
    ``props`` entry marks it dirty and triggers the refresh.
    """
    tree.props["nodes"] = tree_nodes


async def on_connect() -> None:
    try:
        await manager.connect(url_input.value.strip())
    except OpcUaManagerError as exc:
        ui.notify(str(exc), type="negative")
        return
    reset_tree(show_root=True)
    refresh_tree()
    ui.notify("Connected", type="positive")


async def on_disconnect() -> None:
    await manager.disconnect()   # never raises
    reset_tree(show_root=False)
    refresh_tree()
    selection["node_id"] = None
    details.set_content("*Nothing selected.*")
    ui.notify("Disconnected", type="info")


async def on_expand(event) -> None:
    """Called with the list of ALL currently expanded tree keys."""
    try:
        for key in event.value:
            if not str(key).endswith(PLACEHOLDER_SUFFIX):
                await ensure_children_loaded(str(key))
    except OpcUaManagerError as exc:
        ui.notify(str(exc), type="negative")
    refresh_tree()


async def on_select(event) -> None:
    """Show details for the clicked node; auto-read if it is a Variable."""
    key = event.value
    node = find_tree_node(tree_nodes, str(key)) if key else None
    if node is None or node["node_class"] == "Placeholder":
        selection["node_id"] = None
        details.set_content("*Nothing selected.*")
        return
    selection["node_id"] = node["node_id"]
    if node["node_class"] == "Variable":
        await read_selected()
    else:
        details.set_content(
            f"**{node['node_id']}** has node class *{node['node_class']}* — "
            f"only Variables hold a value."
        )


async def read_selected() -> None:
    """Read the selected node and render the result in the details panel."""
    node_id = selection["node_id"]
    if node_id is None:
        ui.notify("Select a node in the tree first", type="warning")
        return
    try:
        reading = await manager.read(node_id)
    except OpcUaManagerError as exc:
        ui.notify(str(exc), type="negative")
        return
    details.set_content(
        f"| | |\n"
        f"|---|---|\n"
        f"| NodeId | `{reading['node_id']}` |\n"
        f"| Value | **{reading['value']!r}** |\n"
        f"| Type | {reading['type']} |\n"
        f"| Timestamp | {reading['timestamp']} |\n"
        f"| Quality | {reading['quality']} |\n"
    )


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

with ui.header().classes("items-center"):
    ui.label("NodeScope").classes("text-lg font-bold")
    ui.label("OPC UA explorer").classes("opacity-70")

with ui.row().classes("w-full items-end px-4"):
    url_input = ui.input("Server URL", value=DEFAULT_URL).classes("grow")
    connect_button = ui.button("Connect", on_click=on_connect)
    disconnect_button = ui.button("Disconnect", on_click=on_disconnect)
    status_label = ui.label().classes("italic pb-2")

# The UI reflects manager state by *binding*, not by manual refreshes:
status_label.bind_text_from(manager, "status_text")
connect_button.bind_enabled_from(manager, "connected", backward=lambda c: not c)
disconnect_button.bind_enabled_from(manager, "connected")

with ui.row().classes("w-full px-4 items-stretch"):
    with ui.card().classes("w-1/2"):
        ui.label("Address space").classes("font-bold")
        tree = ui.tree(tree_nodes, node_key="id",
                       on_expand=on_expand, on_select=on_select)

    with ui.card().classes("grow"):
        ui.label("Node details").classes("font-bold")
        details = ui.markdown("*Nothing selected.*")
        ui.button("Read again", on_click=read_selected)

with ui.card().classes("w-full mx-4"):
    ui.label("Protocol log").classes("font-bold")
    protocol_log = ui.log(max_lines=200).classes("w-full h-48")

# Feed the log widget straight from the manager (single event loop, so
# this callback always runs in the UI's own loop — no locking needed).
manager.on_log = protocol_log.push

# Close the OPC UA session when the window/app is closed.
app.on_shutdown(manager.disconnect)


if __name__ in {"__main__", "__mp_main__"}:
    parser = argparse.ArgumentParser(description="NodeScope client GUI")
    parser.add_argument(
        "--browser", action="store_true",
        help="serve in a browser instead of opening a native window "
             "(escape hatch when no OS webview is available)",
    )
    parser.add_argument(
        "--port", type=int, default=8080,
        help="HTTP port for --browser mode (default: 8080)",
    )
    args = parser.parse_args()

    ui.run(
        title="NodeScope",
        native=not args.browser,
        window_size=(1280, 800) if not args.browser else None,
        port=args.port,
        show=False,      # do not auto-open the user's browser
        reload=False,    # didactic simplicity: one process, no watcher
    )
