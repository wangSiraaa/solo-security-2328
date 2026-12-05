"""送验/复验系统端到端演示（三段流程）。

跑法：python3 inspection/harness.py

流程 1（齐全校样的普通复验）：
  真实受理号 → 批准时量测法 → 实领编号绑定 → 实测 → 桥接换算 → 实测色差/标尺/签结。
流程 2（换页攻击与标尺资格停用）：
  合法领单换成同色另一卷的页被拒；换回合法单；停用经办供应商标尺后核对可办范围。
流程 3（甲乙争当日唯一实测 + 当班换基准料）：
  甲旧快照 + 桥接（部分色位争议）、乙仅新测法认可、丙在桥接覆盖外；
  分别用“保留经证明历史标尺”与“当班采样重建”两套验收策略，
  让真实送验依结论办成或带缺证待续，绝不凭颜色近似替别人结案；回查受理号与机位。
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "src"))

from plant import Plant, PlantError, swatch_bytes, sha_hex
from client import TenantClient
from legacy_worktree import LegacyWorktree
from desk import InspectionDesk, ResponseDesk, DeskError

Q = 100_000


def hr(t):
    print("\n" + "=" * 78)
    print(t)
    print("=" * 78)


def show_evidence(report):
    for e in report["evidence"]:
        print(f"      - [{e['kind']}] {e['detail']}")


def expect_error(label, fn, code):
    try:
        fn()
    except (DeskError, PlantError) as e:
        print(f"  {label} -> 拒绝 {e.code}: {e.message}")
        assert e.code == code, (e.code, code)
        return
    raise AssertionError(f"{label} 应当被 {code} 拒绝却成功了")


# ---------------------------------------------------------------- 流程 1
def flow_one():
    hr("流程 1：一笔校样齐全的普通复验（回单含实测差异、标尺与签结）")
    plant = Plant()
    plant.register_tenant("甲", Q)
    a = TenantClient(plant, "甲")

    specs = [(1, "teal"), (2, "amber")]
    order = a.reserve("vol-a1", specs)
    a.upload_all(order, specs)
    req = order["request_id"]

    desk = InspectionDesk(plant, policy_name="retain_proven_history")
    resp = ResponseDesk(desk)
    # 答复台独立掌管：供应商厂区、标尺资格、测色设备
    resp.register_supplier("S-润色厂", "北区厂区")
    desk.register_ruler_scale("R1", "M-v1", drift_phase=0.0)
    desk.register_ruler_scale("R2", "M-v2", drift_phase=1.5708)
    resp.grant_ruler("S-润色厂", "R1", "M-v1", "旧基准料资格")
    resp.grant_ruler("S-润色厂", "R2", "M-v2", "新基准料资格")
    desk.register_bridge("B12", "R1", "R2", 0, 119, 80, 99)
    resp.register_machine("MC-1", "北区厂区", "S-润色厂", "R1", "M-v1")

    # 送验台把“确实曾在本户领出的页、批准量测法、实领编号”绑成一张送验单
    sub = desk.submit("甲", req, "vol-a1", 1, hue_index=30, machine_id="MC-1",
                      claimed_ruler_id="R1", claimed_method_id="M-v1")
    print("  送验单：", {k: sub[k] for k in
          ("submission_id", "request_id", "page_id", "claimed_method_id")})

    # 旧工作树：该页批准时在 R1/M-v1 下的历史读数快照（受理号/实领编号对得上）
    legacy = LegacyWorktree()
    desk.legacy = legacy
    r1 = desk._scale("R1", "M-v1")
    legacy.attach_snapshot(
        "甲", req, sub["page_id"], sub["sha"], "MC-1", "R1", "M-v1", 30,
        r1.reading(30, shot=0), taken_at=desk.day())

    desk.book_slot("MC-1", "甲", sub["submission_id"])
    # 当班换基准料：MC-1 当前以 R2/M-v2 出数
    resp.switch_ruler("MC-1", "R2", "M-v2")
    desk.take_reading(sub["submission_id"])

    report = desk.recheck(sub["submission_id"])
    print("  复验报告：state=%s 色差 ΔE=%.3f 容差内=%s 标尺链=%s"
          % (report["state"], report["delta_e"], report["within_tolerance"],
             report["ruler_path"]))
    show_evidence(report)
    assert report["state"] == "admitted" and report["within_tolerance"]

    signed = resp.signoff(sub["submission_id"], "S-润色厂", "校样齐全，正常签结")
    print("  实际签结：", signed)
    assert desk.submission_view(sub["submission_id"])["state"] == "signed_off"


# ---------------------------------------------------------------- 流程 2
def flow_two():
    hr("流程 2：换页攻击被拒 + 停用经办供应商标尺后核对可办范围")
    plant = Plant()
    plant.register_tenant("甲", Q)
    plant.register_tenant("乙", Q)
    a, b = TenantClient(plant, "甲"), TenantClient(plant, "乙")

    # 同色双户：两户各有一张同 spec（同 sha、同色位）的页，但分属不同受理号/实领编号
    spec = [(1, "teal")]
    order_a = a.reserve("vol-a2", spec); a.upload_all(order_a, spec)
    order_b = b.reserve("vol-b2", spec); b.upload_all(order_b, spec)
    pa, pb = a.page_provenance("vol-a2", 1), b.page_provenance("vol-b2", 1)
    print("  同色两页：甲受理号 %s 实领 %s；乙受理号 %s 实领 %s；sha 相同=%s"
          % (pa["request_id"], pa["page_id"], pb["request_id"], pb["page_id"],
             pa["sha"] == pb["sha"]))

    desk = InspectionDesk(plant, policy_name="retain_proven_history")
    resp = ResponseDesk(desk)
    resp.register_supplier("S-润色厂", "东区厂区")
    desk.register_ruler_scale("R2", "M-v2", drift_phase=1.5708)
    resp.grant_ruler("S-润色厂", "R2", "M-v2")
    # 两台同厂机位：MC-7 走完整合法复验；MC-8 用于停用资格后的范围核对
    resp.register_machine("MC-7", "东区厂区", "S-润色厂", "R2", "M-v2")
    resp.register_machine("MC-8", "东区厂区", "S-润色厂", "R2", "M-v2")

    # 攻击 1：甲拿乙的受理号给自己卷里的同色页挂单 -> 真实归属受理号不符
    expect_error("甲借乙受理号替结同色页",
                 lambda: desk.submit("甲", order_b["request_id"], "vol-a2", 1, 30,
                                     "MC-7", "R2", "M-v2"),
                 "page_not_from_this_order")
    # 攻击 2：乙直接在乙的作用域领甲的卷/页 -> 库房查无此页（跨户隔离）
    expect_error("乙跨户领甲的页",
                 lambda: desk.submit("乙", order_a["request_id"], "vol-a2", 1, 30,
                                     "MC-7", "R2", "M-v2"),
                 "no_such_page")

    # 换回合法领单：甲用自己真实受理号，受理成功，并在 MC-7 走完整复验+签结
    sub = desk.submit("甲", order_a["request_id"], "vol-a2", 1, 30,
                      "MC-7", "R2", "M-v2")
    print("  换回合法领单后受理：", sub["submission_id"], "state=", sub["state"])
    desk.book_slot("MC-7", "甲", sub["submission_id"])
    desk.take_reading(sub["submission_id"])
    rep = desk.recheck(sub["submission_id"])   # 同标尺 R2/M-v2，无需桥接直接可比
    print("  合法复验：state=%s ΔE=%.3f 依据=%s"
          % (rep["state"], rep["delta_e"], rep["reference_kind"]))
    resp.signoff(sub["submission_id"], "S-润色厂", "合法领单正常签结")
    print("  MC-7 送验已签结：", desk.submission_view(sub["submission_id"])["state"])

    # 第二张同户合法送验挂到 MC-8，先受理到 admitted，再停用经办标尺
    sub2 = desk.submit("甲", order_a["request_id"], "vol-a2", 1, 30,
                       "MC-8", "R2", "M-v2")
    desk.book_slot("MC-8", "甲", sub2["submission_id"])
    before = resp.allowed_scope("S-润色厂")
    print("  停用前可办：有效标尺=%s 可测量=%s 机位=%s"
          % (before["active_rulers"], before["can_measure"],
             [m["machine_id"] for m in before["machines"]]))
    resp.revoke_ruler("S-润色厂", "R2", "M-v2", "经办差错，停用")
    after = resp.allowed_scope("S-润色厂")
    print("  停用后可办：有效标尺=%s 已停用=%s 可测量=%s"
          % (after["active_rulers"], after["revoked_rulers"], after["can_measure"]))
    assert not after["can_measure"]

    # 两次各核对可办范围：实测入口与签结入口都因标尺资格停用被挡
    expect_error("资格停用后该机位再出读数",
                 lambda: desk.take_reading(sub2["submission_id"]),
                 "ruler_qualification_revoked")
    # 先把 sub2 推进到 admitted（临时恢复资格出数），再停用，验证签结入口独立拦截
    resp.grant_ruler("S-润色厂", "R2", "M-v2", "恢复以完成当班出数")
    desk.take_reading(sub2["submission_id"])
    desk.recheck(sub2["submission_id"])
    resp.revoke_ruler("S-润色厂", "R2", "M-v2", "再次停用")
    expect_error("资格停用后答复台签结",
                 lambda: resp.signoff(sub2["submission_id"], "S-润色厂"),
                 "ruler_qualification_revoked")


# ---------------------------------------------------------------- 流程 3
def _build_flow_three(policy_name):
    plant = Plant()
    for t in ("甲", "乙", "丙"):
        plant.register_tenant(t, Q)
    a, b, c = (TenantClient(plant, t) for t in ("甲", "乙", "丙"))

    # 甲两页（一个落桥接证明区 hue30，一个落争议区 hue90）；乙一页 hue60；丙 hue180（覆盖外）
    sa = [(1, "teal"), (2, "olive")]
    sb = [(1, "coral")]
    sc = [(1, "violet")]
    oa = a.reserve("vol-a3", sa); a.upload_all(oa, sa)
    ob = b.reserve("vol-b3", sb); b.upload_all(ob, sb)
    oc = c.reserve("vol-c3", sc); c.upload_all(oc, sc)

    legacy = LegacyWorktree()
    desk = InspectionDesk(plant, legacy=legacy, policy_name=policy_name)
    resp = ResponseDesk(desk)
    resp.register_supplier("S-当班厂", "中心厂区")
    desk.register_ruler_scale("R1", "M-v1", drift_phase=0.0)
    desk.register_ruler_scale("R2", "M-v2", drift_phase=1.5708)
    resp.grant_ruler("S-当班厂", "R1", "M-v1")
    resp.grant_ruler("S-当班厂", "R2", "M-v2")
    # 中间样片把 R1→R2 接上，但 80..99 区间自证误差重叠
    desk.register_bridge("B12", "R1", "R2", 0, 119, 80, 99)
    # 当天 MC-X 演示单 slot 争抢；MC-Y/MC-Z 同厂另两台，给争议/覆盖外页出数
    resp.register_machine("MC-X", "中心厂区", "S-当班厂", "R1", "M-v1")
    resp.register_machine("MC-Y", "中心厂区", "S-当班厂", "R1", "M-v1")
    resp.register_machine("MC-Z", "中心厂区", "S-当班厂", "R1", "M-v1")

    # 甲保有旧读数快照（换基准料前当班采样），乙丙只有新测法认可的范围
    r1 = desk._scale("R1", "M-v1")
    for vol, pn, hue in (("vol-a3", 1, 30), ("vol-a3", 2, 90)):
        prov = a.page_provenance(vol, pn)
        legacy.attach_snapshot("甲", oa["request_id"], prov["page_id"], prov["sha"],
                               "MC-X", "R1", "M-v1", hue, r1.reading(hue),
                               taken_at=desk.day())
    return plant, (a, b, c), (oa, ob, oc), desk, resp


def flow_three():
    hr("流程 3：甲乙争当日唯一实测 + 当班换基准料（两套验收策略对照）")
    for policy_name, zh in (("retain_proven_history", "策略一：保留经证明的历史标尺"),
                            ("rebuild_from_shift", "策略二：按当班采样重建可比范围")):
        print("\n  ---- %s（%s）----" % (zh, policy_name))
        plant, (a, b, c), (oa, ob, oc), desk, resp = _build_flow_three(policy_name)

        # 送验：甲两页、乙一页、丙一页（MC-X 演示单 slot 争抢；MC-Y 给其余页出数）
        s_a1 = desk.submit("甲", oa["request_id"], "vol-a3", 1, 30,
                           "MC-X", "R1", "M-v1")
        s_a2 = desk.submit("甲", oa["request_id"], "vol-a3", 2, 90,
                           "MC-Y", "R1", "M-v1")
        s_b = desk.submit("乙", ob["request_id"], "vol-b3", 1, 60,
                          "MC-X", "R1", "M-v1")
        s_c = desk.submit("丙", oc["request_id"], "vol-c3", 1, 180,
                          "MC-Z", "R1", "M-v1")

        # 甲乙争当天 MC-X 唯一一次实测：先到先得，后者拿不到 slot
        desk.book_slot("MC-X", "甲", s_a1["submission_id"])
        expect_error("乙同日争同一机位",
                     lambda: desk.book_slot("MC-X", "乙", s_b["submission_id"]),
                     "no_slot_available")

        # 当班换基准料（历史读数仍挂 R1，不被改写）；新测法只认可色位 0..159，
        # 丙页 hue180 在认可范围之外（乙是另一厂样片，也只有新测法认可的范围可用）
        resp.switch_ruler("MC-X", "R2", "M-v2", shift_range=(0, 159))
        resp.switch_ruler("MC-Y", "R2", "M-v2", shift_range=(0, 159))
        resp.switch_ruler("MC-Z", "R2", "M-v2", shift_range=(0, 159))
        print("  MC-X 标尺留痕：", [(h["ruler_id"], h["method_id"])
                                   for h in resp.ruler_history("MC-X")])
        desk.book_slot("MC-Y", "甲", s_a2["submission_id"])
        desk.book_slot("MC-Z", "丙", s_c["submission_id"])
        desk.take_reading(s_a1["submission_id"])
        desk.take_reading(s_a2["submission_id"])
        desk.take_reading(s_c["submission_id"])
        if policy_name == "rebuild_from_shift":
            # 重建策略：同一物理页在当班标尺下重新采样，建立当前测法可比范围
            desk.take_reading(s_a1["submission_id"], is_shift_sample=True)
            desk.take_reading(s_a2["submission_id"], is_shift_sample=True)
            desk.take_reading(s_c["submission_id"], is_shift_sample=True)

        for sub_id, label in ((s_a1["submission_id"], "甲页 hue30（桥接证明区）"),
                              (s_a2["submission_id"], "甲页 hue90（桥接争议区）"),
                              (s_c["submission_id"], "丙页 hue180（桥接覆盖外）")):
            rep = desk.recheck(sub_id)
            de = "无对标" if rep["delta_e"] is None else f"ΔE={rep['delta_e']:.3f}"
            print(f"  {label}: state={rep['state']} {de} 依据={rep['reference_kind']}")
            show_evidence(rep)

        # 乙的送验：当天没抢到机位、没有读数，两种策略下都只能带缺证待续
        rep_b = desk.recheck(s_b["submission_id"])
        print("  乙页 hue60（未取得当班 slot）: state=%s" % rep_b["state"])
        assert rep_b["state"] == "held" and rep_b["delta_e"] is None
        expect_error("乙缺证页禁止签结",
                     lambda: resp.signoff(s_b["submission_id"], "S-当班厂"),
                     "not_admissible")

        # 能办成的只有证据齐全的那张；其余保持 held，绝不替结
        ok = desk.submission_view(s_a1["submission_id"])
        assert ok["state"] == "admitted"
        if policy_name == "retain_proven_history":
            # 争议区：桥接自证误差重叠 -> 驳回换算；覆盖外：无桥接也无旧快照 -> 待续
            assert desk.submission_view(s_a2["submission_id"])["state"] == "held"
            assert desk.submission_view(s_c["submission_id"])["state"] == "held"
            signed = resp.signoff(s_a1["submission_id"], "S-当班厂",
                                  "桥接证明区间内，历史标尺可保留")
            print("  签结：", {k: signed[k] for k in
                  ("submission_id", "ruler_id", "delta_e")})
        else:
            # 重建策略：争议区可由当班重采样救回；认可范围外（丙 hue180）仍待续
            assert desk.submission_view(s_a2["submission_id"])["state"] == "admitted"
            assert desk.submission_view(s_c["submission_id"])["state"] == "held"
            resp.signoff(s_a1["submission_id"], "S-当班厂", "当班重采样重建后签结")
            resp.signoff(s_a2["submission_id"], "S-当班厂", "争议区间由当班采样重建")
        # 颜色近似也救不了缺证页：争议/覆盖外页签结一律被拒
        expect_error("缺证页禁止签结",
                     lambda: resp.signoff(s_c["submission_id"], "S-当班厂"),
                     "not_admissible")

        print("  回查受理号与实际用过的机位：")
        for row in desk.audit_trail():
            print("    受理号 %s 实领 %s 户=%s 预约机位=%s 实测机位=%s 状态=%s"
                  % (row["request_id"], row["page_id"], row["tenant"],
                     row["booked_machine"], row["machines_used"], row["state"]))


def main():
    flow_one()
    flow_two()
    flow_three()
    print("\n全部演示完成：同色不替结、换页被拒、缺证待续、签结留痕。")


if __name__ == "__main__":
    main()
