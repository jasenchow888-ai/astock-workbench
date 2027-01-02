"""Pure-Python Verified Chinese Lunisolar Calendar, 24 Solar Terms & Four Pillars (Beijing Time UTC+8).

Strictly uses Exchange Beijing Time (UTC+8 / Asia/Shanghai) regardless of local OS or server timezone.
All algorithms are deterministic, zero-dependency, and version-pinned:
  - SOLAR_TERM_ALGO_VERSION = "meeus-apparent-lon-v1"  (Jean Meeus apparent solar longitude, ~1-min accuracy)
  - LUNAR_TABLE_VERSION     = "hko-pmo-bitpack-1900-2100-v1" (verified 1900-2100 lunar bit table with leap months)
  - GANZHI_RULE_VERSION     = "lichun-jieqi-wushu-latezi-v1" (Lichun year switch, 12-Jie month switch, 23:00 late-Zi next-day pillar)
"""

from __future__ import annotations

import datetime as dt
import math
from functools import lru_cache
from typing import Any

BJ_TZ = dt.timezone(dt.timedelta(hours=8))

SOLAR_TERM_ALGO_VERSION = "meeus-apparent-lon-v1"
LUNAR_TABLE_VERSION = "hko-pmo-bitpack-1900-2100-v1"
GANZHI_RULE_VERSION = "lichun-jieqi-wushu-latezi-v1"

HEAVENLY_STEMS = ("甲", "乙", "丙", "丁", "戊", "己", "庚", "辛", "壬", "癸")
EARTHLY_BRANCHES = ("子", "丑", "寅", "卯", "辰", "巳", "午", "未", "申", "酉", "戌", "亥")

STEM_ELEMENT = {
    "甲": "木", "乙": "木", "丙": "火", "丁": "火", "戊": "土",
    "己": "土", "庚": "金", "辛": "金", "壬": "水", "癸": "水",
}
BRANCH_ELEMENT = {
    "子": "水", "丑": "土", "寅": "木", "卯": "木", "辰": "土", "巳": "火",
    "午": "火", "未": "土", "申": "金", "酉": "金", "戌": "土", "亥": "水",
}
STEM_YINYANG = {s: (1 if i % 2 == 0 else -1) for i, s in enumerate(HEAVENLY_STEMS)}
BRANCH_YINYANG = {b: (1 if i % 2 == 0 else -1) for i, b in enumerate(EARTHLY_BRANCHES)}

# 24 Solar Terms ordered by Gregorian calendar year (starting from 小寒 = 285° in Jan)
# (name, solar_ecliptic_longitude_deg, approx_month, approx_day, is_jie)
SOLAR_TERMS_SPEC: tuple[tuple[str, float, int, int, bool], ...] = (
    ("小寒", 285.0, 1, 6, True),
    ("大寒", 300.0, 1, 20, False),
    ("立春", 315.0, 2, 4, True),
    ("雨水", 330.0, 2, 19, False),
    ("惊蛰", 345.0, 3, 6, True),
    ("春分", 0.0, 3, 21, False),
    ("清明", 15.0, 4, 5, True),
    ("谷雨", 30.0, 4, 20, False),
    ("立夏", 45.0, 5, 6, True),
    ("小满", 60.0, 5, 21, False),
    ("芒种", 75.0, 6, 6, True),
    ("夏至", 90.0, 6, 21, False),
    ("小暑", 105.0, 7, 7, True),
    ("大暑", 120.0, 7, 23, False),
    ("立秋", 135.0, 8, 8, True),
    ("处暑", 150.0, 8, 23, False),
    ("白露", 165.0, 9, 8, True),
    ("秋分", 180.0, 9, 23, False),
    ("寒露", 195.0, 10, 8, True),
    ("霜降", 210.0, 10, 23, False),
    ("立冬", 225.0, 11, 7, True),
    ("小雪", 240.0, 11, 22, False),
    ("大雪", 255.0, 12, 7, True),
    ("冬至", 270.0, 12, 22, False),
)

# Verified 1900-2100 Chinese Lunisolar Calendar bit-packed table (201 entries, base = 1900-01-31 = Lunar 1900-01-01)
# Bits 0..3: leap month (0=none, 1..12); Bit 16: leap month is 30d (1) or 29d (0);
# Bits 15..4: month 1..12 is 30d (1) or 29d (0) (bit 15 = month 1, ..., bit 4 = month 12).
_LUNAR_INFO: tuple[int, ...] = (
    0x04BD8, 0x04AE0, 0x0A570, 0x054D5, 0x0D260, 0x0D950, 0x16554, 0x056A0, 0x09AD0, 0x055D2,  # 1900-1909
    0x04AE0, 0x0A5B6, 0x0A4D0, 0x0D250, 0x1D255, 0x0B540, 0x0D6A0, 0x0ADA2, 0x095B0, 0x14977,  # 1910-1919
    0x04970, 0x0A4B0, 0x0B4B5, 0x06A50, 0x06D40, 0x1AB54, 0x02B60, 0x09570, 0x052F2, 0x04970,  # 1920-1929
    0x06566, 0x0D4A0, 0x0EA50, 0x06E95, 0x05AD0, 0x02B60, 0x186E3, 0x092E0, 0x1C8D7, 0x0C950,  # 1930-1939
    0x0D4A0, 0x1D8A6, 0x0B550, 0x056A0, 0x1A5B4, 0x025D0, 0x092D0, 0x0D2B2, 0x0A950, 0x0B557,  # 1940-1949
    0x06CA0, 0x0B550, 0x15355, 0x04DA0, 0x0A5B0, 0x14573, 0x052B0, 0x0A9A8, 0x0E950, 0x06AA0,  # 1950-1959
    0x0AEA6, 0x0AB50, 0x04B60, 0x0AAE4, 0x0A570, 0x05260, 0x0F263, 0x0D950, 0x05B57, 0x056A0,  # 1960-1969
    0x096D0, 0x04DD5, 0x04AD0, 0x0A4D0, 0x0D4D4, 0x0D250, 0x0D558, 0x0B540, 0x0B6A0, 0x195A6,  # 1970-1979
    0x095B0, 0x049B0, 0x0A974, 0x0A4B0, 0x0B27A, 0x06A50, 0x06D40, 0x0AF46, 0x0AB60, 0x09570,  # 1980-1989
    0x04AF5, 0x04970, 0x064B0, 0x074A3, 0x0EA50, 0x06B58, 0x05AC0, 0x0AB60, 0x096D5, 0x092E0,  # 1990-1999
    0x0C960, 0x0D954, 0x0D4A0, 0x0DA50, 0x07552, 0x056A0, 0x0ABB7, 0x025D0, 0x092D0, 0x0CAB5,  # 2000-2009
    0x0A950, 0x0B4A0, 0x0BAA4, 0x0AD50, 0x055D9, 0x04BA0, 0x0A5B0, 0x15176, 0x052B0, 0x0A930,  # 2010-2019
    0x07954, 0x06AA0, 0x0AD50, 0x05B52, 0x04B60, 0x0A6E6, 0x0A4E0, 0x0D260, 0x0EA65, 0x0D530,  # 2020-2029
    0x05AA0, 0x076A3, 0x096D0, 0x04AFB, 0x04AD0, 0x0A4D0, 0x1D0B6, 0x0D250, 0x0D520, 0x0DD45,  # 2030-2039
    0x0B5A0, 0x056D0, 0x055B2, 0x049B0, 0x0A577, 0x0A4B0, 0x0AA50, 0x1B255, 0x06D20, 0x0ADA0,  # 2040-2049
    0x14B63, 0x09370, 0x049F8, 0x04970, 0x064B0, 0x168A6, 0x0EA50, 0x06B20, 0x1A6C4, 0x0AAE0,  # 2050-2059
    0x0A2E0, 0x0D2E3, 0x0C960, 0x0D557, 0x0D4A0, 0x0DA50, 0x05D55, 0x056A0, 0x0A6D0, 0x055D4,  # 2060-2069
    0x052D0, 0x0A9B8, 0x0A950, 0x0B4A0, 0x0B6A6, 0x0AD50, 0x055A0, 0x0ABA4, 0x0A5B0, 0x052B0,  # 2070-2079
    0x0B273, 0x06930, 0x07337, 0x06AA0, 0x0AD50, 0x14B55, 0x04B60, 0x0A570, 0x054E4, 0x0D160,  # 2080-2089
    0x0E968, 0x0D520, 0x0DAA0, 0x16AA6, 0x056D0, 0x04AE0, 0x0A9D4, 0x0A2D0, 0x0D150, 0x0F252,  # 2090-2099
    0x0D520,  # 2100
)

_LUNAR_BASE_DATE = dt.date(1900, 1, 31)
_LUNAR_MONTH_NAMES = ("", "正月", "二月", "三月", "四月", "五月", "六月", "七月", "八月", "九月", "十月", "冬月", "腊月")
_LUNAR_DAY_NAMES = (
    "", "初一", "初二", "初三", "初四", "初五", "初六", "初七", "初八", "初九", "初十",
    "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九", "二十",
    "廿一", "廿二", "廿三", "廿四", "廿五", "廿六", "廿七", "廿八", "廿九", "三十",
)


def to_bj(t: dt.datetime | str | None = None) -> dt.datetime:
    """Normalize any datetime or ISO string strictly to Exchange Beijing Time (UTC+8)."""
    if t is None:
        return dt.datetime.now(BJ_TZ)
    if isinstance(t, str):
        s = t.strip().replace("T", " ")
        if len(s) == 10:
            s += " 09:15:00"
        parsed = dt.datetime.fromisoformat(s)
        return parsed.astimezone(BJ_TZ) if parsed.tzinfo else parsed.replace(tzinfo=BJ_TZ)
    return t.astimezone(BJ_TZ) if t.tzinfo else t.replace(tzinfo=BJ_TZ)


def _datetime_to_jd_utc(dt_bj: dt.datetime) -> float:
    """Convert a UTC+8 datetime to Julian Day (UT)."""
    u = dt_bj.astimezone(dt.timezone.utc)
    y, m = u.year, u.month
    d = u.day + (u.hour + (u.minute + (u.second + u.microsecond / 1e6) / 60.0) / 60.0) / 24.0
    if m <= 2:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + a // 4
    return math.floor(365.25 * (y + 4716)) + math.floor(30.6001 * (m + 1)) + d + b - 1524.5


def _jd_utc_to_bj(jd: float) -> dt.datetime:
    """Convert Julian Day (UT) to UTC+8 Beijing datetime."""
    z = math.floor(jd + 0.5)
    f = (jd + 0.5) - z
    if z < 2299161:
        a = z
    else:
        alpha = math.floor((z - 1867216.25) / 36524.25)
        a = z + 1 + alpha - alpha // 4
    b = a + 1524
    c = math.floor((b - 122.1) / 365.25)
    d = math.floor(365.25 * c)
    e = math.floor((b - d) / 30.6001)
    day_float = b - d - math.floor(30.6001 * e) + f
    day = int(math.floor(day_float))
    frac = day_float - day
    month = e - 1 if e < 14 else e - 13
    year = c - 4716 if month > 2 else c - 4715
    sec_total = int(round(frac * 86400.0))
    base_utc = dt.datetime(year, month, day, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=sec_total)
    return base_utc.astimezone(BJ_TZ)


def _solar_apparent_longitude_deg(jd_tt: float) -> float:
    """Jean Meeus apparent geocentric solar ecliptic longitude in degrees [0, 360)."""
    t = (jd_tt - 2451545.0) / 36525.0
    l0 = (280.46646 + 36000.76983 * t + 0.0003032 * t * t) % 360.0
    m = (357.52911 + 35999.05029 * t - 0.0001537 * t * t) % 360.0
    m_rad = math.radians(m)
    c = (
        (1.914602 - 0.004817 * t - 0.000014 * t * t) * math.sin(m_rad)
        + (0.019993 - 0.000101 * t) * math.sin(2.0 * m_rad)
        + 0.000289 * math.sin(3.0 * m_rad)
    )
    true_lon = l0 + c
    omega = 125.04 - 1934.136 * t
    app_lon = true_lon - 0.00569 - 0.00478 * math.sin(math.radians(omega))
    return app_lon % 360.0


def _angle_diff_deg(a: float, b: float) -> float:
    return ((a - b + 180.0) % 360.0) - 180.0


@lru_cache(maxsize=64)
def year_solar_terms(year: int) -> list[dict[str, Any]]:
    """Compute all 24 solar term exact Beijing timestamps for a Gregorian year (UTC+8)."""
    # Delta-T (TT - UT) approximation for 2000-2050 (~69 seconds)
    delta_t_days = 69.2 / 86400.0
    out: list[dict[str, Any]] = []
    for name, target_deg, approx_m, approx_d, is_jie in SOLAR_TERMS_SPEC:
        guess_bj = dt.datetime(year, approx_m, approx_d, 12, 0, 0, tzinfo=BJ_TZ)
        jd_ut = _datetime_to_jd_utc(guess_bj)
        for _ in range(12):
            lon = _solar_apparent_longitude_deg(jd_ut + delta_t_days)
            diff = _angle_diff_deg(lon, target_deg)
            if abs(diff) < 1e-6:
                break
            # Sun moves ~0.985647 deg/day
            jd_ut -= diff / 0.985647
        ts_bj = _jd_utc_to_bj(jd_ut)
        out.append({
            "name": name,
            "longitude_deg": target_deg,
            "is_jie": is_jie,
            "dt_bj": ts_bj,
            "ts_str": ts_bj.strftime("%Y-%m-%d %H:%M:%S"),
        })
    out.sort(key=lambda x: x["dt_bj"])
    return out


def current_and_next_solar_term(dt_bj: dt.datetime) -> dict[str, Any]:
    """Return the active solar term (24-Jieqi) and active Jie (12-Jie for month pillar) at exact Beijing time."""
    t = to_bj(dt_bj)
    terms = year_solar_terms(t.year - 1) + year_solar_terms(t.year) + year_solar_terms(t.year + 1)
    cur_term = terms[0]
    next_term = terms[-1]
    cur_jie = terms[0]
    for i, item in enumerate(terms):
        if item["dt_bj"] <= t:
            cur_term = item
            if item["is_jie"]:
                cur_jie = item
        else:
            next_term = item
            break
    return {
        "current_term": cur_term["name"],
        "current_term_at": cur_term["ts_str"],
        "next_term": next_term["name"],
        "next_term_at": next_term["ts_str"],
        "current_jie": cur_jie["name"],
        "current_jie_at": cur_jie["ts_str"],
        "days_since_term": round((t - cur_term["dt_bj"]).total_seconds() / 86400.0, 4),
    }


def _lunar_leap_month(year: int) -> int:
    return _LUNAR_INFO[year - 1900] & 0xF


def _lunar_leap_days(year: int) -> int:
    if _lunar_leap_month(year):
        return 30 if (_LUNAR_INFO[year - 1900] & 0x10000) else 29
    return 0


def _lunar_month_days(year: int, month: int) -> int:
    return 30 if (_LUNAR_INFO[year - 1900] & (0x10000 >> month)) else 29


def _lunar_year_days(year: int) -> int:
    info = _LUNAR_INFO[year - 1900]
    total = 348
    mask = 0x8000
    while mask > 0x8:
        if info & mask:
            total += 1
        mask >>= 1
    return total + _lunar_leap_days(year)


def solar_to_lunar(d: dt.date) -> dict[str, Any]:
    """Convert Gregorian date (1900-01-31..2100-12-31) to verified Chinese lunar date including leap months."""
    if d < _LUNAR_BASE_DATE or d > dt.date(2100, 12, 31):
        raise ValueError(f"日期 {d} 超出已核验农历表范围 (1900-01-31..2100-12-31)")
    offset = (d - _LUNAR_BASE_DATE).days
    lunar_year = 1900
    while lunar_year < 2100:
        yd = _lunar_year_days(lunar_year)
        if offset < yd:
            break
        offset -= yd
        lunar_year += 1

    leap_m = _lunar_leap_month(lunar_year)
    is_leap = False
    lunar_month = 1
    while lunar_month <= 12:
        if leap_m > 0 and lunar_month == (leap_m + 1) and not is_leap:
            lunar_month -= 1
            is_leap = True
            mdays = _lunar_leap_days(lunar_year)
        else:
            mdays = _lunar_month_days(lunar_year, lunar_month)
        if offset < mdays:
            break
        offset -= mdays
        if is_leap and lunar_month == leap_m:
            is_leap = False
        lunar_month += 1

    lunar_day = offset + 1
    m_label = f"{'闰' if is_leap else ''}{_LUNAR_MONTH_NAMES[lunar_month]}"
    d_label = _LUNAR_DAY_NAMES[lunar_day]
    return {
        "lunar_year": lunar_year,
        "lunar_month": lunar_month,
        "lunar_day": lunar_day,
        "is_leap_month": is_leap,
        "leap_month_of_year": leap_m,
        "lunar_str": f"农历{lunar_year}年{m_label}{d_label}",
        "month_label": m_label,
        "day_label": d_label,
    }


def _ganzhi_from_idx(idx: int) -> tuple[str, str, str]:
    i = idx % 60
    s = HEAVENLY_STEMS[i % 10]
    b = EARTHLY_BRANCHES[i % 12]
    return s, b, f"{s}{b}"


# Verified JDN anchor: 2000-01-01 = JDN 2451545 = 戊午 (stem=4, branch=6 -> sexagenary idx=54)
def _day_ganzhi_idx(d: dt.date) -> int:
    # Gregorian date to JDN at noon
    a = (14 - d.month) // 12
    y = d.year + 4800 - a
    m = d.month + 12 * a - 3
    jdn = d.day + (153 * m + 2) // 5 + 365 * y + y // 4 - y // 100 + y // 400 - 32045
    return (jdn - 2451545 + 54) % 60


# Map 12 Jie solar terms to earthly branch index of the lunar month (立春=寅=2 ... 小寒=丑=1)
_JIE_TO_MONTH_BRANCH: dict[str, int] = {
    "立春": 2, "惊蛰": 3, "清明": 4, "立夏": 5, "芒种": 6, "小暑": 7,
    "立秋": 8, "白露": 9, "寒露": 10, "立冬": 11, "大雪": 0, "小寒": 1,
}

# Xun-Shou (Six Jia) -> (xun_shou_ganzhi, liuyi_stem, void_branches)
_XUN_SHOU_TABLE: dict[int, tuple[str, str, tuple[str, str]]] = {
    0:  ("甲子", "戊", ("戌", "亥")),
    10: ("甲戌", "己", ("申", "酉")),
    20: ("甲申", "庚", ("午", "未")),
    30: ("甲午", "辛", ("辰", "巳")),
    40: ("甲辰", "壬", ("寅", "卯")),
    50: ("甲寅", "癸", ("子", "丑")),
}

# San-He Yi-Ma (Traveling Horse Star) by earthly branch
_YIMA_BY_BRANCH: dict[str, str] = {
    "申": "寅", "子": "寅", "辰": "寅",
    "寅": "申", "午": "申", "戌": "申",
    "巳": "亥", "酉": "亥", "丑": "亥",
    "亥": "巳", "卯": "巳", "未": "巳",
}


def compute_bazi_and_calendar(dt_bj: dt.datetime | str | None = None) -> dict[str, Any]:
    """Compute complete verified Beijing-time solar, lunar, 24-solar-term, and Four-Pillar GanZhi metadata."""
    t = to_bj(dt_bj)
    terms_info = current_and_next_solar_term(t)

    # 1. Year pillar switches strictly at Lichun (立春)
    lichun_this_year = next(x["dt_bj"] for x in year_solar_terms(t.year) if x["name"] == "立春")
    ganzhi_year = t.year if t >= lichun_this_year else (t.year - 1)
    y_idx = (ganzhi_year - 1984) % 60
    y_stem, y_branch, y_gz = _ganzhi_from_idx(y_idx)

    # 2. Month pillar switches strictly at the 12 Jie solar terms; Five-Tiger Escape (五虎遁)
    m_branch_idx = _JIE_TO_MONTH_BRANCH[terms_info["current_jie"]]
    # Offset from Yin(2): 0 for Yin, ..., 11 for Chou
    m_offset = (m_branch_idx - 2) % 12
    # Five-Tiger Escape: 甲己之年丙作首 (stem=2), 乙庚戊(4), 丙辛庚(6), 丁壬壬(8), 戊癸甲(0)
    y_stem_idx = y_idx % 10
    yin_stem_idx = ((y_stem_idx % 5) * 2 + 2) % 10
    m_stem_idx = (yin_stem_idx + m_offset) % 10
    m_stem = HEAVENLY_STEMS[m_stem_idx]
    m_branch = EARTHLY_BRANCHES[m_branch_idx]
    m_gz = f"{m_stem}{m_branch}"

    # 3. Day pillar: 23:00-23:59 (晚子时) advances day pillar to next civil date per standard Qimen/Shijia convention
    late_zi = (t.hour == 23)
    pillar_date = (t.date() + dt.timedelta(days=1)) if late_zi else t.date()
    d_idx = _day_ganzhi_idx(pillar_date)
    d_stem, d_branch, d_gz = _ganzhi_from_idx(d_idx)

    # 4. Hour pillar: 12 double-hours; Five-Rat Escape (五鼠遁)
    h_branch_idx = ((t.hour + 1) // 2) % 12
    d_stem_idx = d_idx % 10
    zi_stem_idx = ((d_stem_idx % 5) * 2) % 10
    h_stem_idx = (zi_stem_idx + h_branch_idx) % 10
    h_stem = HEAVENLY_STEMS[h_stem_idx]
    h_branch = EARTHLY_BRANCHES[h_branch_idx]
    h_gz = f"{h_stem}{h_branch}"
    # 60-cycle index for hour pillar
    h_idx = next(i for i in range(60) if i % 10 == h_stem_idx and i % 12 == h_branch_idx)

    # Xun-Shou & Void for both Day and Hour pillars
    h_xun_base = (h_idx // 10) * 10
    h_xun_shou, h_liuyi, h_void = _XUN_SHOU_TABLE[h_xun_base]
    d_xun_base = (d_idx // 10) * 10
    d_xun_shou, d_liuyi, d_void = _XUN_SHOU_TABLE[d_xun_base]

    # Lunar date (uses pillar_date when late_zi? Keep civil date lunar + flag late_zi explicitly!)
    lunar = solar_to_lunar(t.date())

    return {
        "algo_versions": {
            "solar_terms": SOLAR_TERM_ALGO_VERSION,
            "lunar_table": LUNAR_TABLE_VERSION,
            "ganzhi": GANZHI_RULE_VERSION,
        },
        "timezone": "Asia/Shanghai (UTC+8)",
        "bj_time": t.strftime("%Y-%m-%d %H:%M:%S"),
        "solar_date": t.date().isoformat(),
        "weekday": t.weekday(),  # 0=Mon..6=Sun
        "late_zi_hour": late_zi,
        "pillar_date": pillar_date.isoformat(),
        "lunar": lunar,
        "solar_term": terms_info,
        "pillars": {
            "year": y_gz,
            "month": m_gz,
            "day": d_gz,
            "hour": h_gz,
            "year_stem": y_stem, "year_branch": y_branch, "year_branch_num": (y_idx % 12) + 1,
            "month_stem": m_stem, "month_branch": m_branch,
            "day_stem": d_stem, "day_branch": d_branch, "day_cycle_idx": d_idx,
            "hour_stem": h_stem, "hour_branch": h_branch, "hour_branch_num": h_branch_idx + 1, "hour_cycle_idx": h_idx,
        },
        "xun": {
            "hour_xun_shou": h_xun_shou,
            "hour_xun_liuyi": h_liuyi,
            "hour_void_branches": list(h_void),
            "hour_yima": _YIMA_BY_BRANCH[h_branch],
            "day_xun_shou": d_xun_shou,
            "day_xun_liuyi": d_liuyi,
            "day_void_branches": list(d_void),
        },
    }
