"""测色域的纯函数：色位、标尺读数、色差与桥接证明判定。

设计要点（对应“颜色相同不等于可互替”的核心约束）：

* 一个色样只有 **色位 hue_index** 与原始 Lab；读数永远是“在某台机器、某个基准料
  （标尺）下、用某种量测法”得到的——脱离标尺的裸 Lab 不能跨基准比较。
* 每个标尺对色位带一个随色位变化的系统偏移：同一物理页在 R1 / R2 两个基准料下
  会读出不同 Lab，因此“两张试印读出的值相等”不证明它们可比。
* 两个标尺之间只有在 **桥接样片覆盖、且残差落在容差内** 的色位区间上存在可证明
  的换算关系；桥接样片自身在某些区间误差超差，则该区间的换算被驳回（重叠有争议）。
* 本模块无 I/O、无随机数：复验者可凭同一组标尺定义复算每一次历史色差。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

# 全天一圈色位（虚构色轮），用整数色位表达“区间”
HUE_MIN = 0
HUE_MAX = 239


class ColorError(Exception):
    def __init__(self, code, message=""):
        self.code = code
        self.message = message or code
        super().__init__(f"{code}: {self.message}")


def check_hue(hue_index):
    if not (HUE_MIN <= hue_index <= HUE_MAX):
        raise ColorError("hue_out_of_range", f"{hue_index} not in {HUE_MIN}..{HUE_MAX}")
    return hue_index


def base_lab(hue_index):
    """色位决定的基准 Lab（物理页的“真实颜色”，不含任何标尺偏移）。"""
    check_hue(hue_index)
    ang = 2 * math.pi * hue_index / (HUE_MAX + 1)
    return {
        "L": 60.0 + 12.0 * math.sin(ang),
        "a": 40.0 * math.cos(ang),
        "b": 48.0 * math.sin(ang),
    }


@dataclass(frozen=True)
class RulerScale:
    """一个基准料（标尺）在一台机器上的量测定义。

    量测法 method_id 是标尺的一部分：同基准料换量测法即换标尺资格。
    偏移随色位缓慢漂移，使两个标尺只在部分区间互相贴近、另一些区间拉开。
    """

    ruler_id: str
    method_id: str
    drift_phase: float
    drift_amp: float = 2.4
    noise: float = 0.05          # 单次测量的可重复噪声（确定性）
    tolerance: float = 1.0      # 本标尺签认的可接受色差 ΔE

    def offset(self, hue_index):
        check_hue(hue_index)
        ang = 2 * math.pi * hue_index / (HUE_MAX + 1) + self.drift_phase
        d = self.drift_amp * math.sin(ang)
        # L/a/b 三轴偏移相位错开，避免退化成单轴差
        return (
            0.6 * self.drift_amp * math.cos(ang),
            d,
            0.8 * self.drift_amp * math.sin(ang + 0.7),
        )

    def reading(self, hue_index, shot=0):
        """该标尺对某色位的一次实测读数（含确定性测量噪声，shot 区分同页重测）。"""
        lab = base_lab(hue_index)
        ox, oy, oz = self.offset(hue_index)
        jitter = self.noise * (1 + (shot % 3) * 0.5)
        return {
            "L": lab["L"] + ox + jitter * 0.3,
            "a": lab["a"] + oy - jitter * 0.2,
            "b": lab["b"] + oz + jitter * 0.4,
        }


def delta_e(lab1, lab2):
    """CIE76 风格的欧氏色差，量纲与标尺 tolerance 对齐。"""
    return math.sqrt(
        (lab1["L"] - lab2["L"]) ** 2
        + (lab1["a"] - lab2["a"]) ** 2
        + (lab1["b"] - lab2["b"]) ** 2
    )


@dataclass(frozen=True)
class BridgeProof:
    """中间样片对两个标尺换算关系的证明，按色位区间给出残差。

    residual_at(h) 是用桥接关系把 R1 读数换算到 R2 后，与 R2 实测之差。
    残差 <= 容差的区间才是“经证明的可比区间”；超差区间驳回换算。
    """

    bridge_id: str
    ruler_from: str
    ruler_to: str
    covered_lo: int
    covered_hi: int
    bad_lo: int          # 桥接样片自己证明误差重叠（超差）的区间
    bad_hi: int
    extra_residual: float = 0.0
    tolerance: float = 1.0

    def covers(self, hue_index):
        return self.covered_lo <= hue_index <= self.covered_hi

    def disputed(self, hue_index):
        return self.bad_lo <= hue_index <= self.bad_hi

    def residual_at(self, hue_index):
        check_hue(hue_index)
        if not self.covers(hue_index):
            return None
        if self.disputed(hue_index):
            # 争议区间：残差明显超差，桥接样片在此自证重叠不可信
            return self.tolerance + 2.6 + self.extra_residual
        # 良好区间：残差随色位轻微起伏，但稳定在容差内
        span = max(1, hue_index - self.covered_lo)
        return 0.35 + 0.05 * (span % 5) + self.extra_residual

    def proven_at(self, hue_index):
        r = self.residual_at(hue_index)
        return r is not None and r <= self.tolerance


def convert_reading(lab_from, scale_from, scale_to, hue_index):
    """把 scale_from 下的读数，按两标尺各自的系统偏移换算到 scale_to 口径。

    换算只是“去掉旧标尺偏移、加上新标尺偏移”；是否被允许使用，由桥接证明
    （BridgeProof）在送验台裁决，本函数只做算术。
    """
    ox_f, oy_f, oz_f = scale_from.offset(hue_index)
    ox_t, oy_t, oz_t = scale_to.offset(hue_index)
    # 反推物理页近似 Lab（减去读数中与 shot 无关的系统部分），再套新标尺
    phys = {
        "L": lab_from["L"] - ox_f,
        "a": lab_from["a"] - oy_f,
        "b": lab_from["b"] - oz_f,
    }
    return {
        "L": phys["L"] + ox_t,
        "a": phys["a"] + oy_t,
        "b": phys["b"] + oz_t,
    }
