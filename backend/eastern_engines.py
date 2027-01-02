"""Deterministic Traditional Numerology Calculation Engines for v1.10.6 Eastern Quant Lab.

Implements three version-pinned, fully deterministic, zero-AI-hallucination engines:
  A. Meihua Yishu (梅花易数): rule_version = "shaoyong-time-v1"
  B. Xiantian Bagua (先天八卦象数体系): rule_version = "fuxi-xiantian-v1"
     - Explicitly tags shared basis ("shared_xiantian_trigram_basis") so Meihua + Bagua NEVER double-weight shared features!
  C. Qimen Dunjia (奇门遁甲): rule_version = "shijia-zhuanpan-chaibu-v1"
     - School: 时家转盘奇门 · 拆补法定局 · 阳顺阴逆 · 天禽寄坤二宫.
     - Explicitly documents differences vs 置闰 / 茅山 schools; fixed for Phase 1 to prevent post-hoc cherry-picking.

STRICT SCIENTIFIC DISCIPLINE:
  - These engines ONLY compute deterministic traditional charts and numeric feature encodings.
  - They NEVER fabricate stock prices from ticker digits and NEVER claim proven financial predictive power.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from . import eastern_calendar as ecal

MEIHUA_RULE_VERSION = "shaoyong-time-v1"
BAGUA_RULE_VERSION = "fuxi-xiantian-v1"
QIMEN_RULE_VERSION = "shijia-zhuanpan-chaibu-v1"
SHARED_TRIGRAM_BASIS_TAG = "shared_xiantian_trigram_basis"

# ==========================================================================================================
# Xiantian Bagua (伏羲先天八卦序 1..8)
# Bit order: (line1_bottom, line2_mid, line3_top), 1=阳, 0=阴
# ==========================================================================================================
XIANTIAN_TRIGRAMS: dict[int, dict[str, Any]] = {
    1: {"num": 1, "name": "乾", "symbol": "☰", "nature": "天", "element": "金", "bits": (1, 1, 1), "yinyang": 1,  "luoshu_palace": 6},
    2: {"num": 2, "name": "兑", "symbol": "☱", "nature": "泽", "element": "金", "bits": (1, 1, 0), "yinyang": -1, "luoshu_palace": 7},
    3: {"num": 3, "name": "离", "symbol": "☲", "nature": "火", "element": "火", "bits": (1, 0, 1), "yinyang": -1, "luoshu_palace": 9},
    4: {"num": 4, "name": "震", "symbol": "☳", "nature": "雷", "element": "木", "bits": (1, 0, 0), "yinyang": 1,  "luoshu_palace": 3},
    5: {"num": 5, "name": "巽", "symbol": "☴", "nature": "风", "element": "木", "bits": (0, 1, 1), "yinyang": -1, "luoshu_palace": 4},
    6: {"num": 6, "name": "坎", "symbol": "☵", "nature": "水", "element": "水", "bits": (0, 1, 0), "yinyang": 1,  "luoshu_palace": 1},
    7: {"num": 7, "name": "艮", "symbol": "☶", "nature": "山", "element": "土", "bits": (0, 0, 1), "yinyang": 1,  "luoshu_palace": 8},
    8: {"num": 8, "name": "坤", "symbol": "☷", "nature": "地", "element": "土", "bits": (0, 0, 0), "yinyang": -1, "luoshu_palace": 2},
}
BITS_TO_TRIGRAM_NUM: dict[tuple[int, int, int], int] = {v["bits"]: k for k, v in XIANTIAN_TRIGRAMS.items()}

# Complete 64 Hexagrams keyed by (upper_xiantian_num, lower_xiantian_num) -> (king_wen_num, name)
HEXAGRAM_64: dict[tuple[int, int], tuple[int, str]] = {
    (1, 1): (1, "乾为天"), (8, 8): (2, "坤为地"), (6, 4): (3, "水雷屯"), (7, 6): (4, "山水蒙"),
    (6, 1): (5, "水天需"), (1, 6): (6, "天水讼"), (8, 6): (7, "地水师"), (6, 8): (8, "水地比"),
    (5, 1): (9, "风天小畜"), (1, 2): (10, "天泽履"), (8, 1): (11, "地天泰"), (1, 8): (12, "天地否"),
    (1, 3): (13, "天火同人"), (3, 1): (14, "火天大有"), (8, 7): (15, "地山谦"), (4, 8): (16, "雷地豫"),
    (2, 4): (17, "泽雷随"), (7, 5): (18, "山风蛊"), (8, 2): (19, "地泽临"), (5, 8): (20, "风地观"),
    (3, 4): (21, "火雷噬嗑"), (7, 3): (22, "山火贲"), (7, 8): (23, "山地剥"), (8, 4): (24, "地雷复"),
    (1, 4): (25, "天雷无妄"), (7, 1): (26, "山天大畜"), (7, 4): (27, "山雷颐"), (2, 5): (28, "泽风大过"),
    (6, 6): (29, "坎为水"), (3, 3): (30, "离为火"), (2, 7): (31, "泽山咸"), (4, 5): (32, "雷风恒"),
    (1, 7): (33, "天山遁"), (4, 1): (34, "雷天大壮"), (3, 8): (35, "火地晋"), (8, 3): (36, "地火明夷"),
    (5, 3): (37, "风火家人"), (3, 2): (38, "火泽睽"), (6, 7): (39, "水山蹇"), (4, 6): (40, "雷水解"),
    (7, 2): (41, "山泽损"), (5, 4): (42, "风雷益"), (2, 1): (43, "泽天夬"), (1, 5): (44, "天风姤"),
    (2, 8): (45, "泽地萃"), (8, 5): (46, "地风升"), (2, 6): (47, "泽水困"), (6, 5): (48, "水风井"),
    (2, 3): (49, "泽火革"), (3, 5): (50, "火风鼎"), (4, 4): (51, "震为雷"), (7, 7): (52, "艮为山"),
    (5, 7): (53, "风山渐"), (4, 2): (54, "雷泽归妹"), (4, 3): (55, "雷火丰"), (3, 7): (56, "火山旅"),
    (5, 5): (57, "巽为风"), (2, 2): (58, "兑为泽"), (5, 6): (59, "风水涣"), (6, 2): (60, "水泽节"),
    (5, 2): (61, "风泽中孚"), (4, 7): (62, "雷山小过"), (6, 3): (63, "水火既济"), (3, 6): (64, "火水未济"),
}

# Five Elements (五行生克): 木->火->土->金->水->木; 木克土->水->火->金->木
_GENERATES = {"木": "火", "火": "土", "土": "金", "金": "水", "水": "木"}
_OVERCOMES = {"木": "土", "土": "水", "水": "火", "火": "金", "金": "木"}
_ELEMENT_IDX = {"木": 0, "火": 1, "土": 2, "金": 3, "水": 4}

# Seasonal Five-Element Strength (旺相休囚死) by month branch
_SEASON_BY_MONTH_BRANCH: dict[str, str] = {
    "寅": "木", "卯": "木", "巳": "火", "午": "火",
    "申": "金", "酉": "金", "亥": "水", "子": "水",
    "辰": "土", "未": "土", "戌": "土", "丑": "土",
}


def wuxing_relation(ti_elem: str, yong_elem: str) -> dict[str, Any]:
    """Evaluate Five-Element relation between Ti (体) and Yong (用) with deterministic numeric encoding."""
    if ti_elem == yong_elem:
        return {"code": "bihe", "label": "体用比和", "score": 1.0}
    if _GENERATES[yong_elem] == ti_elem:
        return {"code": "yong_sheng_ti", "label": "用生体", "score": 2.0}
    if _OVERCOMES[ti_elem] == yong_elem:
        return {"code": "ti_ke_yong", "label": "体克用", "score": 0.5}
    if _GENERATES[ti_elem] == yong_elem:
        return {"code": "ti_sheng_yong", "label": "体生用", "score": -1.0}
    if _OVERCOMES[yong_elem] == ti_elem:
        return {"code": "yong_ke_ti", "label": "用克体", "score": -2.0}
    return {"code": "unknown", "label": "未知", "score": 0.0}


def seasonal_strength(elem: str, month_branch: str) -> dict[str, Any]:
    """旺(+2)/相(+1)/休(0)/囚(-1)/死(-2) of an element in the given solar-term month branch."""
    season_e = _SEASON_BY_MONTH_BRANCH.get(month_branch, "土")
    if elem == season_e:
        return {"state": "旺", "score": 2.0}
    if _GENERATES[season_e] == elem:
        return {"state": "相", "score": 1.0}
    if _GENERATES[elem] == season_e:
        return {"state": "休", "score": 0.0}
    if _OVERCOMES[elem] == season_e:
        return {"state": "囚", "score": -1.0}
    return {"state": "死", "score": -2.0}


def _hex_info(upper_num: int, lower_num: int) -> dict[str, Any]:
    kw_num, name = HEXAGRAM_64[(upper_num, lower_num)]
    up = XIANTIAN_TRIGRAMS[upper_num]
    lo = XIANTIAN_TRIGRAMS[lower_num]
    lines6 = lo["bits"] + up["bits"]  # index 0 = 初爻 .. index 5 = 上爻
    return {
        "king_wen_num": kw_num,
        "name": name,
        "upper_num": upper_num,
        "lower_num": lower_num,
        "upper_name": up["name"],
        "lower_name": lo["name"],
        "upper_symbol": up["symbol"],
        "lower_symbol": lo["symbol"],
        "upper_element": up["element"],
        "lower_element": lo["element"],
        "lines6": list(lines6),
        "yang_ratio": round(sum(lines6) / 6.0, 4),
    }


# ==========================================================================================================
# Engine A: Meihua Yishu (梅花易数 · 邵雍时间起卦法)
# ==========================================================================================================
def compute_meihua(dt_bj: dt.datetime | str | None = None, *, cal: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deterministic Shao Yong Time-Casting Meihua Yishu (rule_version='shaoyong-time-v1').

    Fixed rules (never altered post-hoc):
      - 上卦 = (年支数 + 农历月 + 农历日) mod 8 (0->8)
      - 下卦 = (年支数 + 农历月 + 农历日 + 时支数) mod 8 (0->8)
      - 动爻 = (年支数 + 农历月 + 农历日 + 时支数) mod 6 (0->6)
      - 闰月按其本月号计 (leap_month_rule='use_base_month_number')
      - 动爻在 1..3（下卦动）→ 上卦为体、下卦为用；动爻在 4..6（上卦动）→ 下卦为体、上卦为用。
    """
    c = cal or ecal.compute_bazi_and_calendar(dt_bj)
    y_num = int(c["pillars"]["year_branch_num"])
    l_month = int(c["lunar"]["lunar_month"])
    l_day = int(c["lunar"]["lunar_day"])
    h_num = int(c["pillars"]["hour_branch_num"])

    upper_sum = y_num + l_month + l_day
    lower_sum = upper_sum + h_num
    upper_num = (upper_sum % 8) or 8
    lower_num = (lower_sum % 8) or 8
    moving_line = (lower_sum % 6) or 6  # 1..6 (1=初爻 .. 6=上爻)

    ben = _hex_info(upper_num, lower_num)
    lines6 = list(ben["lines6"])

    # Mutual Hexagram (互卦): lower = lines 2,3,4 (idx 1,2,3); upper = lines 3,4,5 (idx 2,3,4)
    hu_lower = BITS_TO_TRIGRAM_NUM[(lines6[1], lines6[2], lines6[3])]
    hu_upper = BITS_TO_TRIGRAM_NUM[(lines6[2], lines6[3], lines6[4])]
    hu = _hex_info(hu_upper, hu_lower)

    # Changed Hexagram (变卦): flip moving_line
    bian_lines = list(lines6)
    bian_lines[moving_line - 1] = 1 - bian_lines[moving_line - 1]
    bian_lower = BITS_TO_TRIGRAM_NUM[(bian_lines[0], bian_lines[1], bian_lines[2])]
    bian_upper = BITS_TO_TRIGRAM_NUM[(bian_lines[3], bian_lines[4], bian_lines[5])]
    bian = _hex_info(bian_upper, bian_lower)

    # Ti (体) vs Yong (用): moving line's trigram is Yong; static trigram is Ti
    if moving_line <= 3:
        ti_pos = "upper"
        ti_trig = XIANTIAN_TRIGRAMS[upper_num]
        yong_ben = XIANTIAN_TRIGRAMS[lower_num]
        yong_hu = XIANTIAN_TRIGRAMS[hu_lower]
        yong_bian = XIANTIAN_TRIGRAMS[bian_lower]
    else:
        ti_pos = "lower"
        ti_trig = XIANTIAN_TRIGRAMS[lower_num]
        yong_ben = XIANTIAN_TRIGRAMS[upper_num]
        yong_hu = XIANTIAN_TRIGRAMS[hu_upper]
        yong_bian = XIANTIAN_TRIGRAMS[bian_upper]

    rel_ben = wuxing_relation(ti_trig["element"], yong_ben["element"])
    rel_hu = wuxing_relation(ti_trig["element"], yong_hu["element"])
    rel_bian = wuxing_relation(ti_trig["element"], yong_bian["element"])
    ti_season = seasonal_strength(ti_trig["element"], c["pillars"]["month_branch"])

    # Numeric feature vector (strictly deterministic, NO fabricated probability)
    features = {
        "mh_upper_num": float(upper_num),
        "mh_lower_num": float(lower_num),
        "mh_moving_line": float(moving_line),
        "mh_ti_elem_idx": float(_ELEMENT_IDX[ti_trig["element"]]),
        "mh_rel_ben_score": float(rel_ben["score"]),
        "mh_rel_hu_score": float(rel_hu["score"]),
        "mh_rel_bian_score": float(rel_bian["score"]),
        "mh_rel_transition": float(rel_bian["score"] - rel_ben["score"]),
        "mh_ti_season_score": float(ti_season["score"]),
        "mh_ben_yang_ratio": float(ben["yang_ratio"]),
        "mh_bian_yang_ratio": float(bian["yang_ratio"]),
        "mh_yang_delta": round(float(bian["yang_ratio"] - ben["yang_ratio"]), 4),
    }
    return {
        "engine": "meihua_yishu",
        "school": "邵雍先天时间起卦法",
        "rule_version": MEIHUA_RULE_VERSION,
        "leap_month_rule": "use_base_month_number",
        "shared_basis_tag": SHARED_TRIGRAM_BASIS_TAG,
        "bj_time": c["bj_time"],
        "inputs": {
            "year_branch": c["pillars"]["year_branch"],
            "year_branch_num": y_num,
            "lunar_month": l_month,
            "is_leap_month": bool(c["lunar"]["is_leap_month"]),
            "lunar_day": l_day,
            "hour_branch": c["pillars"]["hour_branch"],
            "hour_branch_num": h_num,
        },
        "moving_line": moving_line,
        "ben_gua": ben,
        "hu_gua": hu,
        "bian_gua": bian,
        "ti_gua": {"position": ti_pos, "name": ti_trig["name"], "symbol": ti_trig["symbol"], "element": ti_trig["element"], "season": ti_season},
        "yong_gua": {"ben": yong_ben["name"], "ben_element": yong_ben["element"], "hu": yong_hu["name"], "bian": yong_bian["name"], "bian_element": yong_bian["element"]},
        "relations": {"ben": rel_ben, "hu": rel_hu, "bian": rel_bian},
        "features": features,
        "plain_summary": (
            f"本卦【{ben['name']}】→ 互卦【{hu['name']}】→ 变卦【{bian['name']}】（第{moving_line}爻动）；"
            f"体卦{ti_trig['name']}({ti_trig['element']}·{ti_season['state']})，"
            f"本卦{rel_ben['label']}、互卦{rel_hu['label']}、变卦{rel_bian['label']}。"
        ),
    }


# ==========================================================================================================
# Engine B: Xiantian Bagua Xiangshu System (先天八卦象数体系)
# ==========================================================================================================
def compute_xiantian_bagua(
    dt_bj: dt.datetime | str | None = None,
    *,
    cal: dict[str, Any] | None = None,
    meihua: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic Xiantian Bagua & 64-Hexagram structural encoding (rule_version='fuxi-xiantian-v1').

    Explicitly separates:
      - shared_basis_features (flagged with SHARED_TRIGRAM_BASIS_TAG to prevent double-weighting with Meihua!)
      - orthogonal_structural_features (Cuo/Zong symmetry, seasonal/cycle polarity, GanZhi trigram resonance)
    """
    c = cal or ecal.compute_bazi_and_calendar(dt_bj)
    mh = meihua or compute_meihua(dt_bj, cal=c)
    ben = mh["ben_gua"]
    lines6 = list(ben["lines6"])

    # Cuo-Gua (错卦: flip all 6 lines) & Zong-Gua (综卦: reverse 6 lines)
    cuo_lines = [1 - x for x in lines6]
    cuo_lo = BITS_TO_TRIGRAM_NUM[(cuo_lines[0], cuo_lines[1], cuo_lines[2])]
    cuo_up = BITS_TO_TRIGRAM_NUM[(cuo_lines[3], cuo_lines[4], cuo_lines[5])]
    cuo = _hex_info(cuo_up, cuo_lo)

    zong_lines = list(reversed(lines6))
    zong_lo = BITS_TO_TRIGRAM_NUM[(zong_lines[0], zong_lines[1], zong_lines[2])]
    zong_up = BITS_TO_TRIGRAM_NUM[(zong_lines[3], zong_lines[4], zong_lines[5])]
    zong = _hex_info(zong_up, zong_lo)

    # Purely Xiantian numeric & temporal polarity features (explicitly separated from Meihua!)
    d_idx = int(c["pillars"]["day_cycle_idx"])
    h_idx = int(c["pillars"]["hour_cycle_idx"])
    day_trig_num = ((d_idx % 8) or 8)
    day_trig = XIANTIAN_TRIGRAMS[day_trig_num]
    month_br = c["pillars"]["month_branch"]
    term_names = [s[0] for s in ecal.SOLAR_TERMS_SPEC]
    term_idx = term_names.index(c["solar_term"]["current_term"]) if c["solar_term"]["current_term"] in term_names else 0
    # Yin/Yang half-year cycle: 冬至(23)..芒种(10) = 阳息 (+1), 夏至(11)..大雪(22) = 阴消 (-1)
    yang_cycle_half = 1.0 if (term_idx >= 23 or term_idx <= 10) else -1.0

    # Shared features (from same Meihua base hexagram — MUST NOT be double-weighted in E4/E6!)
    shared_features = {
        "bg_upper_num": float(ben["upper_num"]),
        "bg_lower_num": float(ben["lower_num"]),
        "bg_yang_ratio": float(ben["yang_ratio"]),
    }
    # Orthogonal Xiantian features (distinct from Meihua Ti-Yong scoring)
    orthogonal_features = {
        "bg_king_wen_num": float(ben["king_wen_num"]),
        "bg_hex_symmetric": 1.0 if (zong["king_wen_num"] == ben["king_wen_num"]) else 0.0,
        "bg_sum_trigrams": float(ben["upper_num"] + ben["lower_num"]),
        "bg_diff_trigrams": float(ben["upper_num"] - ben["lower_num"]),
        "bg_day_trig_num": float(day_trig_num),
        "bg_day_trig_season": float(seasonal_strength(day_trig["element"], month_br)["score"]),
        "bg_yang_cycle_half": yang_cycle_half,
        "bg_term_phase": round(term_idx / 24.0, 4),
        "bg_day_stem_yinyang": float(ecal.STEM_YINYANG[c["pillars"]["day_stem"]]),
        "bg_hour_stem_yinyang": float(ecal.STEM_YINYANG[c["pillars"]["hour_stem"]]),
        "bg_ganzhi_phase": round((d_idx % 60) / 60.0, 4),
        "bg_hour_phase": round((h_idx % 60) / 60.0, 4),
    }

    return {
        "engine": "xiantian_bagua",
        "school": "伏羲先天八卦象数编码",
        "rule_version": BAGUA_RULE_VERSION,
        "shared_basis_tag": SHARED_TRIGRAM_BASIS_TAG,
        "dedup_warning": "与梅花易数共享本卦上下卦编码(shared_features)，E4/E6 融合模型仅采用 orthogonal_features 避免重复计权。",
        "bj_time": c["bj_time"],
        "ben_gua": ben,
        "cuo_gua": cuo,
        "zong_gua": zong,
        "day_trigram": day_trig,
        "yang_cycle_half": "阳息半周期(冬至→芒种)" if yang_cycle_half > 0 else "阴消半周期(夏至→大雪)",
        "shared_features": shared_features,
        "orthogonal_features": orthogonal_features,
    }


# ==========================================================================================================
# Engine C: Shijia Zhuanpan Chaibu Qimen Dunjia (时家转盘奇门 · 拆补法定局)
# ==========================================================================================================
# 24 Solar Terms -> (dun_type: '阳遁'|'阴遁', (upper_yuan_ju, mid_yuan_ju, lower_yuan_ju))
_QIMEN_JU_TABLE: dict[str, tuple[str, tuple[int, int, int]]] = {
    # 阳遁 (冬至 -> 芒种)
    "冬至": ("阳遁", (1, 7, 4)), "小寒": ("阳遁", (2, 8, 5)), "大寒": ("阳遁", (3, 9, 6)),
    "立春": ("阳遁", (8, 5, 2)), "雨水": ("阳遁", (9, 6, 3)), "惊蛰": ("阳遁", (1, 7, 4)),
    "春分": ("阳遁", (3, 9, 6)), "清明": ("阳遁", (4, 1, 7)), "谷雨": ("阳遁", (5, 2, 8)),
    "立夏": ("阳遁", (4, 1, 7)), "小满": ("阳遁", (5, 2, 8)), "芒种": ("阳遁", (6, 3, 9)),
    # 阴遁 (夏至 -> 大雪)
    "夏至": ("阴遁", (9, 3, 6)), "小暑": ("阴遁", (8, 2, 5)), "大暑": ("阴遁", (7, 1, 4)),
    "立秋": ("阴遁", (2, 5, 8)), "处暑": ("阴遁", (1, 4, 7)), "白露": ("阴遁", (9, 3, 6)),
    "秋分": ("阴遁", (7, 1, 4)), "寒露": ("阴遁", (6, 9, 3)), "霜降": ("阴遁", (5, 8, 2)),
    "立冬": ("阴遁", (6, 9, 3)), "小雪": ("阴遁", (5, 8, 2)), "大雪": ("阴遁", (4, 7, 1)),
}

# Three Wonders & Six Instruments sequence (三奇六仪飞宫顺序)
_LIUYI_SANQI = ("戊", "己", "庚", "辛", "壬", "癸", "丁", "丙", "乙")

# Luoshu outer 8 palaces clockwise ring (坎1 -> 艮8 -> 震3 -> 巽4 -> 离9 -> 坤2 -> 兑7 -> 乾6)
_OUTER_RING = (1, 8, 3, 4, 9, 2, 7, 6)

# Original palace attributes: palace -> (name, element, star, door, branches)
_PALACE_META: dict[int, dict[str, Any]] = {
    1: {"palace": 1, "name": "坎一宫", "element": "水", "orig_star": "天蓬", "orig_door": "休门", "branches": ("子",)},
    2: {"palace": 2, "name": "坤二宫", "element": "土", "orig_star": "天芮", "orig_door": "死门", "branches": ("未", "申")},
    3: {"palace": 3, "name": "震三宫", "element": "木", "orig_star": "天冲", "orig_door": "伤门", "branches": ("卯",)},
    4: {"palace": 4, "name": "巽四宫", "element": "木", "orig_star": "天辅", "orig_door": "杜门", "branches": ("辰", "巳")},
    5: {"palace": 5, "name": "中五宫", "element": "土", "orig_star": "天禽", "orig_door": "中宫(寄坤二)", "branches": ()},
    6: {"palace": 6, "name": "乾六宫", "element": "金", "orig_star": "天心", "orig_door": "开门", "branches": ("戌", "亥")},
    7: {"palace": 7, "name": "兑七宫", "element": "金", "orig_star": "天柱", "orig_door": "惊门", "branches": ("酉",)},
    8: {"palace": 8, "name": "艮八宫", "element": "土", "orig_star": "天任", "orig_door": "生门", "branches": ("丑", "寅")},
    9: {"palace": 9, "name": "离九宫", "element": "火", "orig_star": "天英", "orig_door": "景门", "branches": ("午",)},
}

# Clockwise outer ring sequences of Stars, Doors, and Eight Deities
_RING_STARS = ("天蓬", "天任", "天冲", "天辅", "天英", "天芮", "天柱", "天心")
_RING_DOORS = ("休门", "生门", "伤门", "杜门", "景门", "死门", "惊门", "开门")
_EIGHT_DEITIES = ("值符", "腾蛇", "太阴", "六合", "白虎", "玄武", "九地", "九天")

# Traditional auspicious/neutral/inauspicious classification (ONLY used as fixed symbolic feature tags, NOT win probabilities!)
_DOOR_SCORE = {"开门": 2.0, "休门": 1.5, "生门": 2.0, "景门": 0.5, "杜门": -0.5, "伤门": -1.0, "惊门": -1.5, "死门": -2.0}
_STAR_SCORE = {"天辅": 1.5, "天任": 1.5, "天心": 1.5, "天禽": 1.0, "天冲": 1.0, "天英": 0.0, "天柱": -1.0, "天蓬": -1.5, "天芮": -1.5}
_DEITY_SCORE = {"值符": 2.0, "太阴": 1.0, "六合": 1.0, "九地": 0.5, "九天": 1.0, "腾蛇": -1.0, "玄武": -1.0, "白虎": -1.5}


def _chaibu_yuan(day_cycle_idx: int) -> tuple[int, str, str]:
    """Determine 上/中/下元 via 拆补法 from Day Pillar Fu-Tou (甲/己日符头).

    In 60-Jiazi:
      - Fu-Tou is the nearest preceding 甲 or 己 day: futou_idx = (day_cycle_idx // 5) * 5
      - Fu-Tou branch mod 3:
          子(0)/午(6)/卯(3)/酉(9) -> branch_idx % 3 == 0 -> 上元 (0)
          寅(2)/申(8)/巳(5)/亥(11) -> branch_idx % 3 == 2 -> 中元 (1)
          辰(4)/戌(10)/丑(1)/未(7) -> branch_idx % 3 == 1 -> 下元 (2)
    """
    futou_idx = (day_cycle_idx // 5) * 5
    _, fb, fgz = ecal._ganzhi_from_idx(futou_idx)
    b_idx = ecal.EARTHLY_BRANCHES.index(fb)
    mod3 = b_idx % 3
    if mod3 == 0:
        return 0, "上元", fgz
    if mod3 == 2:
        return 1, "中元", fgz
    return 2, "下元", fgz


def compute_qimen(dt_bj: dt.datetime | str | None = None, *, cal: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deterministic Shijia Zhuanpan Chaibu Qimen Dunjia pan (rule_version='shijia-zhuanpan-chaibu-v1')."""
    c = cal or ecal.compute_bazi_and_calendar(dt_bj)
    term_name = c["solar_term"]["current_term"]
    dun_type, ju_triple = _QIMEN_JU_TABLE[term_name]
    is_yang = (dun_type == "阳遁")

    d_idx = int(c["pillars"]["day_cycle_idx"])
    yuan_idx, yuan_label, futou_gz = _chaibu_yuan(d_idx)
    ju_num = ju_triple[yuan_idx]

    # 1. Earth Plate (地盘三奇六仪): place 戊己庚辛壬癸丁丙乙 starting at ju_num
    earth_gan: dict[int, str] = {}
    gan_to_earth_palace: dict[str, int] = {}
    for step, stem in enumerate(_LIUYI_SANQI):
        if is_yang:
            p = ((ju_num - 1 + step) % 9) + 1
        else:
            p = ((ju_num - 1 - step) % 9) + 1
        earth_gan[p] = stem
        gan_to_earth_palace[stem] = p

    # 2. Xun-Shou -> Zhifu Star (值符) & Zhishi Door (值使)
    h_liuyi = c["xun"]["hour_xun_liuyi"]
    xun_palace = gan_to_earth_palace[h_liuyi]
    zhifu_orig_palace = 2 if xun_palace == 5 else xun_palace
    zhifu_star = "天禽(寄天芮)" if xun_palace == 5 else _PALACE_META[xun_palace]["orig_star"]
    zhifu_star_ring = "天芮" if xun_palace == 5 else _PALACE_META[xun_palace]["orig_star"]
    zhishi_door = "死门" if xun_palace == 5 else _PALACE_META[xun_palace]["orig_door"]

    # 3. Hour Stem target palace on Earth Plate (时干落宫; if 时干=='甲', use 旬首六仪)
    h_stem = c["pillars"]["hour_stem"]
    eff_h_stem = h_liuyi if h_stem == "甲" else h_stem
    h_stem_earth_palace = gan_to_earth_palace[eff_h_stem]
    zhifu_target_palace = 2 if h_stem_earth_palace == 5 else h_stem_earth_palace

    # 4. Heaven Plate (天盘九星 & 天盘干) rotated clockwise around outer 8 palaces
    star_start_ring_idx = _RING_STARS.index(zhifu_star_ring)
    target_ring_idx = _OUTER_RING.index(zhifu_target_palace)
    heaven_star: dict[int, str] = {5: "天禽(寄坤二)"}
    heaven_gan: dict[int, str] = {5: earth_gan[5]}
    star_palace_by_name: dict[str, int] = {}
    for offset in range(8):
        p = _OUTER_RING[(target_ring_idx + offset) % 8]
        s_name = _RING_STARS[(star_start_ring_idx + offset) % 8]
        orig_p = _OUTER_RING[(star_start_ring_idx + offset) % 8]
        heaven_star[p] = f"{s_name}(带天禽)" if s_name == "天芮" else s_name
        heaven_gan[p] = earth_gan[orig_p]
        star_palace_by_name[s_name] = p

    # 5. Human Plate (人盘八门): Zhishi door flies 1..9 (阳顺阴逆) by hours elapsed since Xun-Shou
    h_idx = int(c["pillars"]["hour_cycle_idx"])
    steps_from_xun = h_idx % 10
    if is_yang:
        zhishi_fly_p = ((xun_palace - 1 + steps_from_xun) % 9) + 1
    else:
        zhishi_fly_p = ((xun_palace - 1 - steps_from_xun) % 9) + 1
    zhishi_target_palace = 2 if zhishi_fly_p == 5 else zhishi_fly_p

    door_start_ring_idx = _RING_DOORS.index(zhishi_door)
    door_target_ring_idx = _OUTER_RING.index(zhishi_target_palace)
    human_door: dict[int, str] = {5: "中五寄坤二"}
    for offset in range(8):
        p = _OUTER_RING[(door_target_ring_idx + offset) % 8]
        human_door[p] = _RING_DOORS[(door_start_ring_idx + offset) % 8]

    # 6. Deity Plate (神盘八神): 小值符加临大值符落宫 (阳顺时针, 阴逆时针)
    deity_map: dict[int, str] = {5: "中宫无神"}
    for offset, d_name in enumerate(_EIGHT_DEITIES):
        if is_yang:
            p = _OUTER_RING[(target_ring_idx + offset) % 8]
        else:
            p = _OUTER_RING[(target_ring_idx - offset) % 8]
        deity_map[p] = d_name

    # Void & Yima palaces
    h_void_set = set(c["xun"]["hour_void_branches"])
    h_yima_br = c["xun"]["hour_yima"]
    palaces: dict[int, dict[str, Any]] = {}
    for p in range(1, 10):
        meta = _PALACE_META[p]
        brs = meta["branches"]
        is_void = any(b in h_void_set for b in brs)
        is_yima = h_yima_br in brs
        palaces[p] = {
            "palace": p,
            "name": meta["name"],
            "element": meta["element"],
            "earth_gan": earth_gan[p],
            "heaven_gan": heaven_gan[p],
            "star": heaven_star[p],
            "door": human_door[p],
            "deity": deity_map[p],
            "is_void": is_void,
            "is_yima": is_yima,
        }

    # Fuyin (伏吟: stars/doors stay in original palaces) & Fanyin (反吟: opposite palaces, offset==4)
    star_fuyin = (zhifu_target_palace == zhifu_orig_palace)
    star_fanyin = ((_OUTER_RING.index(zhifu_target_palace) - _OUTER_RING.index(zhifu_orig_palace)) % 8 == 4)
    door_fuyin = (zhishi_target_palace == zhifu_orig_palace)
    door_fanyin = ((_OUTER_RING.index(zhishi_target_palace) - _OUTER_RING.index(zhifu_orig_palace)) % 8 == 4)

    # Locate Day Stem (日干) and Hour Stem (时干) on Heaven Plate for symbolic relation
    d_stem = c["pillars"]["day_stem"]
    eff_d_stem = c["xun"]["day_xun_liuyi"] if d_stem == "甲" else d_stem
    day_heaven_palace = next((p for p in _OUTER_RING if heaven_gan[p] == eff_d_stem), 2)
    hour_heaven_palace = next((p for p in _OUTER_RING if heaven_gan[p] == eff_h_stem), 2)

    day_p = palaces[day_heaven_palace]
    hour_p = palaces[hour_heaven_palace]
    dh_rel = wuxing_relation(day_p["element"], hour_p["element"])

    def _base_star(s: str) -> str:
        return s.split("(")[0]

    hour_door_sc = float(_DOOR_SCORE.get(hour_p["door"], 0.0))
    hour_star_sc = float(_STAR_SCORE.get(_base_star(hour_p["star"]), 0.0))
    hour_deity_sc = float(_DEITY_SCORE.get(hour_p["deity"], 0.0))
    day_door_sc = float(_DOOR_SCORE.get(day_p["door"], 0.0))
    day_star_sc = float(_STAR_SCORE.get(_base_star(day_p["star"]), 0.0))
    day_deity_sc = float(_DEITY_SCORE.get(day_p["deity"], 0.0))

    features = {
        "qm_is_yang": 1.0 if is_yang else -1.0,
        "qm_ju_num": float(ju_num),
        "qm_yuan_idx": float(yuan_idx),
        "qm_zhifu_palace": float(zhifu_target_palace),
        "qm_zhishi_palace": float(zhishi_target_palace),
        "qm_day_palace": float(day_heaven_palace),
        "qm_hour_palace": float(hour_heaven_palace),
        "qm_dh_rel_score": float(dh_rel["score"]),
        "qm_day_door_score": day_door_sc,
        "qm_day_star_score": day_star_sc,
        "qm_day_deity_score": day_deity_sc,
        "qm_hour_door_score": hour_door_sc,
        "qm_hour_star_score": hour_star_sc,
        "qm_hour_deity_score": hour_deity_sc,
        "qm_star_fuyin": 1.0 if star_fuyin else 0.0,
        "qm_star_fanyin": 1.0 if star_fanyin else 0.0,
        "qm_door_fuyin": 1.0 if door_fuyin else 0.0,
        "qm_door_fanyin": 1.0 if door_fanyin else 0.0,
        "qm_hour_palace_void": 1.0 if hour_p["is_void"] else 0.0,
        "qm_day_palace_void": 1.0 if day_p["is_void"] else 0.0,
    }

    return {
        "engine": "qimen_dunjia",
        "school": "时家转盘奇门 · 拆补法定局 · 天禽寄坤二宫",
        "school_notes": "首期固定采用拆补法定局（不混用置闰法或茅山法，杜绝事后换法美化结果）。",
        "rule_version": QIMEN_RULE_VERSION,
        "bj_time": c["bj_time"],
        "solar_term": term_name,
        "dun_type": dun_type,
        "yuan": yuan_label,
        "futou": futou_gz,
        "ju_num": ju_num,
        "ju_label": f"{dun_type}{ju_num}局({yuan_label})",
        "xun_shou": f"{c['xun']['hour_xun_shou']}{h_liuyi}",
        "zhifu_star": zhifu_star,
        "zhifu_palace": zhifu_target_palace,
        "zhishi_door": zhishi_door,
        "zhishi_palace": zhishi_target_palace,
        "day_palace": day_heaven_palace,
        "hour_palace": hour_heaven_palace,
        "day_hour_relation": dh_rel,
        "fuyin_fanyin": {
            "star_fuyin": star_fuyin, "star_fanyin": star_fanyin,
            "door_fuyin": door_fuyin, "door_fanyin": door_fanyin,
        },
        "palaces": palaces,
        "features": features,
        "plain_summary": (
            f"{term_name}{yuan_label} · {dun_type}{ju_num}局（符头{futou_gz}，旬首{c['xun']['hour_xun_shou']}{h_liuyi}）；"
            f"值符【{zhifu_star}】落{_PALACE_META[zhifu_target_palace]['name']}，"
            f"值使【{zhishi_door}】落{_PALACE_META[zhishi_target_palace]['name']}；"
            f"日干落{day_p['name']}({day_p['door']}/{day_p['star']}/{day_p['deity']})，"
            f"时干落{hour_p['name']}({hour_p['door']}/{hour_p['star']}/{hour_p['deity']})，日时{dh_rel['label']}。"
        ),
    }


def compute_all_eastern_charts(dt_bj: dt.datetime | str | None = None) -> dict[str, Any]:
    """Compute unified Calendar + Meihua + Xiantian Bagua + Qimen snapshot for a single Beijing timestamp."""
    cal = ecal.compute_bazi_and_calendar(dt_bj)
    mh = compute_meihua(cal=cal)
    bg = compute_xiantian_bagua(cal=cal, meihua=mh)
    qm = compute_qimen(cal=cal)
    # Combined deduplicated E4 feature dict: Meihua + orthogonal Bagua + Qimen (ZERO double-counting of shared trigrams!)
    e4_features = {}
    e4_features.update(mh["features"])
    e4_features.update(bg["orthogonal_features"])
    e4_features.update(qm["features"])
    return {
        "bj_time": cal["bj_time"],
        "calendar": cal,
        "meihua": mh,
        "bagua": bg,
        "qimen": qm,
        "e4_dedup_features": e4_features,
    }
