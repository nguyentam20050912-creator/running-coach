# -*- coding: utf-8 -*-
"""Logic thuần của AI Running Coach: lưu trữ SQLite WAL & Supabase, thuật toán VDOT + ACWR +
Chu kỳ hóa động (Adaptive Periodization) + Taper liên tục theo cự ly, kiểm tra kế hoạch 80/20,
dự đoán thành tích, phân tích FIT/GPX chuẩn Strava, theo dõi giày, gọi Gemini."""

import copy
import csv
import gzip as _gzip
import io
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile as _zipfile
from collections import deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ValidationError

try:
    import streamlit as st
except ImportError:
    st = None

try:
    from supabase import create_client
except ImportError:
    create_client = None

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None

try:
    import fitdecode
except ImportError:
    fitdecode = None

try:
    import gpxpy
except ImportError:
    gpxpy = None

try:
    from zoneinfo import ZoneInfo
    VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:
    VN_TZ = timezone(timedelta(hours=7))

# ==========================================
# CẤU HÌNH API KEYS & THỨ TỰ ƯU TIÊN MODEL AI
# ==========================================
HARDCODED_API_KEYS = [
    # Dán thẳng các API key của bạn vào đây, mỗi key 1 dòng:
    # "",
]

MODEL_PRIORITY = [
    "hydrogen",
    "gemini-3.8-flash",
]

# ==========================================
# HẰNG SỐ & NGƯỠNG KHOA HỌC THỂ THAO
# ==========================================
ALL_DAYS = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "Chủ Nhật"]
HALF_MARATHON_KM = 21.0975
FULL_MARATHON_KM = 42.195
GOALS = ["5K", "10K", "Half-Marathon (21K)", "Full Marathon (42K)", "Trail", "Phục hồi"]
GOAL_DISTANCE_KM = {
    "5K": 5.0,
    "10K": 10.0,
    "Half-Marathon (21K)": HALF_MARATHON_KM,
    "Full Marathon (42K)": FULL_MARATHON_KM,
}
_GOAL_DISTANCE_ALIASES = {
    **GOAL_DISTANCE_KM,
    "Half Marathon (21.1K)": HALF_MARATHON_KM,
    "Half-Marathon (21.1K)": HALF_MARATHON_KM,
    "Full Marathon (42.2K)": FULL_MARATHON_KM,
}

# Trần quãng đường 1 buổi tối đa theo mục tiêu (5K vẫn cần Long Run xây hiếu khí; 42K không vượt 32km / ~3 giờ)
GOAL_MAX_LONG_RUN_KM = {
    "5K": 12.0,
    "10K": 16.0,
    "Half-Marathon (21K)": 20.0,
    "Full Marathon (42K)": 32.0,
    "Trail": 32.0,
    "Phục hồi": 12.0,
}

# Số ngày Taper theo cự ly mục tiêu
GOAL_TAPER_DAYS = {
    "5K": 7,
    "10K": 10,
    "Half-Marathon (21K)": 14,
    "Full Marathon (42K)": 21,
    "Trail": 14,
    "Phục hồi": 7,
}

# Tỷ lệ % vận tốc so với vVO2max (Jack Daniels VDOT)
VDOT_ZONE_PCT = {
    "Easy Run": (0.65, 0.76),
    "Long Run": (0.68, 0.78),
    "Tempo": (0.81, 0.85),       # Marathon / Steady Tempo
    "Threshold": (0.86, 0.90),   # Lactate Threshold (~1h race pace)
    "Interval": (0.95, 1.00),    # VO2max intervals
}

MIN_PARTIAL_SPLIT_METERS = 30.0
WORKOUT_TYPES = ["Easy Run", "Long Run", "Interval", "Tempo", "Threshold", "Walk", "Rest"]
HARD_TYPES = ("Interval", "Tempo", "Threshold")
LOW_INTENSITY_TYPES = ("Easy Run", "Long Run", "Walk")

HR_SPIKE_BPM, HR_SPIKE_WINDOW_SEC = 20, 10
CADENCE_LOCK_MIN_HR, CADENCE_LOCK_TOL = 150, 3
HR_BAD_KM_RATIO = 0.25
HR_KM_JUMP_BPM = 20
DRIFT_WATCH_PCT, DRIFT_LIMIT_PCT = 5.0, 8.0
DRIFT_MIN_KM = 6
DRIFT_MIN_VALID_SHARE = 0.75
DRIFT_MAX_PACE_SPREAD = 1.25
DRIFT_MAX_ELE_PER_KM = 25.0
CONFIRM_RPE, CONFIRM_PAIN = 7, 3
HABIT_MIN_WEEKS, HABIT_LOG_WEEKS, HABIT_MAX_RULES = 2, 6, 5
HABIT_KM_DELTA = 1.0

# Chuẩn hóa Tăng tiến - Xả tải - ACWR cho mọi quy mô & thời lượng dự án
ACWR_MAX_RATIO = 1.30            # Ngưỡng an toàn Acute:Chronic Workload Ratio (Gabbett)
ACWR_REBOUND_RATIO = 1.35        # Trần ACWR nới nhẹ riêng tuần hồi tải ngay sau deload khỏe mạnh
DELOAD_KEEP_NORMAL = 0.82        # Tuần xả tải định kỳ: giữ 82% khối lượng (-18%)
DELOAD_KEEP_FATIGUE = 0.75       # Tuần xả tải sâu khi có đau/mệt mỏi: giữ 75% (-25%)
RAMP_MIN_RATE = 0.06             # Tốc độ tăng tối thiểu khi khối lượng nền đã cao (6%/tuần)
RAMP_MAX_RATE = 0.15             # Trần tăng tối đa khi nền thấp & thể trạng sung mãn (15%/tuần)
RAMP_SCALE_KM = 30.0             # Hằng số suy giảm theo quy mô khối lượng nền (km)
MAX_HARD_KM_SHARE = 0.28         # Trần km cường độ cao để bảo toàn chuẩn 80/20
MAX_LONG_RUN_SHARE = 0.35        # Long Run không vượt quá 35% tổng km tuần (khi >= 3 buổi)

PHASE_LABEL = {
    "Base": "Xây nền (Base)", "Build": "Tăng tiến (Build)", "Peak": "Đỉnh phong độ (Peak)",
    "Taper": "Giảm tải (Taper)", "Race": "Tuần thi đấu (Race)", "Maintain": "Duy trì nền tảng",
}

DayName = Literal["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "Chủ Nhật"]
WorkoutName = Literal["Easy Run", "Long Run", "Interval", "Tempo", "Threshold", "Walk", "Rest"]


class SessionModel(BaseModel):
    day: DayName
    workout_type: WorkoutName
    distance_km: float
    pace_target: str
    notes: str


class PlanModel(BaseModel):
    default_title: str
    week_summary: str
    schedule: list[SessionModel]


class AIOutputError(ValueError):
    """AI trả về dữ liệu không dùng được."""


# ==========================================
# TIỆN ÍCH CHUNG
# ==========================================
def new_id():
    return str(uuid.uuid4())[:8]


def to_float(v, default=None):
    if isinstance(v, (tuple, list)):
        v = v[0] if len(v) == 1 else None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if (math.isnan(f) or math.isinf(f)) else f


def round_half_km(val):
    return round(float(val) * 2) / 2.0


def to_text(v):
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s in ("nan", "<NA>", "None", "NaT") else s


def sanitize_api_keys(keys_source):
    if not keys_source:
        return []
    raw_list = keys_source.split(",") if isinstance(keys_source, str) else list(keys_source)
    out, seen = [], set()
    for item in raw_list:
        k = str(item or "").strip()
        if k and not k.startswith("YOUR_") and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def get_configured_api_keys():
    """Gộp API keys từ biến môi trường / st.secrets và HARDCODED_API_KEYS (loại trùng)."""
    combined = []
    for key_name in ("GEMINI_API_KEYS", "GEMINI_API_KEY"):
        secret_val = ""
        try:
            if st is not None:
                secret_val = st.secrets.get(key_name, "")
        except Exception:
            secret_val = ""
        env_val = secret_val or os.environ.get(key_name, "")
        if isinstance(env_val, (list, tuple)):
            combined.extend(str(x).strip() for x in env_val if str(x).strip())
        elif env_val:
            combined.extend(part.strip() for part in re.split(r"[,\n]+", str(env_val)) if part.strip())
    combined.extend(str(k).strip() for k in HARDCODED_API_KEYS if str(k).strip())
    return sanitize_api_keys(combined)


def now_vn():
    return datetime.now(VN_TZ)


def today_vn():
    return now_vn().date()


def monday_of(d):
    return d - timedelta(days=d.weekday())


def default_week_start(today=None):
    today = today or today_vn()
    mon = monday_of(today)
    return mon if today.weekday() <= 2 else mon + timedelta(days=7)


def parse_iso_date(s):
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def fmt_dm(iso):
    d = parse_iso_date(iso)
    return d.strftime("%d/%m") if d else ""


def week_range_text(week_start_iso):
    ws = parse_iso_date(week_start_iso)
    return f"{ws:%d/%m/%Y} – {ws + timedelta(days=6):%d/%m/%Y}" if ws else ""


def session_date(week_start, day):
    return (week_start + timedelta(days=ALL_DAYS.index(day))) if (day in ALL_DAYS and week_start is not None) else None


_DAY_ALIASES = {
    "thứ 2": "Thứ 2", "thứ hai": "Thứ 2", "t2": "Thứ 2", "monday": "Thứ 2",
    "thứ 3": "Thứ 3", "thứ ba": "Thứ 3", "t3": "Thứ 3", "tuesday": "Thứ 3",
    "thứ 4": "Thứ 4", "thứ tư": "Thứ 4", "t4": "Thứ 4", "wednesday": "Thứ 4",
    "thứ 5": "Thứ 5", "thứ năm": "Thứ 5", "t5": "Thứ 5", "thursday": "Thứ 5",
    "thứ 6": "Thứ 6", "thứ sáu": "Thứ 6", "t6": "Thứ 6", "friday": "Thứ 6",
    "thứ 7": "Thứ 7", "thứ bảy": "Thứ 7", "t7": "Thứ 7", "saturday": "Thứ 7",
    "chủ nhật": "Chủ Nhật", "cn": "Chủ Nhật", "sunday": "Chủ Nhật",
}


def normalize_day(day_str):
    s = str(day_str or "").strip()
    return _DAY_ALIASES.get(s.lower(), s)


_TYPE_ALIASES = {
    **{t.lower(): t for t in WORKOUT_TYPES},
    "easy": "Easy Run", "long": "Long Run", "recovery": "Easy Run",
    "recovery run": "Easy Run", "intervals": "Interval", "rest day": "Rest",
}


def normalize_type(s):
    return _TYPE_ALIASES.get(str(s or "").strip().lower())


# ==========================================
# PACE, THỜI GIAN, VDOT & CÔNG CỤ DỰ ĐOÁN
# ==========================================
_PACE_RE = re.compile(r"(\d{1,2}):([0-5]\d)")


def validate_pace(pace_str):
    s = (pace_str or "").strip()
    return bool(re.fullmatch(r"\d{1,2}:[0-5]\d", s)) and (pace_to_sec(s) or 0) > 0


def pace_to_sec(s):
    m = _PACE_RE.search(str(s or ""))
    return (int(m.group(1)) * 60 + int(m.group(2))) if m else None


def sec_to_pace(sec):
    sec = max(0, int(round(sec)))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def format_duration(total_sec):
    total_sec = max(0, int(round(total_sec)))
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def parse_duration(s):
    parts = str(s or "").strip().split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    if len(nums) == 3:
        h, m, sec = nums
        if m > 59 or sec > 59:
            return None
        total = h * 3600 + m * 60 + sec
    else:
        m, sec = nums
        if sec > 59:
            return None
        total = m * 60 + sec
    return total or None


def goal_distance_km(goal_name):
    return _GOAL_DISTANCE_ALIASES.get(str(goal_name).strip()) if goal_name else None


def taper_days_for_goal(goal_name):
    return GOAL_TAPER_DAYS.get(str(goal_name or "").strip(), 14)


def resolve_target_pace(profile):
    if not isinstance(profile, dict):
        return "05:30"
    dist = goal_distance_km(profile.get("goal"))
    t = parse_duration(profile.get("target_time"))
    if dist and dist > 0 and t and t > 0:
        pace_sec = float(t) / float(dist)
        if 60.0 <= pace_sec <= 3600.0:
            return sec_to_pace(pace_sec)
    fallback = pace_to_sec(to_text(profile.get("target_pace")))
    return sec_to_pace(fallback) if fallback else "05:30"


def _daniels_vo2(v_m_per_min):
    return -4.60 + 0.182258 * v_m_per_min + 0.000104 * (v_m_per_min ** 2)


def _daniels_pct_max(t_min):
    return 0.8 + 0.1894393 * math.exp(-0.012778 * t_min) + 0.2989558 * math.exp(-0.1932605 * t_min)


def compute_vdot(dist_km, time_sec):
    """Tính chỉ số VDOT chuẩn Jack Daniels & Gilbert từ cự ly (km) và thời gian (giây)."""
    if not dist_km or not time_sec or dist_km <= 0 or time_sec <= 0:
        return None
    t_min = float(time_sec) / 60.0
    v = (float(dist_km) * 1000.0) / t_min
    pct = _daniels_pct_max(t_min)
    if pct <= 0:
        return None
    vdot = _daniels_vo2(v) / pct
    return max(20.0, min(85.0, vdot))


def vdot_to_vvo2max_m_per_min(vdot):
    """Giải phương trình bậc 2 ngược từ VDOT -> vận tốc tại 100% VO2max (m/phút)."""
    if not vdot or vdot <= 0:
        return None
    a, b, c = 0.000104, 0.182258, -4.60 - float(vdot)
    disc = b * b - 4.0 * a * c
    if disc < 0:
        return None
    return (-b + math.sqrt(disc)) / (2.0 * a)


def predict_race_times(known_dist_km, known_time_sec):
    if not known_dist_km or not known_time_sec or known_dist_km <= 0 or known_time_sec <= 0:
        return []
    results = []
    for label in ("5K", "10K", "Half-Marathon (21K)", "Full Marathon (42K)"):
        d2 = GOAL_DISTANCE_KM[label]
        t2 = known_time_sec * ((d2 / known_dist_km) ** 1.06)
        results.append({
            "distance": label,
            "predicted_time": format_duration(t2),
            "avg_pace": f"{sec_to_pace(t2 / d2)} /km",
        })
    return results


def compute_hr_zones(max_hr):
    if not max_hr or max_hr < 100:
        return []
    zones = [
        ("Zone 1 - Phục hồi (Recovery)", 0.50, 0.60, "Đi bộ nhanh, thả lỏng sau bài nặng"),
        ("Zone 2 - Nền tảng (Aerobic / Easy)", 0.60, 0.70, "Đốt mỡ, xây hệ tim mạch, nói chuyện thoải mái"),
        ("Zone 3 - Nhịp độ (Tempo / Marathon)", 0.70, 0.80, "Tăng sức bền tốc độ, hơi thở sâu nhưng kiểm soát"),
        ("Zone 4 - Ngưỡng (Threshold)", 0.80, 0.90, "Chịu đựng axit lactic, chạy ngưỡng 10K–21K"),
        ("Zone 5 - Tối đa (VO2 Max / Interval)", 0.90, 1.00, "Bứt tốc ngắn, cải thiện công suất tối đa"),
    ]
    return [
        {
            "zone": name,
            "bpm": f"{int(round(max_hr * lo))} – {int(round(max_hr * hi))} bpm",
            "percent": f"{int(lo * 100)}–{int(hi * 100)}%",
            "purpose": desc,
        }
        for name, lo, hi, desc in zones
    ]


# ==========================================
# PHÂN TÍCH FILE HOẠT ĐỘNG (.FIT / .GPX) CHUẨN STRAVA
# ==========================================
def _haversine_m(lat1, lon1, lat2, lon2):
    R = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * R * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def _norm_coord(raw_val, limit):
    if raw_val is None:
        return None
    v = float(raw_val)
    if abs(v) > 180.0:
        if v >= 2147483648.0:
            v -= 4294967296.0
        v = v * (180.0 / 2147483648.0)
    return v if (-limit <= v <= limit and abs(v) > 1e-6) else None


def _safe_dt_seconds(t_prev, t_curr):
    if t_prev is None or t_curr is None:
        return None
    if t_prev.tzinfo is None:
        t_prev = t_prev.replace(tzinfo=timezone.utc)
    if t_curr.tzinfo is None:
        t_curr = t_curr.replace(tzinfo=timezone.utc)
    return (t_curr - t_prev).total_seconds()


def _aggregate_splits(points, session_override=None):
    if not points and session_override and session_override.get("total_distance") and session_override.get("total_timer_time"):
        td = float(session_override["total_distance"])
        tt = float(session_override["total_timer_time"])
        if td > 0 and tt > 0:
            n_steps = max(1, int(round(tt / 5.0)))
            points = [(td / n_steps, tt / n_steps, None, None, None) for _ in range(n_steps)]

    if not points:
        diag = session_override.get("_diag", "") if session_override else ""
        raise ValueError(f"File không có dữ liệu tọa độ hoặc quãng đường hợp lệ. {diag}".strip())

    raw_dist = sum(p[0] for p in points)
    raw_time = sum(p[1] for p in points)
    dist_scale = (float(session_override["total_distance"]) / raw_dist) if (session_override and session_override.get("total_distance") and raw_dist > 0) else 1.0
    time_scale = (float(session_override["total_timer_time"]) / raw_time) if (session_override and session_override.get("total_timer_time") and raw_time > 0) else 1.0

    splits = []
    cur_km_idx = 1
    km_dist, km_time = 0.0, 0.0
    hrs, cads = [], []
    ele_gain = 0.0
    ele_window = deque(maxlen=5)
    last_smooth_ele = None

    total_dist, total_time, total_ele_gain = 0.0, 0.0, 0.0
    all_hrs, all_cads = [], []
    hr_hist = deque()
    km_hr_n, km_hr_bad = 0, 0

    for d_raw, dt_raw, hr, cad, ele in points:
        d_m = d_raw * dist_scale
        dt_s = dt_raw * time_scale
        total_dist += d_m
        total_time += dt_s
        km_dist += d_m
        km_time += dt_s

        if hr and 40 <= hr <= 230:
            hrs.append(hr)
            all_hrs.append(hr)
            while hr_hist and total_time - hr_hist[0][0] > HR_SPIKE_WINDOW_SEC:
                hr_hist.popleft()
            spike = any(abs(hr - h) > HR_SPIKE_BPM for _, h in hr_hist)
            hr_hist.append((total_time, hr))
            spm_now = (cad * 2 if cad < 120 else cad) if (cad and cad > 0) else None
            km_hr_n += 1
            if spike or (spm_now and hr >= CADENCE_LOCK_MIN_HR and abs(hr - spm_now) <= CADENCE_LOCK_TOL):
                km_hr_bad += 1

        if cad and cad > 0:
            spm = cad * 2 if cad < 120 else cad
            if 100 <= spm <= 240:
                cads.append(spm)
                all_cads.append(spm)

        if ele is not None:
            ele_window.append(ele)
            if len(ele_window) == 5:
                avg_ele = sum(ele_window) / 5.0
                if last_smooth_ele is None:
                    last_smooth_ele = avg_ele
                else:
                    diff = avg_ele - last_smooth_ele
                    if 1.5 <= diff < 15.0:
                        ele_gain += diff
                        total_ele_gain += diff
                        last_smooth_ele = avg_ele
                    elif diff < -1.5:
                        last_smooth_ele = avg_ele

        while km_dist >= 999.999:
            ratio = min(1.0, 1000.0 / km_dist) if km_dist > 0 else 1.0
            split_time = km_time * ratio
            splits.append({
                "km_label": f"Km {cur_km_idx}",
                "km_num": cur_km_idx,
                "distance_km": 1.0,
                "pace_sec": round(split_time),
                "pace_str": sec_to_pace(split_time),
                "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
                "avg_cadence": round(sum(cads) / len(cads)) if cads else None,
                "ele_gain": round(ele_gain * ratio, 1),
                "hr_bad_ratio": round(km_hr_bad / km_hr_n, 2) if km_hr_n else None,
            })
            cur_km_idx += 1
            km_dist = max(0.0, km_dist - 1000.0)
            km_time = max(0.0, km_time - split_time)
            ele_gain *= (1.0 - ratio)
            hrs, cads = [], []
            km_hr_n, km_hr_bad = 0, 0

    if km_dist >= MIN_PARTIAL_SPLIT_METERS:
        pace_sec = (km_time / (km_dist / 1000.0)) if km_dist > 0 else 0
        rem_km = round(km_dist / 1000.0, 2)
        splits.append({
            "km_label": f"Km {cur_km_idx} ({rem_km:.2f})",
            "km_num": cur_km_idx,
            "distance_km": rem_km,
            "pace_sec": round(pace_sec),
            "pace_str": sec_to_pace(pace_sec),
            "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
            "avg_cadence": round(sum(cads) / len(cads)) if cads else None,
            "ele_gain": round(ele_gain, 1),
            "hr_bad_ratio": round(km_hr_bad / km_hr_n, 2) if km_hr_n else None,
        })

    if session_override:
        if session_override.get("total_distance"):
            total_dist = float(session_override["total_distance"])
        if session_override.get("total_timer_time"):
            total_time = float(session_override["total_timer_time"])
        if session_override.get("total_ascent") is not None:
            total_ele_gain = float(session_override["total_ascent"])

    avg_pace_sec = (total_time / (total_dist / 1000.0)) if total_dist > 0 else 0
    return {
        "distance_km": round(total_dist / 1000.0, 2),
        "duration_sec": round(total_time),
        "avg_pace": sec_to_pace(avg_pace_sec) if avg_pace_sec > 0 else "",
        "avg_hr": round(sum(all_hrs) / len(all_hrs)) if all_hrs else None,
        "avg_cadence": round(sum(all_cads) / len(all_cads)) if all_cads else None,
        "total_ele_gain": round(total_ele_gain, 1),
        "splits": splits,
    }


def _records_to_points(records, mode="auto"):
    points = []
    prev_dist, prev_ts, prev_lat, prev_lon = None, None, None, None
    pend_dist, pend_dt = 0.0, 0.0
    pend_hrs, pend_cads = [], []
    pend_ele = None
    is_paused = False

    for rec in records:
        if rec[0] == "event":
            if rec[1] == "stop":
                is_paused = True
            elif rec[1] == "start":
                is_paused = False
                prev_ts = None
            continue

        _, ts_sec, dist, lat, lon, spd, hr, cad, ele = rec

        if prev_ts is None:
            prev_ts = ts_sec if ts_sec is not None else 0.0
            if dist is not None and dist >= 0:
                prev_dist = dist
            if lat is not None and lon is not None:
                prev_lat, prev_lon = lat, lon
            if hr and 40 <= hr <= 230:
                pend_hrs.append(hr)
            if cad and cad > 0:
                pend_cads.append(cad)
            if ele is not None:
                pend_ele = ele
            continue

        if ts_sec is not None:
            dt_s = ts_sec - prev_ts
            if dt_s < 0:
                prev_ts = ts_sec
                continue
            prev_ts = ts_sec
        else:
            dt_s = 1.0

        d_dist = 0.0
        if dist is not None and dist >= 0:
            if prev_dist is not None and dist >= prev_dist:
                d_dist = dist - prev_dist
            prev_dist = dist

        d_gps = 0.0
        if lat is not None and lon is not None:
            if prev_lat is not None and prev_lon is not None:
                step_m = _haversine_m(prev_lat, prev_lon, lat, lon)
                if step_m < 500.0:
                    d_gps = step_m
            prev_lat, prev_lon = lat, lon

        d_spd = (spd * dt_s) if (spd is not None and spd > 0 and dt_s > 0) else 0.0

        if mode == "dist":
            d_m = d_dist if d_dist > 0 else d_gps
        elif mode == "gps":
            d_m = d_gps if d_gps > 0 else d_dist
        elif mode == "speed":
            d_m = d_spd
        else:
            d_m = max(d_dist, d_gps) if max(d_dist, d_gps) > 0 else d_spd

        if is_paused:
            if 0 < dt_s <= 20.0 and d_m > 0.3:
                is_paused = False
            else:
                pend_dist, pend_dt, pend_hrs, pend_cads, pend_ele = 0.0, 0.0, [], [], None
                continue

        if dt_s > 600.0:
            pend_dist, pend_dt, pend_hrs, pend_cads, pend_ele = 0.0, 0.0, [], [], None
            continue

        pend_dist += d_m
        pend_dt += dt_s
        if hr and 40 <= hr <= 230:
            pend_hrs.append(hr)
        if cad and cad > 0:
            pend_cads.append(cad)
        if ele is not None:
            pend_ele = ele

        if pend_dt <= 0 or (pend_dist <= 0.0 and pend_dt < 12.0):
            continue

        if pend_dist > 0.0 and 0.05 <= (pend_dist / pend_dt) <= 25.0:
            points.append((
                pend_dist, pend_dt,
                (sum(pend_hrs) / len(pend_hrs)) if pend_hrs else None,
                (sum(pend_cads) / len(pend_cads)) if pend_cads else None,
                pend_ele,
            ))

        pend_dist, pend_dt, pend_hrs, pend_cads, pend_ele = 0.0, 0.0, [], [], None

    return points


def _finalize_fit_records(records, session_info):
    rec_rows = [r for r in records if r[0] == "record"]
    gps_cnt = sum(1 for r in rec_rows if r[3] is not None and r[4] is not None)
    dist_vals = [r[2] for r in rec_rows if r[2] is not None and r[2] > 0]

    session_info = dict(session_info or {})
    session_info["_diag"] = (
        f"(Chi tiết file: {len(rec_rows)} records, {gps_cnt} điểm GPS, "
        f"max_dist={round(max(dist_vals), 1) if dist_vals else 0}m, "
        f"session_dist={round(session_info.get('total_distance') or 0, 1)}m)"
    )

    best_points = []
    for mode in ("dist", "gps", "auto", "speed"):
        pts = _records_to_points(records, mode=mode)
        tot_d = sum(p[0] for p in pts)
        if tot_d >= 50.0:
            best_points = pts
            break
        if tot_d > sum(p[0] for p in best_points):
            best_points = pts

    if not best_points and rec_rows:
        ts_list = [r[1] for r in rec_rows if r[1] is not None]
        dur_s = (ts_list[-1] - ts_list[0]) if (len(ts_list) >= 2 and ts_list[-1] > ts_list[0]) else float(len(rec_rows))
        if session_info.get("total_timer_time"):
            dur_s = float(session_info["total_timer_time"])
        hrs_only = [r[6] for r in rec_rows if r[6] and 40 <= r[6] <= 230]
        cads_raw = [r[7] for r in rec_rows if r[7] and r[7] > 0]
        cads_only = [c for c in ((x * 2 if x < 120 else x) for x in cads_raw) if 100 <= c <= 240]
        dist_m = float(session_info.get("total_distance") or (max(dist_vals) if dist_vals else 0.0))
        avg_pace = sec_to_pace(dur_s / (dist_m / 1000.0)) if (dist_m > 0 and dur_s > 0) else ""
        return {
            "distance_km": round(dist_m / 1000.0, 2),
            "duration_sec": max(1, round(dur_s)),
            "avg_pace": avg_pace,
            "avg_hr": round(sum(hrs_only) / len(hrs_only)) if hrs_only else None,
            "avg_cadence": round(sum(cads_only) / len(cads_only)) if cads_only else None,
            "total_ele_gain": round(float(session_info.get("total_ascent") or 0.0), 1),
            "splits": [],
        }

    return _aggregate_splits(best_points, session_override=session_info)


_FIT_BASE_TYPES = {
    0x00: ("B", 1, 0xFF), 0x01: ("b", 1, 0x7F), 0x02: ("B", 1, 0xFF),
    0x83: ("h", 2, 0x7FFF), 0x84: ("H", 2, 0xFFFF), 0x85: ("i", 4, 0x7FFFFFFF),
    0x86: ("I", 4, 0xFFFFFFFF), 0x07: ("s", 1, None), 0x88: ("f", 4, None),
    0x89: ("d", 8, None), 0x0A: ("B", 1, 0x00), 0x8B: ("H", 2, 0x0000),
    0x8C: ("I", 4, 0x00000000), 0x0D: ("B", 1, None), 0x8E: ("q", 8, 0x7FFFFFFFFFFFFFFF),
    0x8F: ("Q", 8, 0xFFFFFFFFFFFFFFFF), 0x90: ("Q", 8, 0x0000000000000000),
}


def _parse_fit_raw_binary(raw_bytes, session_override=None):
    if len(raw_bytes) < 14:
        raise ValueError("File .fit quá ngắn hoặc bị hỏng.")
    header_size = raw_bytes[0]
    if header_size < 12 or len(raw_bytes) < header_size or raw_bytes[8:12] != b".FIT":
        raise ValueError("File không đúng định dạng FIT chuẩn.")

    data_size = struct.unpack("<I", raw_bytes[4:8])[0]
    end_pos = max(header_size, len(raw_bytes) - 2) if (data_size == 0 or header_size + data_size > len(raw_bytes)) else (header_size + data_size)
    pos = header_size

    defs, records, last_base_ts, session_info = {}, [], None, {}
    lap_dist, lap_time = 0.0, 0.0

    while pos < end_pos:
        rh = raw_bytes[pos]
        pos += 1

        if rh & 0x80:
            lmt = (rh >> 5) & 0x03
            ts_offset = rh & 0x1F
            defn = defs.get(lmt)
            if not defn:
                break
            comp_ts = None
            if last_base_ts is not None:
                comp_ts = (last_base_ts & ~0x1F) + ts_offset
                if ts_offset < (last_base_ts & 0x1F):
                    comp_ts += 0x20
                last_base_ts = comp_ts
        elif rh & 0x40:
            if pos + 5 > end_pos:
                break
            lmt = rh & 0x0F
            has_dev = bool(rh & 0x20)
            arch = ">" if raw_bytes[pos + 1] == 1 else "<"
            gmn = struct.unpack(arch + "H", raw_bytes[pos + 2:pos + 4])[0]
            n_fields = raw_bytes[pos + 4]
            pos += 5
            if pos + n_fields * 3 > end_pos:
                break
            f_specs = []
            for _ in range(n_fields):
                f_specs.append((raw_bytes[pos], raw_bytes[pos + 1], raw_bytes[pos + 2]))
                pos += 3
            dev_bytes = 0
            if has_dev and pos < end_pos:
                n_dev = raw_bytes[pos]
                pos += 1
                for _ in range(n_dev):
                    if pos + 3 <= end_pos:
                        dev_bytes += raw_bytes[pos + 1]
                        pos += 3
            defs[lmt] = (arch, gmn, f_specs, dev_bytes)
            continue
        else:
            defn = defs.get(rh & 0x0F)
            if not defn:
                break
            comp_ts = None

        arch, gmn, f_specs, dev_bytes = defn
        vals = {253: comp_ts} if comp_ts is not None else {}

        for fnum, fsize, btype in f_specs:
            if pos + fsize > end_pos:
                pos = end_pos
                break
            chunk = raw_bytes[pos:pos + fsize]
            pos += fsize
            info = _FIT_BASE_TYPES.get(btype)
            if not info or info[0] == "s":
                continue
            fmt_ch, unit_sz, invalid_val = info
            count = fsize // unit_sz
            if count == 1:
                v = struct.unpack(arch + fmt_ch, chunk)[0]
                if invalid_val is None or v != invalid_val:
                    vals[fnum] = v
                    if fnum == 253:
                        last_base_ts = v
            elif count > 1:
                arr = struct.unpack(arch + (fmt_ch * count), chunk[:count * unit_sz])
                valid_arr = [x for x in arr if invalid_val is None or x != invalid_val]
                if valid_arr:
                    vals[fnum] = valid_arr[0]

        pos = min(end_pos, pos + dev_bytes)

        if gmn == 21 and vals.get(0) == 0:
            et = vals.get(1)
            if et in (1, 4):
                records.append(("event", "stop"))
            elif et == 0:
                records.append(("event", "start"))
        elif gmn == 19:
            if 9 in vals and vals[9] > 0:
                lap_dist += vals[9] / 100.0
            if 8 in vals and vals[8] > 0:
                lap_time += vals[8] / 1000.0
        elif gmn == 18:
            if 9 in vals and vals[9] > 0:
                session_info["total_distance"] = vals[9] / 100.0
            if 8 in vals and vals[8] > 0:
                session_info["total_timer_time"] = vals[8] / 1000.0
            if 22 in vals:
                session_info["total_ascent"] = float(vals[22])
        elif gmn == 20:
            ts_raw = float(vals[253]) if 253 in vals else None
            dist = (vals[5] / 100.0) if 5 in vals else None
            hr = float(vals[3]) if 3 in vals else None
            cad = float(vals[4]) if 4 in vals else None
            ele = ((vals[78] / 5.0) - 500.0) if 78 in vals else (((vals[2] / 5.0) - 500.0) if 2 in vals else None)
            spd = (vals[73] / 1000.0) if 73 in vals else ((vals[6] / 1000.0) if 6 in vals else None)
            records.append(("record", ts_raw, dist, _norm_coord(vals.get(0), 90.0), _norm_coord(vals.get(1), 180.0), spd, hr, cad, ele))

    if not session_info.get("total_distance") and lap_dist > 0:
        session_info["total_distance"] = lap_dist
    if not session_info.get("total_timer_time") and lap_time > 0:
        session_info["total_timer_time"] = lap_time
    if session_override:
        session_info.update(session_override)

    return _finalize_fit_records
