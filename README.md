# NodeScope

A learning tool for the OPC UA protocol, written entirely in Python. NodeScope
bundles a practice OPC UA server and an explorer client in a single app, so you
can browse an address space, read and write variables, and watch values change
in real time — without needing a real PLC.

It serves a double purpose:

1. **A hands-on tool** for automation students to explore OPC UA (browse, read,
   write, subscribe) against a live server.
2. **Readable source code** meant to be read as course material — clarity is
   prioritized over optimization throughout.

## Status

NodeScope is under active, phased development. Implemented so far:

- **Practice OPC UA server** — a `Plant` object with simulated variables
  (`Temperature`, `Pressure`, `TestLed`, plus the writable `Setpoint` and
  `Pump`), each following a configurable simulation profile (constant, sine,
  ramp, random, toggle).
- **OPC UA client core** (`OpcUaManager`) — connect/disconnect, lazy browse,
  read, write with type coercion, and subscriptions, all UI-free and
  independently testable.
- **GUI** (NiceGUI, single asyncio event loop, no threads) with two tabs:
  - **Server** — start/stop the embedded practice server on any port, watch
    its variables update live, and create new variables at runtime (name,
    type, initial value, simulation profile, update interval). Dynamic
    variables exist only in memory and are gone on restart.
  - **Client** — connect to *any* OPC UA server (the embedded one or an
    external endpoint such as a real PLC), browse its address space with a
    lazy-loading tree, read node values on demand, and follow a live
    protocol log.

Still ahead: subscriptions feeding a live table and trend chart, a write
dialog, packaging into standalone executables, and — longer term — methods,
events/alarms, historization, and OPC UA security (certificates, signing and
encryption).

## Requirements

- Python ≥ 3.10
- [`asyncua`](https://github.com/FreeOpcUa/opcua-asyncio) — native-asyncio OPC UA stack
- [`NiceGUI`](https://nicegui.io/) in native mode (via the `pywebview`-based
  `nicegui[native]` extra)

Everything is installed inside a virtual environment — nothing touches the
host system.

## Getting started

```bash
pip install -r requirements.txt
```

Run the practice server on its own (useful for headless demos, e.g. on a
teacher's machine):

```bash
python server.py               # opc.tcp://0.0.0.0:4840
python server.py --port 4841   # alternative port
```

Run the GUI (Server + Client tabs in one app):

```bash
python client_gui.py                    # native window
python client_gui.py --browser          # serve at http://localhost:8080 instead
python client_gui.py --browser --port 9000
```

The Server tab lets you start the same practice server from inside the GUI —
you don't need to run `server.py` separately. Either way, communication
happens over real OPC UA/TCP, so any other OPC UA client (UaExpert, a script,
another NodeScope instance) can connect to it too.

## Project structure

```
NodeScope/
├── server.py            # Console wrapper for the practice server
├── client_gui.py         # GUI entry point (Server + Client tabs)
├── core/
│   ├── opcua_manager.py  # OpcUaManager — the OPC UA client logic
│   └── practice_server.py # PracticeServer — the embeddable practice server
└── requirements.txt
```

`core/` is UI-free by design: both classes can be driven from plain scripts,
which is how they're tested — no framework required to verify correctness.

## Design notes

- **One event loop.** NiceGUI, the embedded practice server, and the OPC UA
  client all share a single asyncio event loop — no threads, no queues.
- **Client and server, real OPC UA in between.** Even when both run inside
  the same GUI process, they talk over `opc.tcp://` like any other OPC UA
  peer — nothing is short-circuited in-process.
- **Single error type per layer.** `OpcUaManager` and `PracticeServer` each
  raise one exception type; the GUI catches it in one place and turns it into
  a notification, so a misbehaving server can never hang the interface.
