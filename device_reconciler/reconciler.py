"""Offline reconciler for kubelet device manager state.

Feeds an ordered stream of observations (pods, Allocate responses,
device health, plugin restarts) into an in-memory state machine and
computes, for every device, which pod truly owns it.

Ownership rule (mirrors kubelet checkpoint semantics): among the live
pods holding an Allocate record for a device, the *earliest* response
wins. Later live holders are duplicates; records belonging to dead pods
are orphans.
"""

from typing import Dict, Iterable, List, Optional

from .models import (
    Action,
    ActionType,
    AllocateResponse,
    AllocationRecord,
    Device,
    DeviceHealth,
    DuplicateAllocation,
    OrphanAllocation,
    Pod,
    PodPhase,
    ReconciliationReport,
)


class Reconciler(object):
    def __init__(self):
        self.pods = {}  # type: Dict[str, Pod]
        self.devices = {}  # type: Dict[str, Device]
        self.allocations = {}  # type: Dict[str, List[AllocationRecord]]
        self.plugin_restarts = 0

    # ------------------------------------------------------------------
    # Event ingestion
    # ------------------------------------------------------------------
    def add_pod(self, pod):
        self.pods[pod.uid] = pod

    def update_pod_phase(self, pod_uid, phase):
        pod = self.pods.get(pod_uid)
        if pod is None:
            raise KeyError("unknown pod %r" % pod_uid)
        pod.phase = phase

    def delete_pod(self, pod_uid):
        self.update_pod_phase(pod_uid, PodPhase.DELETED)

    def register_device(self, device):
        self.devices[device.device_id] = device

    def plugin_restarted(self, plugin_name, advertised_device_ids):
        """The plugin re-registered after a restart.

        Devices of this plugin that are missing from the re-advertised
        list are treated as no longer advertised (partial recovery or
        device disappeared from the node).
        """
        self.plugin_restarts += 1
        advertised = set(advertised_device_ids)
        for device in self.devices.values():
            if device.plugin_name == plugin_name:
                device.advertised = device.device_id in advertised
        for device_id in sorted(advertised):
            if device_id not in self.devices:
                self.devices[device_id] = Device(
                    device_id=device_id, plugin_name=plugin_name
                )

    def device_health_changed(self, device_id, health):
        device = self.devices.get(device_id)
        if device is None:
            raise KeyError("unknown device %r" % device_id)
        device.health = health

    def allocate(self, response):
        """Record an Allocate response. Late responses for old pods are
        kept in timestamp order at reconcile time, so a replayed
        pre-restart response cannot steal a device from its live owner.
        """
        for device_id in response.device_ids:
            if device_id not in self.devices:
                # Allocation references a device the plugin never
                # (re-)advertised: keep it, reconcile() will flag it.
                self.devices[device_id] = Device(
                    device_id=device_id,
                    plugin_name=response.plugin_name,
                    advertised=False,
                )
            records = self.allocations.setdefault(device_id, [])
            record = AllocationRecord(
                pod_uid=response.pod_uid,
                device_id=device_id,
                timestamp=response.timestamp,
            )
            for existing in records:
                if (
                    existing.pod_uid == record.pod_uid
                    and existing.timestamp == record.timestamp
                ):
                    break  # exact duplicate delivery, ignore
            else:
                records.append(record)

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------
    def reconcile(self):
        report = ReconciliationReport()
        for device_id in sorted(self.allocations):
            self._reconcile_device(device_id, report)
        return report

    def _pod(self, pod_uid):
        # type: (str) -> Optional[Pod]
        return self.pods.get(pod_uid)

    def _reconcile_device(self, device_id, report):
        device = self.devices[device_id]
        records = sorted(
            self.allocations[device_id], key=lambda r: (r.timestamp, r.pod_uid)
        )

        live = []  # type: List[AllocationRecord]
        seen_pods = set()
        for record in records:
            pod = self._pod(record.pod_uid)
            if pod is not None and pod.alive:
                if record.pod_uid not in seen_pods:
                    seen_pods.add(record.pod_uid)
                    live.append(record)
            else:
                reason = (
                    "pod %s was deleted or terminated"
                    if pod is not None
                    else "pod %s is unknown (checkpoint entry without pod)"
                )
                report.orphans.append(
                    OrphanAllocation(
                        device_id=device_id,
                        pod_uid=record.pod_uid,
                        reason=reason % record.pod_uid,
                    )
                )
                report.actions.append(
                    Action(
                        action_type=ActionType.RELEASE_DEVICE,
                        device_id=device_id,
                        pod_uid=record.pod_uid,
                        reason="stale allocation held by dead pod",
                    )
                )

        if not live:
            return

        owner = live[0]
        report.ownership[device_id] = owner.pod_uid

        if len(live) > 1:
            conflicting = [r.pod_uid for r in live[1:]]
            report.duplicates.append(
                DuplicateAllocation(
                    device_id=device_id,
                    owner_uid=owner.pod_uid,
                    conflicting_uids=conflicting,
                )
            )
            for pod_uid in conflicting:
                report.actions.append(
                    Action(
                        action_type=ActionType.REALLOCATE_POD,
                        device_id=device_id,
                        pod_uid=pod_uid,
                        reason=(
                            "device already owned by pod %s; "
                            "duplicate Allocate must be rolled back"
                            % owner.pod_uid
                        ),
                    )
                )

        if not device.allocatable:
            if not device.advertised:
                reason = "device no longer advertised after plugin restart"
            else:
                reason = "device reported unhealthy"
            report.actions.append(
                Action(
                    action_type=ActionType.MARK_DEVICE_UNHEALTHY,
                    device_id=device_id,
                    reason=reason,
                )
            )
            report.actions.append(
                Action(
                    action_type=ActionType.EVICT_POD,
                    device_id=device_id,
                    pod_uid=owner.pod_uid,
                    reason="owner holds a device that is not allocatable",
                )
            )

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------
    def load(self, pods=(), devices=(), allocate_responses=()):
        # type: (Iterable[Pod], Iterable[Device], Iterable[AllocateResponse]) -> None
        for device in devices:
            self.register_device(device)
        for pod in pods:
            self.add_pod(pod)
        for response in allocate_responses:
            self.allocate(response)
