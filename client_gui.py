"""NodeScope GUI (NiceGUI): two tabs, Server and Client.

* **Server tab** controls the embedded practice server (start/stop on a
  chosen port, live table of served variables, form to create dynamic
  variables with a simulation profile and per-variable interval).
* **Client tab** is the OPC UA explorer: connection bar, lazy-loading
  address-space tree, on-demand value reads, protocol log. It can point
  at the embedded server (opc.tcp://localhost:4840) or at any external
  one. Subscriptions, writes and trend charts arrive in Phase 5.

Everything runs in ONE asyncio event loop: NiceGUI's UI events, the
embedded asyncua server and the asyncua client all share it, so there
are no threads and no queues — an event handler simply ``await``s the
OPC UA operation it needs. Even though server and client live in the
same process, they talk real OPC UA over TCP: any external application
(UaExpert, a script, another NodeScope) can join in.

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

from core import (OpcUaManager, OpcUaManagerError, PracticeServer,
                  PracticeServerError)
from core.practice_server import DEFAULT_PORT, PROFILES, SUPPORTED_TYPES

DEFAULT_URL = "opc.tcp://localhost:4840"
ROOT_NODE_ID = "i=84"                # the standard OPC UA "Root" folder
PLACEHOLDER_SUFFIX = "::placeholder"  # marks fake "Loading ..." tree entries

manager = OpcUaManager()    # the Client tab's OPC UA client
practice = PracticeServer()  # the Server tab's embedded practice server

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
# Server tab handlers. Same error contract as the client: PracticeServer
# raises a single PracticeServerError type, turned into a red toast here.
# ---------------------------------------------------------------------------

VARIABLE_COLUMNS = [
    {"name": "name", "label": "Name", "field": "name", "align": "left"},
    {"name": "type", "label": "Type", "field": "type"},
    {"name": "value", "label": "Value", "field": "value"},
    {"name": "profile", "label": "Profile", "field": "profile"},
    {"name": "interval", "label": "Interval [s]", "field": "interval"},
    {"name": "writable", "label": "Writable", "field": "writable"},
]


async def refresh_variables() -> None:
    """Timer callback: pull current values into the variables table."""
    if not practice.running:
        return
    rows = []
    for row in await practice.variables_info():
        value = row["value"]
        rows.append({
            **row,
            "value": f"{value:.3f}" if isinstance(value, float) else str(value),
            "writable": "yes" if row["writable"] else "no",
        })
    variables_table.props["rows"] = rows


async def on_start_server() -> None:
    try:
        await practice.start(int(port_input.value))
    except PracticeServerError as exc:
        ui.notify(str(exc), type="negative")
        return
    await refresh_variables()
    ui.notify(f"Practice server running on port {practice.port}", type="positive")


async def on_stop_server() -> None:
    await practice.stop()
    variables_table.props["rows"] = []
    ui.notify("Practice server stopped", type="info")


async def on_add_variable() -> None:
    try:
        await practice.add_variable(
            variable_name_input.value,
            variable_type_select.value,
            variable_initial_input.value,
            profile=variable_profile_select.value,
            interval=variable_interval_input.value,
        )
    except PracticeServerError as exc:
        ui.notify(str(exc), type="negative")
        return
    ui.notify(f"Variable {variable_name_input.value.strip()!r} created",
              type="positive")
    variable_name_input.set_value("")
    await refresh_variables()


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

with ui.header().classes("items-center"):
    ui.label("NodeScope").classes("text-lg font-bold")
    ui.label("OPC UA practice server & explorer").classes("opacity-70")

with ui.tabs().classes("w-full") as tabs:
    server_tab = ui.tab("Server")
    client_tab = ui.tab("Client")

with ui.tab_panels(tabs, value=server_tab).classes("w-full"):

    # ------------------------- Server tab -------------------------
    with ui.tab_panel(server_tab):
        with ui.row().classes("w-full items-end"):
            port_input = ui.number("Port", value=DEFAULT_PORT,
                                   min=1, max=65535, precision=0)
            start_button = ui.button("Start server", on_click=on_start_server)
            stop_button = ui.button("Stop server", on_click=on_stop_server)
            server_status_label = ui.label().classes("italic pb-2")

        with ui.card().classes("w-full"):
            ui.label("Served variables").classes("font-bold")
            variables_table = ui.table(columns=VARIABLE_COLUMNS, rows=[],
                                       row_key="name").classes("w-full")

        with ui.card().classes("w-full"):
            ui.label("Add variable").classes("font-bold")
            ui.label("Dynamic variables live under Plant, are writable by "
                     "clients, and vanish when the server stops (they only "
                     "exist in memory).").classes("text-sm opacity-70")
            with ui.row().classes("w-full items-end"):
                variable_name_input = ui.input("Name")
                variable_type_select = ui.select(list(SUPPORTED_TYPES),
                                                 value="Double", label="Type")
                variable_initial_input = ui.input("Initial value", value="0")
                variable_profile_select = ui.select(list(PROFILES),
                                                    value="static",
                                                    label="Profile")
                variable_interval_input = ui.number("Interval [s]", value=1.0,
                                                    min=0.1, max=3600.0,
                                                    step=0.1)
                ui.button("Add", on_click=on_add_variable)

    # ------------------------- Client tab -------------------------
    with ui.tab_panel(client_tab):
        with ui.row().classes("w-full items-end"):
            url_input = ui.input("Server URL", value=DEFAULT_URL).classes("grow")
            connect_button = ui.button("Connect", on_click=on_connect)
            disconnect_button = ui.button("Disconnect", on_click=on_disconnect)
            status_label = ui.label().classes("italic pb-2")

        with ui.row().classes("w-full items-stretch"):
            with ui.card().classes("w-1/2"):
                ui.label("Address space").classes("font-bold")
                tree = ui.tree(tree_nodes, node_key="id",
                               on_expand=on_expand, on_select=on_select)

            with ui.card().classes("grow"):
                ui.label("Node details").classes("font-bold")
                details = ui.markdown("*Nothing selected.*")
                ui.button("Read again", on_click=read_selected)

        with ui.card().classes("w-full"):
            ui.label("Protocol log").classes("font-bold")
            protocol_log = ui.log(max_lines=200).classes("w-full h-48")

# The UI reflects manager/server state by *binding*, not manual refreshes:
status_label.bind_text_from(manager, "status_text")
connect_button.bind_enabled_from(manager, "connected", backward=lambda c: not c)
disconnect_button.bind_enabled_from(manager, "connected")
server_status_label.bind_text_from(practice, "status_text")
start_button.bind_enabled_from(practice, "running", backward=lambda r: not r)
stop_button.bind_enabled_from(practice, "running")

# The variables table has no OPC UA subscription (that is client-side
# machinery, Phase 5): a plain 1 s timer re-reads the served values.
ui.timer(1.0, refresh_variables)

# Feed the log widget straight from the manager (single event loop, so
# this callback always runs in the UI's own loop — no locking needed).
manager.on_log = protocol_log.push

# Close the OPC UA session and the embedded server when the app closes.
app.on_shutdown(manager.disconnect)
app.on_shutdown(practice.stop)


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
