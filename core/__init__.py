"""Core package for NodeScope.

All OPC UA logic lives here, completely UI-free: the classes in this
package can be exercised from plain scripts (see the project plan) and
are later bound to the NiceGUI interface.

* :class:`OpcUaManager` — the client side (Client tab).
* :class:`PracticeServer` — the practice server (Server tab, server.py).
"""

from .opcua_manager import OpcUaManager, OpcUaManagerError, coerce_value
from .practice_server import PracticeServer, PracticeServerError

__all__ = [
    "OpcUaManager",
    "OpcUaManagerError",
    "PracticeServer",
    "PracticeServerError",
    "coerce_value",
]
