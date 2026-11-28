import unittest

from device_reconciler import (
    ActionType,
    AllocateResponse,
    Device,
    DeviceHealth,
    Pod,
    PodPhase,
    Reconciler,
)


def make_pod(uid, phase=PodPhase.RUNNING):
    return Pod(uid=uid, name="pod-%s" % uid, phase=phase)


def make_device(device_id, health=DeviceHealth.HEALTHY):
    return Device(device_id=device_id, plugin_name="gpu", health=health)


def alloc(pod_uid, device_ids, ts):
    return AllocateResponse(
        pod_uid=pod_uid, device_ids=tuple(device_ids), timestamp=ts
    )


def action_types(report, device_id=None):
    return [
        a.action_type
        for a in report.actions
        if device_id is None or a.device_id == device_id
    ]


class TestSteadyState(unittest.TestCase):
    def test_single_owner_no_actions(self):
        rec = Reconciler()
        rec.load(
            pods=[make_pod("p1")],
            devices=[make_device("gpu0")],
            allocate_responses=[alloc("p1", ["gpu0"], ts=1.0)],
        )
        report = rec.reconcile()
        self.assertEqual(report.ownership, {"gpu0": "p1"})
        self.assertEqual(report.duplicates, [])
        self.assertEqual(report.orphans, [])
        self.assertEqual(report.actions, [])


class TestPluginRestart(unittest.TestCase):
    def setUp(self):
        self.rec = Reconciler()
        self.rec.load(
            pods=[make_pod("old"), make_pod("new")],
            devices=[make_device("gpu0"), make_device("gpu1")],
            allocate_responses=[alloc("old", ["gpu0"], ts=1.0)],
        )

    def test_full_recovery_preserves_ownership(self):
        self.rec.plugin_restarted("gpu", ["gpu0", "gpu1"])
        self.rec.allocate(alloc("new", ["gpu1"], ts=2.0))
        report = self.rec.reconcile()
        self.assertEqual(
            report.ownership, {"gpu0": "old", "gpu1": "new"}
        )
        self.assertEqual(report.actions, [])

    def test_partial_recovery_flags_missing_device(self):
        # Plugin comes back but only re-advertises gpu1.
        self.rec.plugin_restarted("gpu", ["gpu1"])
        report = self.rec.reconcile()
        self.assertEqual(report.ownership["gpu0"], "old")
        types = action_types(report, "gpu0")
        self.assertIn(ActionType.MARK_DEVICE_UNHEALTHY, types)
        self.assertIn(ActionType.EVICT_POD, types)

    def test_late_allocate_from_old_pod_does_not_steal_device(self):
        # After restart the freed-looking device is given to "new";
        # then the pre-restart Allocate for "old" is replayed late.
        self.rec.plugin_restarted("gpu", ["gpu0", "gpu1"])
        self.rec.allocate(alloc("new", ["gpu0"], ts=2.0))
        self.rec.allocate(alloc("old", ["gpu0"], ts=1.0))  # late replay
        report = self.rec.reconcile()
        # Earliest response wins: "old" keeps the device.
        self.assertEqual(report.ownership["gpu0"], "old")
        self.assertEqual(len(report.duplicates), 1)
        dup = report.duplicates[0]
        self.assertEqual(dup.owner_uid, "old")
        self.assertEqual(dup.conflicting_uids, ["new"])
        self.assertIn(ActionType.REALLOCATE_POD, action_types(report, "gpu0"))

    def test_late_allocate_for_deleted_pod_is_orphan(self):
        self.rec.delete_pod("old")
        self.rec.plugin_restarted("gpu", ["gpu0", "gpu1"])
        self.rec.allocate(alloc("new", ["gpu0"], ts=2.0))
        self.rec.allocate(alloc("old", ["gpu0"], ts=1.0))  # late replay
        report = self.rec.reconcile()
        self.assertEqual(report.ownership["gpu0"], "new")
        self.assertEqual(report.duplicates, [])
        self.assertEqual(len(report.orphans), 1)
        self.assertEqual(report.orphans[0].pod_uid, "old")
        self.assertIn(ActionType.RELEASE_DEVICE, action_types(report, "gpu0"))


class TestDuplicateAllocation(unittest.TestCase):
    def test_two_live_pods_same_device(self):
        rec = Reconciler()
        rec.load(
            pods=[make_pod("p1"), make_pod("p2")],
            devices=[make_device("gpu0")],
            allocate_responses=[
                alloc("p1", ["gpu0"], ts=1.0),
                alloc("p2", ["gpu0"], ts=2.0),
            ],
        )
        report = rec.reconcile()
        self.assertEqual(report.ownership["gpu0"], "p1")
        self.assertEqual(len(report.duplicates), 1)
        self.assertEqual(report.duplicates[0].conflicting_uids, ["p2"])
        reallocate = [
            a
            for a in report.actions
            if a.action_type is ActionType.REALLOCATE_POD
        ]
        self.assertEqual(len(reallocate), 1)
        self.assertEqual(reallocate[0].pod_uid, "p2")


class TestDeviceHealthAndDisappearance(unittest.TestCase):
    def test_unhealthy_device_evicts_owner(self):
        rec = Reconciler()
        rec.load(
            pods=[make_pod("p1")],
            devices=[make_device("gpu0")],
            allocate_responses=[alloc("p1", ["gpu0"], ts=1.0)],
        )
        rec.device_health_changed("gpu0", DeviceHealth.UNHEALTHY)
        report = rec.reconcile()
        types = action_types(report, "gpu0")
        self.assertIn(ActionType.MARK_DEVICE_UNHEALTHY, types)
        self.assertIn(ActionType.EVICT_POD, types)

    def test_allocate_for_vanished_device_is_flagged(self):
        rec = Reconciler()
        rec.load(pods=[make_pod("p1")], devices=[make_device("gpu0")])
        rec.plugin_restarted("gpu", ["gpu0"])
        # Allocate references a device the plugin never re-advertised.
        rec.allocate(alloc("p1", ["gpu9"], ts=1.0))
        report = rec.reconcile()
        self.assertIn(ActionType.EVICT_POD, action_types(report, "gpu9"))


class TestPodDeletionAndRebuild(unittest.TestCase):
    def test_deleted_pod_allocation_becomes_orphan(self):
        rec = Reconciler()
        rec.load(
            pods=[make_pod("p1")],
            devices=[make_device("gpu0")],
            allocate_responses=[alloc("p1", ["gpu0"], ts=1.0)],
        )
        rec.delete_pod("p1")
        report = rec.reconcile()
        self.assertEqual(report.ownership, {})
        self.assertEqual(len(report.orphans), 1)
        self.assertEqual(report.orphans[0].device_id, "gpu0")
        self.assertIn(ActionType.RELEASE_DEVICE, action_types(report, "gpu0"))

    def test_pod_rebuild_reuses_device_after_release(self):
        rec = Reconciler()
        rec.load(
            pods=[make_pod("p1")],
            devices=[make_device("gpu0")],
            allocate_responses=[alloc("p1", ["gpu0"], ts=1.0)],
        )
        rec.delete_pod("p1")
        rec.add_pod(make_pod("p2"))
        rec.allocate(alloc("p2", ["gpu0"], ts=2.0))
        report = rec.reconcile()
        self.assertEqual(report.ownership["gpu0"], "p2")
        self.assertEqual(report.duplicates, [])
        self.assertEqual(len(report.orphans), 1)
        self.assertEqual(report.orphans[0].pod_uid, "p1")
        self.assertIn(ActionType.RELEASE_DEVICE, action_types(report, "gpu0"))

    def test_failed_pod_releases_device(self):
        rec = Reconciler()
        rec.load(
            pods=[make_pod("p1")],
            devices=[make_device("gpu0")],
            allocate_responses=[alloc("p1", ["gpu0"], ts=1.0)],
        )
        rec.update_pod_phase("p1", PodPhase.FAILED)
        report = rec.reconcile()
        self.assertEqual(report.ownership, {})
        self.assertEqual(len(report.orphans), 1)


if __name__ == "__main__":
    unittest.main()
