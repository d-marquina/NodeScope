"""Core package for NodeScope.

All OPC UA client logic lives here, completely UI-free: the classes in
this package can be exercised from plain scripts (see the project plan,
Phase 2) and are later bound to the NiceGUI interface.
"""

from .opcua_manager import OpcUaManager, OpcUaManagerError

__all__ = ["OpcUaManager", "OpcUaManagerError"]
