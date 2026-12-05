"""送验/复验系统的性质断言。

覆盖：真实归属与换页攻击、证据策略（证明/争议/覆盖外/重建）、单 slot 与标尺资格、
旧工作树隔离、答复台签结闸门、同色双户撤页不牵连另一户。
"""

import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "src"))

from plant import Plant, PlantError, swatch_bytes, sha_hex
from client import TenantClient
from legacy_worktree import LegacyWorktree
from desk import InspectionDesk, ResponseDesk, DeskError
from colorimetry import RulerScale, BridgeProof, delta_e
from evidence_policy import RetainProvenHistoryPolicy, RebuildFromShiftPolicy

Q = 100_000


def make_world(policy="retain_proven_history", shift_range=(0, 159)):
    """两户同色页 + 一台可换基准料的机位 + 一座部分区间争议的桥接。"""
    plant = Plant()
    plant.register_tenant("甲", Q)
    plant.register_tenant("乙", Q)
    a, b = TenantClient(plant, "甲"), TenantClient(plant, "乙")
    legacy = LegacyWorktree()
    desk = InspectionDesk(plant, legacy=legacy, policy_name=policy)
    resp = ResponseDesk(desk)
    resp.register_supplier("S", "中心厂区")
    desk.register_ruler_scale("R1", "M-v1", drift_phase=0.0)
    desk.register_ruler_scale("R2", "M-v2", drift_phase=1.5708)
    resp.grant_ruler("S", "R1", "M-v1")
    resp.grant_ruler("S", "R2", "M-v2")
    desk.register_bridge("B12", "R1", "R2", 0, 119, 80, 99)
    resp.register_machine("MC", "中心厂区", "S", "R1", "M-v1")
    return plant, a, b, legacy, desk, resp, shift_range


def upload(client, volume, specs):
    order = client.reserve(volume, specs)
    client.upload_all(order, specs)
    return order


class ColorMathTest(unittest.TestCase):
    def test_same_page_differs_across_rulers(self):
        r1 = RulerScale("R1", "M-v1", 0.0)
        r2 = RulerScale("R2", "M-v2", 1.5708)
        # 同一物理色位，两标尺裸读数明显不同 -> 读出值相等不代表可比
        self.assertGreater(delta_e(r1.reading(30), r2.reading(30)), 1.5)

    def test_bridge_partial_coverage_and_dispute(self):
        bridge = BridgeProof("B", "R1", "R2", 0, 119, 80, 99)
        self.assertTrue(bridge.proven_at(30))
        self.assertTrue(bridge.disputed(90))
        self.assertFalse(bridge.proven_at(90))       # 争议区间驳回
        self.assertIsNone(bridge.residual_at(180))   # 覆盖外无关系


class ProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.plant, self.a, self.b, self.legacy, self.desk, self.resp, _ = make_world()
        self.oa = upload(self.a, "va", [(1, "teal")])
        self.ob = upload(self.b, "vb", [(1, "teal")])

    def test_equal_swatches_distinct_orders_and_page_ids(self):
        pa, pb = self.a.page_provenance("va", 1), self.b.page_provenance("vb", 1)
        self.assertEqual(pa["sha"], pb["sha"])               # 同色同 sha
        self.assertNotEqual(pa["request_id"], pb["request_id"])
        self.assertNotEqual(pa["page_id"], pb["page_id"])    # 实领编号各自独立

    def test_swap_other_order_same_hue_rejected(self):
        with self.assertRaises(DeskError) as cm:
            self.desk.submit("甲", self.ob["request_id"], "va", 1, 30,
                             "MC", "R1", "M-v1")
        self.assertEqual(cm.exception.code, "page_not_from_this_order")

    def test_cross_tenant_pickup_is_no_such_page(self):
        with self.assertRaises(PlantError) as cm:
            self.desk.submit("乙", self.oa["request_id"], "va", 1, 30,
                             "MC", "R1", "M-v1")
        self.assertEqual(cm.exception.code, "no_such_page")

    def test_legit_order_accepted_and_bound(self):
        sub = self.desk.submit("甲", self.oa["request_id"], "va", 1, 30,
                               "MC", "R1", "M-v1")
        prov = self.a.page_provenance("va", 1)
        self.assertEqual(sub["page_id"], prov["page_id"])
        self.assertEqual(sub["request_id"], self.oa["request_id"])

    def test_withdrawal_only_hits_owner_then_submission_chain_still_local(self):
        # 同色双户撤页：甲撤 teal，乙的归属与字节不变
        before = self.b.restore("vb")["pages"][0]
        self.a.delete_page("va", 1)
        after = self.b.restore("vb")["pages"][0]
        self.assertEqual(before["data"], after["data"])
        # 乙仍能凭自己受理号送验；甲的页已撤，送验查无此页
        sub_b = self.desk.submit("乙", self.ob["request_id"], "vb", 1, 30,
                                 "MC", "R1", "M-v1")
        self.assertEqual(sub_b["page_id"], after["page_id"])
        with self.assertRaises(PlantError):
            self.desk.submit("甲", self.oa["request_id"], "va", 1, 30,
                             "MC", "R1", "M-v1")


class PolicyRecheckTest(unittest.TestCase):
    def _attach_legacy(self, order, client, volume, pn, hue, desk):
        prov = client.page_provenance(volume, pn)
        r1 = desk._scale("R1", "M-v1")
        self.legacy.attach_snapshot(client.tenant, order["request_id"], prov["page_id"],
                                    prov["sha"], "MC", "R1", "M-v1", hue,
                                    r1.reading(hue), desk.day())
        return prov

    def test_retain_policy_proven_interval_admits(self):
        plant, a, b, legacy, desk, resp, rng = make_world("retain_proven_history")
        order = upload(a, "v", [(1, "teal")])
        self.legacy = legacy
        self._attach_legacy(order, a, "v", 1, 30, desk)
        sub = desk.submit("甲", order["request_id"], "v", 1, 30, "MC", "R1", "M-v1")
        desk.book_slot("MC", "甲", sub["submission_id"])
        resp.switch_ruler("MC", "R2", "M-v2", shift_range=rng)
        desk.take_reading(sub["submission_id"])
        rep = desk.recheck(sub["submission_id"])
        self.assertEqual(rep["state"], "admitted")
        self.assertEqual(rep["reference_kind"], "legacy_proven")
        self.assertTrue(rep["within_tolerance"])
        self.assertEqual(rep["ruler_path"], ["R1", "R2"])

    def test_retain_policy_disputed_interval_held(self):
        plant, a, b, legacy, desk, resp, rng = make_world("retain_proven_history")
        order = upload(a, "v", [(1, "olive")])
        self.legacy = legacy
        self._attach_legacy(order, a, "v", 1, 90, desk)
        sub = desk.submit("甲", order["request_id"], "v", 1, 90, "MC", "R1", "M-v1")
        desk.book_slot("MC", "甲", sub["submission_id"])
        resp.switch_ruler("MC", "R2", "M-v2", shift_range=rng)
        desk.take_reading(sub["submission_id"])
        rep = desk.recheck(sub["submission_id"])
        self.assertEqual(rep["state"], "held")
        self.assertTrue(any(e["kind"] == "disputed_gap" for e in rep["evidence"]))

    def test_retain_policy_uncovered_and_no_legacy_held(self):
        plant, a, b, legacy, desk, resp, rng = make_world("retain_proven_history")
        order = upload(a, "v", [(1, "violet")])  # hue180：桥接 0..119 之外
        sub = desk.submit("甲", order["request_id"], "v", 1, 180, "MC", "R1", "M-v1")
        desk.book_slot("MC", "甲", sub["submission_id"])
        resp.switch_ruler("MC", "R2", "M-v2", shift_range=rng)
        desk.take_reading(sub["submission_id"])
        rep = desk.recheck(sub["submission_id"])
        self.assertEqual(rep["state"], "held")
        self.assertTrue(any("桥接" in e["detail"] for e in rep["evidence"]))

    def test_rebuild_policy_shift_sample_admits_disputed_zone(self):
        plant, a, b, legacy, desk, resp, rng = make_world("rebuild_from_shift")
        order = upload(a, "v", [(1, "olive")])  # hue90 在保留策略下是争议区
        sub = desk.submit("甲", order["request_id"], "v", 1, 90, "MC", "R1", "M-v1")
        desk.book_slot("MC", "甲", sub["submission_id"])
        resp.switch_ruler("MC", "R2", "M-v2", shift_range=rng)
        desk.take_reading(sub["submission_id"], is_shift_sample=True)
        rep = desk.recheck(sub["submission_id"])
        self.assertEqual(rep["state"], "admitted")
        self.assertEqual(rep["reference_kind"], "shift_sample")

    def test_rebuild_policy_outside_shift_range_held(self):
        plant, a, b, legacy, desk, resp, rng = make_world(
            "rebuild_from_shift", shift_range=(0, 159))
        order = upload(a, "v", [(1, "violet")])  # hue180 超出认可区间
        sub = desk.submit("甲", order["request_id"], "v", 1, 180, "MC", "R1", "M-v1")
        desk.book_slot("MC", "甲", sub["submission_id"])
        resp.switch_ruler("MC", "R2", "M-v2", shift_range=(0, 159))
        desk.take_reading(sub["submission_id"], is_shift_sample=True)
        rep = desk.recheck(sub["submission_id"])
        self.assertEqual(rep["state"], "held")
        self.assertTrue(any("认可区间" in e["detail"] for e in rep["evidence"]))

    def test_color_proximity_alone_never_admits(self):
        # 无桥接、无旧快照、无当班重采样：即便两页同色，也只能 held
        plant, a, b, legacy, desk, resp, rng = make_world("retain_proven_history")
        order = upload(a, "v", [(1, "teal")])
        sub = desk.submit("甲", order["request_id"], "v", 1, 30, "MC", "R1", "M-v1")
        desk.book_slot("MC", "甲", sub["submission_id"])
        resp.switch_ruler("MC", "R2", "M-v2", shift_range=rng)
        desk.take_reading(sub["submission_id"])
        rep = desk.recheck(sub["submission_id"])
        self.assertEqual(rep["state"], "held")


class SlotAndQualificationTest(unittest.TestCase):
    def setUp(self):
        self.plant, self.a, self.b, self.legacy, self.desk, self.resp, _ = make_world()
        self.oa = upload(self.a, "va", [(1, "teal")])
        self.ob = upload(self.b, "vb", [(1, "teal")])
        self.sa = self.desk.submit("甲", self.oa["request_id"], "va", 1, 30,
                                   "MC", "R1", "M-v1")
        self.sb = self.desk.submit("乙", self.ob["request_id"], "vb", 1, 60,
                                   "MC", "R1", "M-v1")

    def test_one_machine_one_reading_per_day(self):
        self.desk.book_slot("MC", "甲", self.sa["submission_id"])
        with self.assertRaises(DeskError) as cm:
            self.desk.book_slot("MC", "乙", self.sb["submission_id"])
        self.assertEqual(cm.exception.code, "no_slot_available")

    def test_reading_requires_booked_slot(self):
        with self.assertRaises(DeskError) as cm:
            self.desk.take_reading(self.sb["submission_id"])
        self.assertEqual(cm.exception.code, "no_slot_booked")

    def test_revoked_ruler_blocks_reading_and_signoff(self):
        self.desk.book_slot("MC", "甲", self.sa["submission_id"])
        self.resp.revoke_ruler("S", "R1", "M-v1")
        with self.assertRaises(DeskError) as cm:
            self.desk.take_reading(self.sa["submission_id"])
        self.assertEqual(cm.exception.code, "ruler_qualification_revoked")
        scope = self.resp.allowed_scope("S")
        # R1 停用后该机位不能再出 R1 的数；但 R2 资格仍在，供应商整体仍可办
        self.assertIn("R1/M-v1", scope["revoked_rulers"])
        self.assertIn("R2/M-v2", scope["active_rulers"])
        self.assertTrue(scope["can_measure"])
        # 再停 R2：经办供应商标尺资格全停，整体不可办
        self.resp.revoke_ruler("S", "R2", "M-v2")
        self.assertFalse(self.resp.allowed_scope("S")["can_measure"])

    def test_signoff_gate_requires_admitted_tolerant_and_qualified(self):
        # 未复验的送验不能签结
        with self.assertRaises(DeskError) as cm:
            self.resp.signoff(self.sa["submission_id"], "S")
        self.assertEqual(cm.exception.code, "not_admissible")

    def test_full_admission_then_signoff_is_recorded(self):
        # 同标尺直测：slot -> 读数 -> 复验 admitted -> 答复台签结留痕
        sub = self.desk.submit("甲", self.oa["request_id"], "va", 1, 30,
                               "MC", "R1", "M-v1")
        self.desk.book_slot("MC", "甲", sub["submission_id"])
        self.desk.take_reading(sub["submission_id"])
        rep = self.desk.recheck(sub["submission_id"])
        self.assertEqual(rep["state"], "admitted")
        rec = self.resp.signoff(sub["submission_id"], "S")
        self.assertTrue(rec["signed"])
        self.assertEqual(self.desk.submission_view(sub["submission_id"])["state"],
                         "signed_off")
        records = self.resp.signoff_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["submission_id"], sub["submission_id"])
        # 回查受理号与实际用过的机位
        trail = self.desk.audit_trail("甲")
        row = [r for r in trail if r["submission_id"] == sub["submission_id"]][0]
        self.assertEqual(row["request_id"], self.oa["request_id"])
        self.assertEqual(row["machines_used"], ["MC"])


class LegacyIsolationTest(unittest.TestCase):
    def test_snapshot_tenant_isolated(self):
        legacy = LegacyWorktree()
        legacy.attach_snapshot("甲", "req-1", "pg-1", "sha-x", "MC", "R1", "M-v1",
                               30, {"L": 1, "a": 2, "b": 3}, 1)
        self.assertEqual(len(legacy.snapshots_for_page("甲", "pg-1")), 1)
        self.assertEqual(len(legacy.snapshots_for_page("乙", "pg-1")), 0)
        with self.assertRaises(Exception):
            legacy.get_snapshot("乙", "pg-1", "R1", "M-v1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
