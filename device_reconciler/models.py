"""Data model for the device plugin state reconciler.

All types are plain dataclasses so the reconciler stays a deterministic,
offline state machine (Python 3.8 compatible).
"""

import enum
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


class PodPhase(enum.Enum):
    PENDING = "Pending"
    RUNNING = "Running"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    DELETED = "Deleted"


class DeviceHealth(enum.Enum):
    HEALTHY = "Healthy"
    UNHEALTHY = "Unhealthy"


@dataclass
class Pod:
    uid: str
    name: str
    namespace: str = "default"
    phase: PodPhase = PodPhase.RUNNING

    @property
    def alive(self):
        return self.phase not in (
            PodPhase.SUCCEEDED,
            PodPhase.FAILED,
            PodPhase.DELETED,
        )


@dataclass
class Device:
    device_id: str
    plugin_name: str
    health: DeviceHealth = DeviceHealth.HEALTHY
    advertised: bool = True

    @property
    def allocatable(self):
        return self.advertised and self.health is DeviceHealth.HEALTHY


@dataclass
class AllocateResponse:
    """One Allocate result as persisted in the kubelet device manager
    checkpoint. ``timestamp`` orders responses so late arrivals (e.g. an
    old response replayed after a plugin restart) can be detected.
    """

    pod_uid: str
    device_ids: Tuple[str, ...]
    timestamp: float
    plugin_name: str = "gpu"


@dataclass
class AllocationRecord:
    pod_uid: str
    device_id: str
    timestamp: float


class ActionType(enum.Enum):
    RELEASE_DEVICE = "release_device"
    EVICT_POD = "evict_pod"
    MARK_DEVICE_UNHEALTHY = "mark_device_unhealthy"
    REALLOCATE_POD = "reallocate_pod"


@dataclass
class Action:
    action_type: ActionType
    device_id: str
    pod_uid: Optional[str] = None
    reason: str = ""


@dataclass
class DuplicateAllocation:
    device_id: str
    owner_uid: str
    conflicting_uids: List[str] = field(default_factory=list)


@dataclass
class OrphanAllocation:
    device_id: str
    pod_uid: str
    reason: str = ""


@dataclass
class ReconciliationReport:
    # device_id -> pod_uid of the pod that truly owns the device.
    ownership: Dict[str, str] = field(default_factory=dict)
    duplicates: List[DuplicateAllocation] = field(default_factory=list)
    orphans: List[OrphanAllocation] = field(default_factory=list)
    actions: List[Action] = field(default_factory=list)
