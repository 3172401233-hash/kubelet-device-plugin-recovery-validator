"""Device plugin state reconciler.

Recomputes the true owner of every device after device plugin restarts,
late Allocate responses, device health changes and Pod deletions.

This package is a pure, offline state machine: it never talks to a real
kubelet, apiserver or device plugin socket.
"""

from .models import (
    Action,
    ActionType,
    AllocateResponse,
    Device,
    DeviceHealth,
    Pod,
    PodPhase,
    ReconciliationReport,
)
from .reconciler import Reconciler

__all__ = [
    "Action",
    "ActionType",
    "AllocateResponse",
    "Device",
    "DeviceHealth",
    "Pod",
    "PodPhase",
    "ReconciliationReport",
    "Reconciler",
]
