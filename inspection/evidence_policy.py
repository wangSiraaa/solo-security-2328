"""复验系统的证据策略：什么样的实据足以合并或拒绝两段标尺换算。

每条策略只回答一件事：给定一次送验（页、声称色位、可查的桥接证明、旧快照、
当班采样），给出 **可接受 / 带缺证待续** 的裁决，并附上完整证据链。

不可变的底线（两条策略都遵守）：

1. 送验 paperwork 声称的预约号 / 实领编号必须与库房真实归属一致，且页确属本户
   ——这条在送验台入口先裁，策略只处理“可比口径”问题。
2. **颜色近似（读出值相等）不构成可比证据**：没有桥接证明 / 当班重采样，
   一律不能把一个标尺口径下的读数拿来替另一个标尺口径结案。
3. 每个结论都要能列出依据（用了哪座桥、残差多少、或缺哪份证），
   使一张真实送验要么依结论办成，要么带明确缺证待续，而不会被静默替结。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from colorimetry import BridgeProof, RulerScale, ColorError, delta_e, convert_reading


@dataclass
class EvidenceItem:
    kind: str                 # proven_bridge | disputed_gap | legacy_snapshot | shift_sample | same_ruler | missing
    detail: str
    payload: dict = field(default_factory=dict)


@dataclass
class AdmissionVerdict:
    admissible: bool
    held: bool                       # True = 带缺证待续（不是拒绝，是材料不齐）
    reference_lab: Optional[dict]    # 复核色差时应当对标的读数（正确口径下）
    reference_kind: str              # legacy_proven | shift_sample | direct
    ruler_path: list                 # 实际使用的标尺链（量测法留痕）
    evidence: list                   # list[EvidenceItem]

    def as_dict(self):
        return {
            "admissible": self.admissible,
            "held": self.held,
            "reference_kind": self.reference_kind,
            "ruler_path": self.ruler_path,
            "evidence": [{"kind": e.kind, "detail": e.detail, **e.payload}
                         for e in self.evidence],
        }


class EvidencePolicy:
    name = "base"

    def adjudicate(self, ctx):
        raise NotImplementedError


class RetainProvenHistoryPolicy(EvidencePolicy):
    """策略一：保留经证明的历史标尺。

    合并条件（两段换算 R1→R2 可合并）：
      * 存在覆盖该色位的桥接样片；且
      * 桥接在该色位的残差 <= 容差（proven_at）；且
      * 旧工作树里确有该页在 R1 下的历史读数快照（受理号/实领编号对得上）。
    拒绝 / 待续条件：
      * 桥接覆盖但区间争议（残差超差）-> 驳回该区间换算，held 待续；
      * 桥接不覆盖该色位 -> 无换算关系，held 待续；
      * 缺旧快照 -> 没有可保留的历史标尺，held 待续。
    """

    name = "retain_proven_history"

    def adjudicate(self, ctx):
        ev = []
        current: RulerScale = ctx["current_scale"]
        legacy_scale: Optional[RulerScale] = ctx.get("legacy_scale")
        bridges = ctx.get("bridges", [])
        hue = ctx["hue_index"]
        legacy_snapshot = ctx.get("legacy_snapshot")

        # 同标尺（同基准料、同量测法）：无需换算，直接可比
        if legacy_scale is not None and legacy_scale.ruler_id == current.ruler_id \
                and legacy_scale.method_id == current.method_id:
            ev.append(EvidenceItem("same_ruler",
                                   f"批准量测法 {current.method_id} 仍为当前标尺，无需换算"))
            return AdmissionVerdict(
                admissible=True, held=False,
                reference_lab=ctx["current_reading"], reference_kind="direct",
                ruler_path=[current.ruler_id], evidence=ev)

        bridge = self._pick_bridge(bridges, legacy_scale, current, hue)
        if legacy_snapshot is not None:
            ev.append(EvidenceItem(
                "legacy_snapshot",
                f"旧工作树快照 {legacy_snapshot['ruler_id']}/"
                f"{legacy_snapshot['method_id']} @ 受理号 {legacy_snapshot['request_id']}",
                {"request_id": legacy_snapshot["request_id"],
                 "page_id": legacy_snapshot["page_id"]}))
        else:
            ev.append(EvidenceItem("missing", "本户该页在旧标尺下无历史读数快照，"
                                               "无可保留的历史标尺"))

        if bridge is None:
            ev.append(EvidenceItem("missing",
                                   "无覆盖该色位的桥接证明，两段标尺换算不成立"))
            return AdmissionVerdict(False, True, None, "legacy_proven",
                                    [s.ruler_id for s in (legacy_scale,) if s], ev)

        if not bridge.proven_at(hue):
            ev.append(EvidenceItem(
                "disputed_gap",
                f"桥接 {bridge.bridge_id} 在色位 {hue} 残差 "
                f"{bridge.residual_at(hue):.2f} > 容差 {bridge.tolerance:.2f}，"
                "中间样片自证该区间误差重叠，驳回换算",
                {"bridge_id": bridge.bridge_id,
                 "residual": bridge.residual_at(hue)}))
            return AdmissionVerdict(
                False, True, None, "legacy_proven",
                [legacy_scale.ruler_id if legacy_scale else bridge.ruler_from,
                 bridge.ruler_to], ev)

        # 证据齐全：把旧快照读数经桥接换算到当前标尺口径，作为复核对标
        if legacy_snapshot is None or legacy_scale is None:
            return AdmissionVerdict(
                False, True, None, "legacy_proven",
                [bridge.ruler_from, bridge.ruler_to], ev)
        converted = convert_reading(legacy_snapshot["lab"], legacy_scale, current, hue)
        ev.append(EvidenceItem(
            "proven_bridge",
            f"桥接 {bridge.bridge_id} 在色位 {hue} 残差 "
            f"{bridge.residual_at(hue):.2f} <= 容差，历史标尺 {bridge.ruler_from}"
            f" -> {bridge.ruler_to} 换算成立",
            {"bridge_id": bridge.bridge_id,
             "residual": bridge.residual_at(hue)}))
        return AdmissionVerdict(
            admissible=True, held=False, reference_lab=converted,
            reference_kind="legacy_proven",
            ruler_path=[legacy_scale.ruler_id, bridge.ruler_to], evidence=ev)

    @staticmethod
    def _pick_bridge(bridges, legacy_scale, current, hue):
        for b in bridges:
            if not isinstance(b, BridgeProof):
                continue
            from_ok = legacy_scale is None or b.ruler_from == legacy_scale.ruler_id
            if from_ok and b.ruler_to == current.ruler_id and b.covers(hue):
                return b
        # 退一步：只要覆盖该色位且通向当前标尺也列出（争议/缺口由后续判定）
        for b in bridges:
            if isinstance(b, BridgeProof) and b.ruler_to == current.ruler_id \
                    and b.covers(hue):
                return b
        return None


class RebuildFromShiftPolicy(EvidencePolicy):
    """策略二：按当班采样重新建可比范围（不采信旧标尺）。

    合并条件：同一物理页在 **当班当前标尺** 下有重新采样（shift sample），
    则以当班读数为新基准重建可比范围，旧标尺链全部作废、不参与对标。
    待续条件：该页没有当班重采样 -> 当前测法认可的范围里没有这张页，held 待续。
    """

    name = "rebuild_from_shift"

    def adjudicate(self, ctx):
        ev = []
        current: RulerScale = ctx["current_scale"]
        shift_sample = ctx.get("shift_sample")
        hue = ctx["hue_index"]
        lo, hi = ctx.get("shift_range", (None, None))
        in_range = lo is None or (lo <= hue <= hi)
        if shift_sample is None:
            ev.append(EvidenceItem(
                "missing",
                f"该页在当班标尺 {current.ruler_id}/{current.method_id} 下无重采样，"
                "当前测法认可范围不含此页；旧标尺按本策略不予采信"))
            return AdmissionVerdict(
                False, True, None, "shift_sample", [current.ruler_id], ev)
        if not in_range:
            ev.append(EvidenceItem(
                "missing",
                f"色位 {hue} 落在当班测法认可区间 [{lo},{hi}] 之外，"
                "重采样不被当前测法认可，无法重建可比范围"))
            return AdmissionVerdict(
                False, True, None, "shift_sample", [current.ruler_id], ev)
        ev.append(EvidenceItem(
            "shift_sample",
            f"当班重采样 @ {shift_sample['machine_id']} 标尺 {current.ruler_id}，"
            f"色位 {hue} 在认可区间 [{lo},{hi}] 内，以当前测法重建可比范围",
            {"machine_id": shift_sample["machine_id"],
             "ruler_id": current.ruler_id}))
        return AdmissionVerdict(
            admissible=True, held=False, reference_lab=shift_sample["lab"],
            reference_kind="shift_sample", ruler_path=[current.ruler_id], evidence=ev)


POLICIES = {
    RetainProvenHistoryPolicy.name: RetainProvenHistoryPolicy,
    RebuildFromShiftPolicy.name: RebuildFromShiftPolicy,
}


def get_policy(name):
    if name not in POLICIES:
        raise ColorError("unknown_policy", name)
    return POLICIES[name]()
