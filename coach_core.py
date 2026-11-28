# -*- coding: utf-8 -*-
"""Logic thuần của AI Running Coach: lưu trữ SQLite WAL & Supabase, thuật toán VDOT + ACWR +
Phân kỳ động (Universal Periodization) + Taper liên tục theo cự ly, kiểm tra kế hoạch 80/20,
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

# Trần quãng đường 1 buổi tối đa theo mục tiêu (khoa học: 5K vẫn cần Long Run xây hiếu khí; 42K không vượt 32km / ~3 giờ)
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

# Tỷ lệ % vận tốc so với vVO2max (Jack Daniels VDOT) -> đảm bảo thứ tự sinh lý ở MỌI cự ly & trình độ
# (low_pct = chậm hơn -> pace lớn hơn; high_pct = nhanh hơn -> pace nhỏ hơn)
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

# Tham số chuẩn hóa Tăng tiến - Xả tải - ACWR (dùng chung cho mọi độ dài dự án)
ACWR_MAX_RATIO = 1.30            # Ngưỡng an toàn Acute:Chronic Workload Ratio thông thường (Gabbett)
ACWR_REBOUND_RATIO = 1.35        # Nới nhẹ riêng tuần hồi tải ngay sau deload để tránh kẹt trần
DELOAD_KEEP_NORMAL = 0.82        # Tuần xả tải định kỳ: giữ 82% khối lượng (-18%)
DELOAD_KEEP_FATIGUE = 0.75       # Tuần xả tải sâu khi có dấu hiệu đau/mệt mỏi: giữ 75% (-25%)
RAMP_MIN_RATE = 0.06             # Tốc độ tăng tối thiểu khi nền khối lượng đã cao (6%/tuần)
RAMP_MAX_RATE = 0.15             # Trần tăng tối đa khi nền thấp & thể trạng sung mãn (15%/tuần)
RAMP_SCALE_KM = 30.0             # Hằng số suy giảm theo quy mô khối lượng nền (km)
MAX_HARD_KM_SHARE = 0.28         # Trần km cường độ cao để bảo toàn chuẩn 80/20
MAX_LONG_RUN_SHARE = 0.35        # Long Run không vượt quá 35% tổng km tuần (khi >=3 buổi)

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
        return datetime.strptime(str(s), "%Y-%m-%d").date()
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

    return _finalize_fit_records(records, session_info)


def _make_safe_fit_processor():
    class _SafeFitProcessor(fitdecode.StandardUnitsDataProcessor):
        def _process_field(self, frame, field):
            val = getattr(field, "value", None)
            if isinstance(val, (tuple, list)):
                if len(val) == 1:
                    field.value = val[0]
                else:
                    return
            try:
                super()._process_field(frame, field)
            except Exception:
                pass
    return _SafeFitProcessor()


def _parse_fit_with_fitdecode(raw_bytes, session_override=None):
    records, session_info = [], {}
    lap_dist, lap_time = 0.0, 0.0

    if len(raw_bytes) >= 14 and raw_bytes[8:12] == b".FIT":
        h_sz = raw_bytes[0]
        if struct.unpack("<I", raw_bytes[4:8])[0] == 0 and len(raw_bytes) > h_sz + 2:
            raw_bytes = raw_bytes[:4] + struct.pack("<I", len(raw_bytes) - h_sz - 2) + raw_bytes[8:]

    reader_kwargs = {"processor": _make_safe_fit_processor()}
    if hasattr(fitdecode, "CrcCheck"):
        reader_kwargs["check_crc"] = fitdecode.CrcCheck.DISABLED

    with fitdecode.FitReader(io.BytesIO(raw_bytes), **reader_kwargs) as fit:
        for frame in fit:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                continue
            fields = {f.name: f.value for f in frame.fields}
            if frame.name == "event":
                if fields.get("event") in ("timer", 0):
                    etype = fields.get("event_type")
                    if etype in ("stop", "stop_all", 1, 4):
                        records.append(("event", "stop"))
                    elif etype in ("start", 0):
                        records.append(("event", "start"))
            elif frame.name == "lap":
                if to_float(fields.get("total_distance")):
                    lap_dist += to_float(fields.get("total_distance"))
                if to_float(fields.get("total_timer_time")):
                    lap_time += to_float(fields.get("total_timer_time"))
            elif frame.name == "session":
                if to_float(fields.get("total_distance")):
                    session_info["total_distance"] = to_float(fields.get("total_distance"))
                if to_float(fields.get("total_timer_time")):
                    session_info["total_timer_time"] = to_float(fields.get("total_timer_time"))
                if to_float(fields.get("total_ascent")) is not None:
                    session_info["total_ascent"] = to_float(fields.get("total_ascent"))
            elif frame.name == "record":
                ts = fields.get("timestamp")
                ts_sec = ts.timestamp() if isinstance(ts, datetime) else to_float(ts)
                ele = to_float(fields.get("enhanced_altitude"))
                if ele is None:
                    ele = to_float(fields.get("altitude"))
                spd = to_float(fields.get("enhanced_speed"))
                if spd is None:
                    spd = to_float(fields.get("speed"))
                records.append((
                    "record", ts_sec, to_float(fields.get("distance")),
                    _norm_coord(to_float(fields.get("position_lat")), 90.0),
                    _norm_coord(to_float(fields.get("position_long")), 180.0),
                    spd, to_float(fields.get("heart_rate")), to_float(fields.get("cadence")), ele,
                ))

    if not session_info.get("total_distance") and lap_dist > 0:
        session_info["total_distance"] = lap_dist
    if not session_info.get("total_timer_time") and lap_time > 0:
        session_info["total_timer_time"] = lap_time
    if session_override:
        session_info.update(session_override)

    return _finalize_fit_records(records, session_info)


def _parse_fit_bytes(raw_bytes, session_override=None):
    if raw_bytes[:2] == b"\x1f\x8b":
        raw_bytes = _gzip.decompress(raw_bytes)
    elif raw_bytes[:4] == b"PK\x03\x04":
        with _zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            for name in zf.namelist():
                if name.lower().endswith((".fit", ".gpx")):
                    raw_bytes = zf.read(name)
                    break

    if raw_bytes.lstrip()[:30].startswith((b"<?xml", b"<gpx")):
        return _parse_gpx_bytes(raw_bytes, session_override=session_override)

    if fitdecode is not None:
        try:
            return _parse_fit_with_fitdecode(raw_bytes, session_override=session_override)
        except Exception:
            pass
    return _parse_fit_raw_binary(raw_bytes, session_override=session_override)


def _parse_iso_gpx_time(ts_str):
    if not ts_str:
        return None
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _extract_gpx_segments_xml(raw_bytes):
    root = ET.fromstring(raw_bytes.decode("utf-8", errors="ignore"))
    segments = []
    for trkseg in root.iter():
        if not trkseg.tag.lower().endswith("trkseg"):
            continue
        seg = []
        for trkpt in trkseg:
            if not trkpt.tag.lower().endswith("trkpt"):
                continue
            lat, lon = to_float(trkpt.attrib.get("lat")), to_float(trkpt.attrib.get("lon"))
            if lat is None or lon is None:
                continue
            ele, pt_time, hr, cad, acc = None, None, None, None, None
            for child in trkpt.iter():
                tag = child.tag.lower()
                txt = (child.text or "").strip()
                if not txt:
                    continue
                if tag.endswith("ele"):
                    ele = to_float(txt)
                elif tag.endswith("time"):
                    pt_time = _parse_iso_gpx_time(txt)
                elif tag.endswith(("hr", "heartrate")):
                    hr = to_float(txt)
                elif tag.endswith(("cad", "cadence")):
                    cad = to_float(txt)
                elif tag.endswith("hdop"):
                    v = to_float(txt)
                    if v is not None:
                        acc = v * 5.0
                elif tag.endswith(("accuracy", "hacc")):
                    acc = to_float(txt)
            seg.append((lat, lon, ele, pt_time, hr, cad, acc))
        if len(seg) >= 2:
            segments.append(seg)
    return segments


def _filter_gpx_segment(seg):
    filtered = [pt for pt in seg if pt[6] is None or pt[6] <= 30.0]
    return filtered if len(filtered) >= 2 else seg


def _parse_gpx_bytes(raw_bytes, session_override=None):
    segments = []
    if gpxpy is not None:
        try:
            gpx = gpxpy.parse(raw_bytes.decode("utf-8", errors="ignore"))
            for track in gpx.tracks:
                for segment in track.segments:
                    if len(segment.points) < 2:
                        continue
                    seg = []
                    for pt in segment.points:
                        hr, cad = None, None
                        acc = float(pt.horizontal_dilution) * 5.0 if getattr(pt, "horizontal_dilution", None) else None
                        for ext in pt.extensions:
                            for child in ext.iter():
                                tag = child.tag.lower()
                                if tag.endswith(("hr", "heartrate")) and child.text:
                                    hr = to_float(child.text)
                                elif tag.endswith(("cad", "cadence")) and child.text:
                                    cad = to_float(child.text)
                                elif tag.endswith(("accuracy", "hacc")) and child.text:
                                    acc = to_float(child.text)
                        seg.append((pt.latitude, pt.longitude, pt.elevation, pt.time, hr, cad, acc))
                    segments.append(seg)
        except Exception:
            segments = _extract_gpx_segments_xml(raw_bytes)
    else:
        segments = _extract_gpx_segments_xml(raw_bytes)

    points, has_any_time = [], False

    for raw_seg in segments:
        seg = _filter_gpx_segment(raw_seg)
        raw_steps = []
        prev_lat, prev_lon, _, prev_time, _, _, _ = seg[0]
        for lat, lon, ele, pt_time, hr, cad, _ in seg[1:]:
            d_m = _haversine_m(prev_lat, prev_lon, lat, lon)
            dt_raw = _safe_dt_seconds(prev_time, pt_time)
            if dt_raw is not None:
                has_any_time = True
                dt_s = max(0.0, dt_raw)
            else:
                dt_s = 1.0
            prev_lat, prev_lon, prev_time = lat, lon, pt_time

            if dt_s <= 0:
                continue
            if dt_s > 10.0:
                raw_steps.append(None)
                continue
            if (d_m / dt_s) > 11.0 or d_m > 100.0:
                continue
            raw_steps.append((d_m, dt_s, hr, cad, ele))

        n = len(raw_steps)
        for i, step in enumerate(raw_steps):
            if step is None:
                continue
            if not has_any_time:
                points.append(step)
                continue
            w_dist, w_time = 0.0, 0.0
            for j in range(max(0, i - 2), min(n, i + 3)):
                if raw_steps[j] is not None:
                    w_dist += raw_steps[j][0]
                    w_time += raw_steps[j][1]
            if w_time > 0 and (w_dist / w_time) >= 0.85:
                points.append(step)

    res = _aggregate_splits(points, session_override=session_override)
    if not has_any_time and not (session_override and session_override.get("total_timer_time")):
        res["duration_sec"] = 0
        res["avg_pace"] = ""
        for sp in res["splits"]:
            sp["pace_sec"] = 0
            sp["pace_str"] = ""
    return res


def parse_activity_file(filename, raw_bytes, strava_km=None, strava_time_sec=None):
    """Phân tích tệp .fit hoặc .gpx tải lên từ Strava / Garmin. Mọi lỗi đều chuẩn hóa về ValueError."""
    fname = (filename or "").lower()
    session_override = {}
    if strava_km and strava_km > 0:
        session_override["total_distance"] = float(strava_km) * 1000.0
    if strava_time_sec and strava_time_sec > 0:
        session_override["total_timer_time"] = float(strava_time_sec)
    override_arg = session_override or None

    try:
        if fname.endswith(".fit"):
            res = _parse_fit_bytes(raw_bytes, session_override=override_arg)
        elif fname.endswith(".gpx"):
            res = _parse_gpx_bytes(raw_bytes, session_override=override_arg)
        else:
            raise ValueError("Chỉ hỗ trợ định dạng .fit hoặc .gpx.")
    except ValueError:
        raise
    except (RuntimeError, OSError, UnicodeDecodeError, struct.error, ET.ParseError, _zipfile.BadZipFile) as e:
        raise ValueError(f"Không đọc được cấu trúc tệp hoạt động ({type(e).__name__}): {e}") from e
    except Exception as e:
        raise ValueError(f"Lỗi xử lý tệp hoạt động ({type(e).__name__}): {e}") from e

    res["source_file"] = filename
    return res


# ==========================================
# THEO DÕI GIÀY CHẠY (GEAR TRACKER)
# ==========================================
def compute_shoe_stats(project):
    shoes = project.get("shoes", [])
    plans = project.get("plans", [])
    default_shoe_id = next((s["id"] for s in shoes if s.get("is_default")), None)

    km_by_shoe = {s["id"]: float(s.get("initial_km") or 0.0) for s in shoes}
    runs_by_shoe = {s["id"]: 0 for s in shoes}

    for p in plans:
        for it in p.get("schedule", []):
            if is_run(it) and it.get("completed"):
                k = km_done(it)
                if k <= 0:
                    continue
                sid = it.get("shoe_id") or default_shoe_id
                if sid and sid in km_by_shoe:
                    km_by_shoe[sid] += k
                    runs_by_shoe[sid] += 1

    out = []
    for s in shoes:
        sid = s["id"]
        total_km = round(km_by_shoe.get(sid, 0.0), 1)
        max_km = max(100.0, float(s.get("max_km") or 700.0))
        pct = min(100, int(round(total_km / max_km * 100)))
        status = "🔴 Hết tuổi thọ đệm" if total_km >= max_km else ("🟠 Sắp thay (>80%)" if pct >= 80 else "🟢 Đệm tốt")
        out.append({
            "id": sid,
            "name": s.get("name", "Giày chạy"),
            "brand": s.get("brand", ""),
            "total_km": total_km,
            "max_km": max_km,
            "pct": pct,
            "runs": runs_by_shoe.get(sid, 0),
            "is_default": bool(s.get("is_default")),
            "status": status,
        })
    return out


# ==========================================
# PHÂN KỲ ĐỘNG, TẢI TẬP CHUẨN HÓA, VDOT & ACWR
# ==========================================
def days_to_race(profile, today=None):
    today = today or today_vn()
    rd = parse_iso_date(profile.get("race_date"))
    return None if rd is None else (rd - today).days


def project_total_prep_days(profile, plans=None, today=None):
    """Tính tổng số ngày chuẩn bị của dự án (từ tuần đầu tiên / hôm nay tới ngày giải)."""
    rd = parse_iso_date((profile or {}).get("race_date"))
    if rd is None:
        return None
    starts = []
    if plans:
        ws0 = parse_iso_date(plans[0].get("week_start"))
        if ws0:
            starts.append(ws0)
    if today:
        starts.append(today)
    start_ref = min(starts) if starts else today_vn()
    return max(1, (rd - start_ref).days)


def training_phase(days_left, goal=None, total_prep_days=None):
    """Phân chia giai đoạn thích ứng theo cả cự ly mục tiêu lẫn tổng thời gian chuẩn bị của từng dự án."""
    if days_left is None:
        return "Maintain"
    if days_left <= 0:
        return "Race"
    taper_d = taper_days_for_goal(goal)
    if days_left <= taper_d:
        return "Taper"

    rem_before_taper = days_left - taper_d
    prep_window = max(rem_before_taper, (total_prep_days or 0) - taper_d)

    if prep_window <= 14:
        return "Peak"
    if prep_window <= 35:
        peak_d = max(7, round(prep_window * 0.30))
        return "Peak" if rem_before_taper <= peak_d else "Build"

    peak_d = min(21, max(10, round(prep_window * 0.18)))
    build_d = min(49, max(14, round(prep_window * 0.32)))
    if rem_before_taper <= peak_d:
        return "Peak"
    if rem_before_taper <= peak_d + build_d:
        return "Build"
    return "Base"


def compute_ramp_multiplier(chronic_km, phase, boost=False, hold=False):
    """Công thức tốc độ tăng tiến tự điều chỉnh theo quy mô khối lượng nền (6% -> 15%/tuần)."""
    if hold:
        return 1.00
    base_inc = RAMP_MIN_RATE + (RAMP_MAX_RATE - RAMP_MIN_RATE) * math.exp(-max(0.0, chronic_km) / RAMP_SCALE_KM)
    phase_mult = {
        "Base": 1.05,
        "Build": 1.00,
        "Peak": 0.50,
        "Maintain": 0.40,
    }.get(phase, 1.00)
    ready_mult = 1.15 if boost else 1.00
    inc = min(RAMP_MAX_RATE, base_inc * phase_mult * ready_mult)
    return round(1.0 + max(0.0, inc), 4)


def compute_taper_multiplier(days_left, goal=None):
    """Đường cong giảm tải Taper liên tục (Mujika & Padilla): giảm mượt từ 88% xuống 50% sát ngày giải."""
    taper_d = taper_days_for_goal(goal)
    if days_left is None or days_left > taper_d or days_left <= 0:
        return 1.0
    ratio = days_left / float(taper_d)
    return round(0.50 + 0.38 * (ratio ** 0.85), 3)


def resolve_effective_vdot(profile, plans=None):
    """Tính VDOT hiện tại từ hồ sơ (current_pace ở cự ly mục tiêu).
    Chỉ nâng nhẹ VDOT khi có buổi chất lượng (Tempo/Threshold/Interval) thực tế tốt (RPE <= 8, không đau),
    TUYỆT ĐỐI không dùng avg_pace của Easy/Long Run làm tụt VDOT."""
    base_pace_sec = pace_to_sec(profile.get("current_pace"))
    if not base_pace_sec:
        return None
    ref_dist = goal_distance_km(profile.get("goal")) or 10.0
    base_vdot = compute_vdot(ref_dist, base_pace_sec * ref_dist)
    if base_vdot is None:
        return None

    if not plans:
        return round(base_vdot, 1)

    quality_vdots = []
    type_pct = {"Tempo": 0.83, "Threshold": 0.88, "Interval": 0.97}
    for p in plans[-3:]:
        for it in p.get("schedule", []):
            wt = it.get("workout_type")
            if wt not in type_pct or not it.get("completed"):
                continue
            ps = pace_to_sec(it.get("actual_pace"))
            km = km_done(it)
            rpe = to_float(it.get("rpe"))
            pain = to_float(it.get("pain"))
            if not ps or km < 3.0:
                continue
            if (rpe is not None and rpe > 8.5) or (pain is not None and pain >= 4):
                continue
            v_m_per_min = 60000.0 / float(ps)
            v_vo2max = v_m_per_min / type_pct[wt]
            est_vdot = _daniels_vo2(v_vo2max)
            if base_vdot * 0.88 <= est_vdot <= base_vdot * 1.12:
                quality_vdots.append(est_vdot)

    if not quality_vdots:
        return round(base_vdot, 1)

    avg_q = sum(quality_vdots) / len(quality_vdots)
    blended = base_vdot * 0.70 + avg_q * 0.30
    return round(max(20.0, min(85.0, blended)), 1)


def resolve_effective_pace(profile, plans=None):
    """Trả về pace race tương đương ở cự ly mục tiêu dựa trên VDOT hiện tại."""
    base_sec = pace_to_sec(profile.get("current_pace"))
    vdot = resolve_effective_vdot(profile, plans)
    if not vdot:
        return base_sec
    v_vo2max = vdot_to_vvo2max_m_per_min(vdot)
    if not v_vo2max:
        return base_sec
    ref_dist = goal_distance_km(profile.get("goal")) or 10.0
    lo_t, hi_t = ref_dist * 150.0, ref_dist * 900.0
    for _ in range(24):
        mid_t = (lo_t + hi_t) / 2.0
        est = compute_vdot(ref_dist, mid_t) or 0.0
        if est > vdot:
            lo_t = mid_t
        else:
            hi_t = mid_t
    return round(((lo_t + hi_t) / 2.0) / ref_dist)


def compute_zones(profile, phase=None, plans=None):
    """Tính vùng pace theo chuẩn Jack Daniels VDOT (% vVO2max từ thể lực HIỆN TẠI)."""
    vdot = resolve_effective_vdot(profile, plans)
    if not vdot:
        return {}
    v_vo2max = vdot_to_vvo2max_m_per_min(vdot)
    if not v_vo2max or v_vo2max <= 0:
        return {}
    zones = {}
    for wtype, (low_pct, high_pct) in VDOT_ZONE_PCT.items():
        fast_sec = 60000.0 / (v_vo2max * high_pct)
        slow_sec = 60000.0 / (v_vo2max * low_pct)
        zones[wtype] = (fast_sec, slow_sec)
    return zones


def resolve_effective_max_dist(profile, plans):
    """Trần km mỗi buổi theo tiến độ thực tế và giới hạn khoa học của từng cự ly mục tiêu."""
    base_max = float(profile.get("max_distance") or 8.0)
    goal = str(profile.get("goal") or "").strip()
    goal_cap = GOAL_MAX_LONG_RUN_KM.get(goal, 24.0)

    zones = compute_zones(profile, plans=plans)
    if "Long Run" in zones:
        easy_mid_sec = (zones["Long Run"][0] + zones["Long Run"][1]) / 2.0
        three_hour_km = round_half_km((3.0 * 3600.0) / easy_mid_sec) if easy_mid_sec > 0 else goal_cap
        goal_cap = min(goal_cap, max(8.0, three_hour_km))

    if not plans:
        return round(min(base_max, max(base_max, goal_cap)), 1)

    best_safe_km = 0.0
    for p in plans:
        for it in p.get("schedule", []):
            if is_run(it) and it.get("completed"):
                k = km_done(it)
                pain = to_float(it.get("pain"))
                rpe = to_float(it.get("rpe"))
                if (pain is None or pain < 4) and (rpe is None or rpe < 8.5):
                    best_safe_km = max(best_safe_km, k)

    if best_safe_km <= 0:
        return base_max

    progressed = max(base_max, round_half_km(best_safe_km * 1.15), round_half_km(best_safe_km + 1.5))
    return round(min(progressed, max(base_max, goal_cap)), 1)


def zones_text(zones):
    return "\n".join(f"  + {t}: {sec_to_pace(lo)} – {sec_to_pace(hi)} /km" for t, (lo, hi) in zones.items())


def is_run(item):
    return item.get("workout_type") != "Rest"


def km_planned(item):
    return to_float(item.get("distance_km"), 0.0) or 0.0


def km_done(item):
    if not item.get("completed"):
        return 0.0
    actual = to_float(item.get("actual_km"))
    return actual if (actual is not None and actual >= 0) else km_planned(item)


def mark_session_done(item, *, actual_km=None, actual_pace=None, default_shoe_id=None):
    """Đánh dấu hoàn thành buổi chạy và tự điền km thực, pace thực, giày mặc định nếu chưa có."""
    if not is_run(item):
        return
    item["completed"] = True
    if actual_km is not None and float(actual_km) >= 0:
        item["actual_km"] = round(float(actual_km), 1)
    elif to_float(item.get("actual_km")) is None and km_planned(item) > 0:
        item["actual_km"] = km_planned(item)

    if actual_pace:
        ps = pace_to_sec(actual_pace)
        item["actual_pace"] = sec_to_pace(ps) if ps else to_text(actual_pace)
    elif not to_text(item.get("actual_pace")) and to_text(item.get("pace_target")):
        item["actual_pace"] = item["pace_target"]

    if not item.get("shoe_id") and default_shoe_id:
        item["shoe_id"] = default_shoe_id


def plan_stats(plan):
    runs = [it for it in plan.get("schedule", []) if is_run(it)]
    done_items = [it for it in runs if it.get("completed")]
    weighted, weights = 0.0, 0.0
    for it in done_items:
        ps, k = pace_to_sec(it.get("actual_pace")), km_done(it)
        if ps and k > 0:
            weighted += ps * k
            weights += k
    rpes = [v for v in (to_float(it.get("rpe")) for it in runs) if v is not None]
    hard_rpes = [
        v for it in runs if it.get("workout_type") in HARD_TYPES
        and (v := to_float(it.get("rpe"))) is not None
    ]
    pains = [v for v in (to_float(it.get("pain")) for it in runs) if v is not None]
    return {
        "total": len(runs),
        "done": len(done_items),
        "planned_km": sum(km_planned(it) for it in runs),
        "done_km": sum(km_done(it) for it in runs),
        "rate": int(len(done_items) / len(runs) * 100) if runs else 100,
        "avg_pace": (weighted / weights) if weights else None,
        "rpe_avg": (sum(rpes) / len(rpes)) if rpes else None,
        "hard_rpe_avg": (sum(hard_rpes) / len(hard_rpes)) if hard_rpes else None,
        "max_pain": max(pains) if pains else None,
    }


# ==========================================
# PHÂN TÍCH SINH LÝ (Cardiac Drift / Efficiency Factor)
# ==========================================
def _mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else 0.0


def _usable_km_splits(splits):
    return [
        sp for sp in (splits or [])
        if (to_float(sp.get("distance_km"), 0.0) or 0.0) >= 0.999
        and (to_float(sp.get("pace_sec")) or 0) > 0
        and to_float(sp.get("avg_hr"))
    ]


def _km_hr_bad_flags(kms):
    flags = []
    for sp in kms:
        hr = float(sp["avg_hr"])
        cad = to_float(sp.get("avg_cadence"))
        bad = (to_float(sp.get("hr_bad_ratio"), 0.0) or 0.0) > HR_BAD_KM_RATIO
        bad = bad or bool(cad and hr >= CADENCE_LOCK_MIN_HR and abs(hr - cad) <= CADENCE_LOCK_TOL)
        flags.append(bad)
    for i in range(1, len(kms)):
        if abs(float(kms[i]["avg_hr"]) - float(kms[i - 1]["avg_hr"])) > HR_KM_JUMP_BPM:
            flags[i] = flags[i - 1] = True
    return flags


def analyze_session_physio(item, *, watch_pct=DRIFT_WATCH_PCT, limit_pct=DRIFT_LIMIT_PCT, min_km=DRIFT_MIN_KM, min_valid_share=DRIFT_MIN_VALID_SHARE):
    wtype = item.get("workout_type")
    res = {"status": "skip", "reason": "", "type": wtype, "ef": None, "drift_pct": None, "level": None, "confirmed": None}
    tele = item.get("telemetry") or {}
    if wtype not in ("Long Run", "Easy Run"):
        res["reason"] = "không phải bài đều (Easy/Long)"
        return res
    dist = to_float(tele.get("distance_km"), 0.0) or 0.0
    if dist > 0 and (to_float(tele.get("total_ele_gain"), 0.0) or 0.0) / dist > DRIFT_MAX_ELE_PER_KM:
        res["reason"] = "địa hình dốc, drift không còn phản ánh thể lực"
        return res
    kms = _usable_km_splits(tele.get("splits"))[1:]
    if len(kms) < min_km:
        res["reason"] = f"quá ngắn (<{min_km} km sau khởi động)"
        return res

    flags = _km_hr_bad_flags(kms)
    valid = [i for i, bad in enumerate(flags) if not bad]
    mid = len(kms) // 2
    h1, h2 = [i for i in valid if i < mid], [i for i in valid if i >= mid]
    if len(valid) / len(kms) < min_valid_share or len(h1) < 2 or len(h2) < 2:
        res.update(status="invalid", reason="HR không đủ tin cậy (nghi nhiễu cổ tay / cadence lock)")
        return res
    paces = [float(kms[i]["pace_sec"]) for i in valid]
    if max(paces) / min(paces) > DRIFT_MAX_PACE_SPREAD:
        res["reason"] = "pace dao động lớn, không phải bài đều"
        return res

    def ef(i):
        return (60000.0 / float(kms[i]["pace_sec"])) / float(kms[i]["avg_hr"])

    ef1, ef2 = _mean(ef(i) for i in h1), _mean(ef(i) for i in h2)
    drift = (ef1 - ef2) / ef1 * 100.0
    level = "high" if drift > limit_pct else ("watch" if drift > watch_pct else "good")
    res.update(status="ok", ef=round(_mean(ef(i) for i in valid), 3), drift_pct=round(drift, 1), level=level)
    if level == "high":
        rpe, pain = to_float(item.get("rpe")), to_float(item.get("pain"))
        if rpe is not None or pain is not None:
            res["confirmed"] = bool((rpe is not None and rpe >= CONFIRM_RPE) or (pain is not None and pain >= CONFIRM_PAIN))
    return res


def physio_signals(plans):
    out = {"reduce_reasons": [], "hold": False, "bullets": []}
    if not plans:
        return out
    prev_ef = {}
    for plan in plans[:-1]:
        for it in plan.get("schedule", []):
            if it.get("telemetry"):
                a = analyze_session_physio(it)
                if a["status"] == "ok":
                    prev_ef[a["type"]] = a["ef"]
    for it in plans[-1].get("schedule", []):
        if not it.get("telemetry"):
            continue
        a = analyze_session_physio(it)
        where = f"{it.get('day')} ({a['type']})"
        if a["status"] == "invalid":
            out["bullets"].append(f"HR buổi {where} nghi nhiễu cảm biến cổ tay: bỏ qua, KHÔNG dùng HR để chỉnh lịch.")
            continue
        if a["status"] != "ok":
            continue
        d = a["drift_pct"]
        trend = ""
        if prev_ef.get(a["type"]):
            trend = f", EF {a['ef']:.2f} ({(a['ef'] - prev_ef[a['type']]) / prev_ef[a['type']] * 100:+.1f}% so với lần trước cùng loại)"
        if a["level"] == "good":
            out["bullets"].append(f"Cardiac Drift {where} = {d:.1f}% (<{DRIFT_WATCH_PCT:g}%): nền hiếu khí ổn{trend}.")
        elif a["level"] == "watch":
            out["hold"] = True
            out["bullets"].append(f"Cardiac Drift {where} = {d:.1f}% (vùng theo dõi {DRIFT_WATCH_PCT:g}-{DRIFT_LIMIT_PCT:g}%): không tăng Long Run/cường độ tuần này{trend}.")
        elif a["confirmed"]:
            out["hold"] = True
            rpe, pain = it.get("rpe"), it.get("pain")
            out["reduce_reasons"].append(
                f"nền hiếu khí chưa đủ: Cardiac Drift {d:.1f}% (>{DRIFT_LIMIT_PCT:g}%) ở {where}, HR hợp lệ, "
                f"runner chấm RPE {rpe if rpe is not None else '-'}/10, đau {pain if pain is not None else '-'}/10 xác nhận"
            )
        elif a["confirmed"] is None:
            out["hold"] = True
            out["bullets"].append(f"Cardiac Drift {where} = {d:.1f}% (>{DRIFT_LIMIT_PCT:g}%) nhưng runner chưa chấm RPE/đau: chưa hạ tải, giữ nguyên khối lượng.")
        else:
            out["hold"] = True
            out["bullets"].append(f"Cardiac Drift {where} = {d:.1f}% (>{DRIFT_LIMIT_PCT:g}%) nhưng RPE/đau thấp (mâu thuẫn, có thể do nóng/thiếu nước): không hạ tải, giữ nguyên.")
    if out["reduce_reasons"]:
        out["bullets"] = [f"Hạ tải tuần này: {out['reduce_reasons'][0]}."] + out["bullets"]
    return out


# ==========================================
# HỌC THÓI QUEN CHỈNH LỊCH
# ==========================================
def default_memory():
    return {"edit_log": [], "rules": []}


def _day_map(schedule):
    out = {}
    for it in schedule or []:
        day, wtype = normalize_day(it.get("day")), normalize_type(it.get("workout_type"))
        if day in ALL_DAYS and wtype and wtype != "Rest":
            out[day] = (wtype, km_planned(it))
    return out


def diff_plan_edits(ai_schedule, final_schedule):
    ai, fin = _day_map(ai_schedule), _day_map(final_schedule)
    kinds, removed, added = [], {}, {}
    for day in ALL_DAYS:
        a, f = ai.get(day), fin.get(day)
        if a and f:
            if a[0] != f[0]:
                kinds.append(f"swap|{a[0]}|{f[0]}")
            elif abs(f[1] - a[1]) >= HABIT_KM_DELTA:
                kinds.append(f"km_{'up' if f[1] > a[1] else 'down'}|{day}")
        elif a:
            removed.setdefault(a[0], []).append(day)
        elif f:
            added.setdefault(f[0], []).append(day)
    for wtype, days in removed.items():
        for src in days:
            if added.get(wtype):
                kinds.append(f"move|{wtype}|{src}|{added[wtype].pop(0)}")
            else:
                kinds.append(f"drop|{wtype}|{src}")
    for wtype, days in added.items():
        for dst in days:
            kinds.append(f"add|{wtype}|{dst}")
    return sorted(set(kinds))


def _opposite_habit_key(key):
    p = key.split("|")
    if p[0] == "swap":
        return f"swap|{p[2]}|{p[1]}"
    if p[0] == "km_up":
        return f"km_down|{p[1]}"
    if p[0] == "km_down":
        return f"km_up|{p[1]}"
    if p[0] == "move":
        return f"move|{p[1]}|{p[3]}|{p[2]}"
    if p[0] == "drop":
        return f"add|{p[1]}|{p[2]}"
    if p[0] == "add":
        return f"drop|{p[1]}|{p[2]}"
    return ""


def habit_text(rule):
    p = rule["key"].split("|")
    n = rule.get("weeks", HABIT_MIN_WEEKS)
    k = p[0]
    if k == "swap":
        body = f"hay đổi {p[1]} thành {p[2]}: hạn chế xếp {p[1]}, ưu tiên {p[2]}"
    elif k == "km_down":
        body = f"hay giảm km ngày {p[1]}: xếp ngày {p[1]} ngắn/nhẹ hơn"
    elif k == "km_up":
        body = f"hay tăng km ngày {p[1]}: có thể xếp ngày {p[1]} dài hơn (trong trần km)"
    elif k == "move":
        body = f"hay dời {p[1]} từ {p[2]} sang {p[3]}: xếp {p[1]} vào {p[3]}"
    elif k == "drop":
        body = f"hay bỏ buổi {p[1]} ngày {p[2]}: không xếp {p[1]} vào {p[2]}"
    else:
        body = f"hay tự thêm buổi {p[1]} vào {p[2]}: cân nhắc xếp {p[1]} ngày {p[2]}"
    return f"Thói quen runner (lặp {n} tuần): {body}."


def learn_from_edits(memory, week_index, ai_schedule, final_schedule):
    mem = memory or {}
    log = [dict(e) for e in (mem.get("edit_log") or [])]
    rules = [dict(r) for r in (mem.get("rules") or [])]
    if not ai_schedule:
        return {"edit_log": log, "rules": rules}
    kinds = diff_plan_edits(ai_schedule, final_schedule)
    log = [e for e in log if e.get("week") != week_index]
    log.append({"week": week_index, "kinds": kinds})
    log = log[-HABIT_LOG_WEEKS:]
    for key in kinds:
        weeks = sum(1 for e in log if key in e.get("kinds", []))
        if weeks < HABIT_MIN_WEEKS:
            continue
        rules = [r for r in rules if r["key"] != _opposite_habit_key(key)]
        for r in rules:
            if r["key"] == key:
                r.update(weeks=weeks, last_week=week_index)
                break
        else:
            rules.append({"key": key, "weeks": weeks, "last_week": week_index})
    rules.sort(key=lambda r: (r.get("last_week", 0), r.get("weeks", 0)), reverse=True)
    return {"edit_log": log, "rules": rules[:HABIT_MAX_RULES]}


def build_insight_block(plans, memory=None, max_bullets=5):
    bullets = physio_signals(plans)["bullets"][:2]
    for r in (memory or {}).get("rules", []):
        if len(bullets) >= max_bullets:
            break
        bullets.append(habit_text(r))
    return bullets


def load_signals(plans):
    """Đánh giá tín hiệu hạ tải sinh lý (đau/mệt), hụt buổi do bận (missed), giữ tải (hold), và tăng thử thách (boost)."""
    out = {
        "reduce": False,          # Hạ tải bắt buộc (sinh lý hoặc hụt nặng)
        "physio_fatigue": False,  # Quá tải sinh lý thực sự (đau / RPE >= 8.5 / Cardiac Drift xác nhận)
        "missed_week": False,     # Tuần trước chỉ hoàn thành <50% nhưng không đau/không quá sức
        "hold": False,            # Giữ nguyên khối lượng (Cardiac Drift vùng theo dõi)
        "boost": False,           # Thể trạng sung mãn, có thể tăng nhẹ biên độ
        "reasons": [],
        "last_feedback": "",
    }
    if not plans:
        return out
    phys = physio_signals(plans)
    s = plan_stats(plans[-1])
    if s["max_pain"] is not None and s["max_pain"] >= 4:
        out["reasons"].append(f"đau {s['max_pain']:.0f}/10 trong tuần trước")
        out["physio_fatigue"] = True
    if s["rpe_avg"] is not None and s["rpe_avg"] >= 8.5:
        out["reasons"].append(f"RPE trung bình {s['rpe_avg']:.1f}/10 (quá nặng)")
        out["physio_fatigue"] = True
    if phys["reduce_reasons"]:
        out["reasons"].extend(phys["reduce_reasons"])
        out["physio_fatigue"] = True
    if s["total"] and s["rate"] < 50:
        out["reasons"].append(f"chỉ hoàn thành {s['rate']}% buổi tuần trước")
        if not out["physio_fatigue"]:
            out["missed_week"] = True

    out["reduce"] = bool(out["reasons"])
    out["hold"] = bool(phys["hold"]) and not out["reduce"]

    if not out["reduce"] and not out["hold"] and s["rate"] >= 90:
        if s["hard_rpe_avg"] is not None:
            if s["hard_rpe_avg"] <= 6.5:
                out["boost"] = True
        elif s["rpe_avg"] is not None and s["rpe_avg"] <= 4.0 and s["planned_km"] > 0 and (s["done_km"] / s["planned_km"]) >= 0.95:
            out["boost"] = True

    out["last_feedback"] = to_text(plans[-1].get("user_feedback"))
    return out


def next_week_index(plans):
    return max([int(p.get("week_index") or 0) for p in plans] + [0]) + 1


def _prev_week_had_sunday_hard(plans):
    """Kiểm tra tuần gần nhất có buổi Hard vào Chủ Nhật không để tránh xếp Hard vào Thứ 2 tuần mới."""
    if not plans:
        return False
    for it in plans[-1].get("schedule", []):
        if normalize_day(it.get("day")) == "Chủ Nhật" and it.get("workout_type") in HARD_TYPES:
            return True
    return False


def compute_weekly_cap(plans, week_index, days_left, goal=None, phase=None, has_injury=False):
    """Tính trần km tuần chuẩn hóa cho mọi độ dài dự án:
    - Tăng tiến tự động giảm dần theo quy mô nền (6% - 15%/tuần) và giới hạn ACWR <= 1.30.
    - Xả tải định kỳ theo chuỗi tuần tải thực tế (3:1 hoặc 2:1 khi nền >55km / có chấn thương),
      tự động bỏ qua nếu sát Taper (<= taper_d + 10 ngày) hoặc tuần trước đã tự giảm tải.
    - Đường cong Taper liên tục theo cự ly mục tiêu.
    - Phân biệt quá tải sinh lý (cắt tải thực sự) với tuần bận hụt buổi (khôi phục êm về nền mãn tính).
    Trả về: (cap_km, reason, chronic_km, is_deload).
    """
    if not plans:
        return None, "", 0.0, False

    recent_entries = []
    for p in plans[-6:]:
        s = plan_stats(p)
        k = s["done_km"] if s["done_km"] > 0 else s["planned_km"] * 0.5
        if k > 0:
            recent_entries.append({
                "km": k,
                "is_deload": bool(p.get("is_deload")),
                "week_index": int(p.get("week_index") or 0),
            })
    if not recent_entries:
        return None, "", 0.0, False

    window_4 = recent_entries[-4:]
    recent_kms = [e["km"] for e in window_4]
    last_km = recent_kms[-1]
    chronic_km = sum(recent_kms) / len(recent_kms)
    sig = load_signals(plans)

    # Đếm chuỗi tuần tải liên tiếp (tự reset nếu gặp tuần deload hoặc tuần tự hụt tải >15%)
    load_streak = 0
    for i in range(len(recent_entries) - 1, -1, -1):
        cur_e = recent_entries[i]
        prev_e = recent_entries[i - 1] if i > 0 else None
        dropped_unplanned = bool(prev_e and cur_e["km"] < prev_e["km"] * 0.85)
        if cur_e["is_deload"] or dropped_unplanned:
            break
        load_streak += 1

    prev_was_deload = bool(recent_entries[-1]["is_deload"])
    taper_d = taper_days_for_goal(goal)
    near_taper = (days_left is not None and days_left <= taper_d + 10)

    # Chu kỳ xả tải: 2:1 nếu khối lượng nền > 55 km hoặc đang có chấn thương; mặc định 3:1
    cycle_len = 2 if (chronic_km > 55.0 or has_injury) else 3
    prog_mult = compute_ramp_multiplier(chronic_km, phase, boost=sig.get("boost"), hold=sig.get("hold"))

    # 1. Nhánh tăng tiến / hồi tải / giữ tải thông thường
    if prev_was_deload and len(recent_kms) >= 2:
        peak_before_deload = max(recent_kms[:-1])
        rebound_mult = 1.00 if sig.get("hold") else min(prog_mult, 1.08)
        target_normal = peak_before_deload * rebound_mult
        acwr_limit = chronic_km * ACWR_REBOUND_RATIO
        normal_cap = min(target_normal, acwr_limit)
        normal_reason = f"hồi tải sau deload (từ đỉnh {peak_before_deload:.1f} km)"
    elif sig.get("missed_week") and not sig.get("physio_fatigue"):
        # Tuần trước bận nên hụt buổi (không đau/không mệt): khôi phục êm về ~85-90% nền 4 tuần thay vì cắt sâu thêm
        normal_cap = min(chronic_km * 0.90, max(last_km * 1.20, chronic_km * 0.75))
        normal_reason = f"khôi phục êm sau tuần hụt buổi (nền 4 tuần {chronic_km:.1f} km)"
    else:
        target_normal = last_km * prog_mult
        acwr_limit = chronic_km * ACWR_MAX_RATIO
        if len(recent_kms) >= 2 and acwr_limit < target_normal:
            normal_cap = acwr_limit
            normal_reason = f"ACWR ≤ {ACWR_MAX_RATIO:.2f} (nền 4 tuần {chronic_km:.1f} km)"
        elif prog_mult == 1.00:
            normal_cap = last_km
            normal_reason = "giữ nguyên khối lượng theo tín hiệu sinh lý"
        else:
            normal_cap = target_normal
            pct_inc = int(round((prog_mult - 1.0) * 100))
            normal_reason = f"tăng tiến +{pct_inc}% theo quy mô nền"

    # Mỗi candidate: (cap_value, reason_text, is_deload_flag)
    candidates = [(normal_cap, normal_reason, False)]

    # 2. Tuần xả tải định kỳ theo chuỗi tải thực tế (tránh xả tải ngay sát Taper)
    if load_streak >= cycle_len and not near_taper:
        if sig.get("physio_fatigue"):
            candidates.append((last_km * DELOAD_KEEP_FATIGUE, f"xả tải sâu {cycle_len}:1 (-25% do mệt/đau)", True))
        else:
            keep_pct = int(round(DELOAD_KEEP_NORMAL * 100))
            candidates.append((last_km * DELOAD_KEEP_NORMAL, f"xả tải định kỳ {cycle_len}:1 (-{100 - keep_pct}%, giữ {keep_pct}%)", True))

    # 3. Đường cong Taper liên tục theo cự ly mục tiêu
    if days_left is not None and 0 < days_left <= taper_d:
        ref_taper = max(chronic_km, last_km)
        t_mult = compute_taper_multiplier(days_left, goal)
        drop_pct = int(round((1.0 - t_mult) * 100))
        candidates.append((ref_taper * t_mult, f"taper {goal or ''} (còn {days_left} ngày, giảm ~{drop_pct}%)", False))

    # 4. Giảm tải phục hồi khẩn cấp nếu có quá tải sinh lý thực sự (đau / RPE >= 8.5 / Cardiac Drift xác nhận)
    if sig.get("physio_fatigue"):
        fatigue_base = min(last_km, chronic_km) if chronic_km > 0 else last_km
        candidates.append((fatigue_base * DELOAD_KEEP_NORMAL, "giảm tải phục hồi vì " + "; ".join(sig["reasons"]), False))

    cap_val, reason, is_deload = min(candidates, key=lambda c: c[0])
    return max(3.0, round_half_km(cap_val)), reason, round(chronic_km, 1), is_deload


# ==========================================
# KIỂM TRA & SỬA KẾ HOẠCH DO AI TẠO (80/20, HARD/EASY VẮT TUẦN, LONG RUN <= 35%)
# ==========================================
def validate_plan(schedule, profile, *, week_start=None, zones=None, cap_km=None, lenient=False, prev_sunday_hard=False):
    warnings, cleaned, seen = [], [], set()
    allowed_days = set(profile.get("days") or [])
    max_dist = to_float(profile.get("max_distance"))
    zones = zones or {}
    has_injury = to_text(profile.get("injuries")) not in ("", "Không có")

    for raw in schedule or []:
        if not isinstance(raw, dict):
            continue
        day = normalize_day(raw.get("day"))
        if day not in ALL_DAYS:
            warnings.append(f"Bỏ buổi có ngày không hợp lệ: {to_text(raw.get('day'))!r}.")
            continue
        if not lenient:
            if allowed_days and day not in allowed_days:
                warnings.append(f"Bỏ buổi {day}: ngoài lịch rảnh của bạn.")
                continue
            if day in seen:
                warnings.append(f"Bỏ buổi thứ 2 trong cùng {day} (mỗi ngày tối đa 1 buổi).")
                continue
        seen.add(day)

        wtype = normalize_type(raw.get("workout_type"))
        if wtype is None:
            warnings.append(f"{day}: loại buổi '{to_text(raw.get('workout_type'))}' không hợp lệ, đổi thành Easy Run.")
            wtype = "Easy Run"

        if not lenient and has_injury and wtype == "Interval":
            warnings.append(f"{day}: đổi Interval thành Easy Run để bảo vệ chấn thương.")
            wtype = "Easy Run"

        notes = to_text(raw.get("notes"))
        dist = round_half_km(max(to_float(raw.get("distance_km"), 0.0) or 0.0, 0.0))
        if wtype == "Rest":
            dist = 0.0
        elif not lenient and max_dist and dist > max_dist:
            dist = max_dist
            notes = (notes + " (đã giới hạn theo Max KM)").strip()
            warnings.append(f"{day}: km vượt Max KM/buổi, đã giảm còn {max_dist:g} km.")

        pace = to_text(raw.get("pace_target"))
        p = pace_to_sec(pace)
        zone = zones.get(wtype)
        if wtype == "Rest":
            pace = ""
        elif p is None:
            pace = sec_to_pace((zone[0] + zone[1]) / 2) if (zone and not lenient) else ""
            if pace:
                warnings.append(f"{day}: thiếu pace hợp lệ, dùng giữa vùng {wtype} ({pace}).")
        elif zone and not lenient and not (zone[0] - 15 <= p <= zone[1] + 15):
            fixed = min(max(p, zone[0]), zone[1])
            warnings.append(f"{day}: pace {sec_to_pace(p)} lệch vùng VDOT {wtype}, chỉnh thành {sec_to_pace(fixed)}.")
            pace = sec_to_pace(fixed)
            notes = (notes + " (pace đã chỉnh theo VDOT)").strip()
        else:
            pace = sec_to_pace(p)

        d = session_date(week_start, day)
        cleaned.append({
            "day": day, "workout_type": wtype, "distance_km": round(dist, 1),
            "pace_target": pace, "notes": notes, "completed": False,
            "actual_km": None, "actual_pace": "", "rpe": None, "pain": None,
            "date": d.isoformat() if d else "",
            "shoe_id": None, "telemetry": None,
        })

    cleaned.sort(key=lambda it: ALL_DAYS.index(it["day"]))

    if not lenient:
        easy_zone = zones.get("Easy Run")
        easy_mid = sec_to_pace((easy_zone[0] + easy_zone[1]) / 2) if easy_zone else ""

        # 1. Hard/Easy trong tuần & vắt qua 2 tuần
        hard_count, prev_hard_idx = 0, (-1 if prev_sunday_hard else None)
        for it in cleaned:
            if it["workout_type"] in HARD_TYPES:
                day_idx = ALL_DAYS.index(it["day"])
                is_consecutive = prev_hard_idx is not None and (day_idx - prev_hard_idx == 1)
                if hard_count >= 2 or is_consecutive:
                    reason = (
                        "sát ngày buổi nặng Chủ Nhật tuần trước"
                        if (is_consecutive and prev_hard_idx == -1)
                        else ("sát ngày buổi nặng trước" if is_consecutive else "vượt quá 2 buổi tốc độ/tuần")
                    )
                    warnings.append(f"{it['day']}: hạ {it['workout_type']} xuống Easy Run ({reason}).")
                    it["workout_type"] = "Easy Run"
                    if easy_mid:
                        it["pace_target"] = easy_mid
                    it["notes"] = (it["notes"] + " (tự điều chỉnh về Easy để phục hồi)").strip()
                else:
                    hard_count += 1
                    prev_hard_idx = day_idx

        # 2. Hậu kiểm trần tổng km tuần (ACWR / Taper / Deload)
        if cap_km:
            total = sum(it["distance_km"] for it in cleaned if is_run(it))
            if total > cap_km > 0:
                factor = cap_km / total
                for it in cleaned:
                    if is_run(it) and it["distance_km"] > 0:
                        it["distance_km"] = max(0.5, round_half_km(it["distance_km"] * factor))
                        it["notes"] = (it["notes"] + " (giảm theo trần tải tuần)").strip()
                warnings.append(f"Tổng km AI đề xuất {total:.1f} vượt trần {cap_km:.1f} km, đã giảm đều các buổi.")

        # 3. Hậu kiểm chuẩn 80/20: km buổi Hard không vượt quá 28% tổng km tuần (khi tổng >= 15 km)
        run_items = [it for it in cleaned if is_run(it)]
        total_km = sum(it["distance_km"] for it in run_items)
        hard_items = [it for it in run_items if it["workout_type"] in HARD_TYPES]
        hard_km = sum(it["distance_km"] for it in hard_items)
        if total_km >= 15.0 and hard_items and (hard_km / total_km) > MAX_HARD_KM_SHARE:
            if len(hard_items) >= 2:
                demote = hard_items[-1]
                warnings.append(
                    f"{demote['day']}: tỷ lệ km nặng {int(hard_km / total_km * 100)}% vượt chuẩn 80/20, "
                    f"đổi {demote['workout_type']} thành Easy Run."
                )
                demote["workout_type"] = "Easy Run"
                if easy_mid:
                    demote["pace_target"] = easy_mid
                demote["notes"] = (demote["notes"] + " (giữ chuẩn 80/20)").strip()
            else:
                target_h = max(3.0, round_half_km(total_km * MAX_HARD_KM_SHARE))
                if target_h < hard_items[0]["distance_km"]:
                    warnings.append(
                        f"{hard_items[0]['day']}: giảm {hard_items[0]['workout_type']} từ {hard_items[0]['distance_km']:.1f} "
                        f"xuống {target_h:.1f} km để giữ chuẩn 80/20."
                    )
                    hard_items[0]["distance_km"] = target_h

        # 4. Hậu kiểm tỷ lệ Long Run <= 35% tổng km (khi chạy >= 3 buổi và tổng >= 15 km)
        total_km = sum(it["distance_km"] for it in run_items)
        if len(run_items) >= 3 and total_km >= 15.0:
            max_lr = max(5.0, round_half_km(total_km * MAX_LONG_RUN_SHARE))
            for it in run_items:
                if it["workout_type"] == "Long Run" and it["distance_km"] > max_lr:
                    warnings.append(
                        f"{it['day']}: Long Run {it['distance_km']:.1f} km vượt 35% tổng tuần, "
                        f"điều chỉnh còn {max_lr:.1f} km để tránh quá tải cục bộ."
                    )
                    it["distance_km"] = max_lr
                    it["notes"] = (it["notes"] + " (cân bằng tỷ lệ Long Run ≤35%)").strip()

    validated = []
    for it in cleaned:
        try:
            model = SessionModel(
                day=it["day"], workout_type=it["workout_type"],
                distance_km=it["distance_km"], pace_target=it["pace_target"], notes=it["notes"],
            )
            it.update({
                "day": model.day, "workout_type": model.workout_type,
                "distance_km": round(float(model.distance_km), 1),
                "pace_target": model.pace_target, "notes": model.notes,
            })
            validated.append(it)
        except ValidationError as exc:
            warnings.append(f"{it.get('day', '?')}: dữ liệu buổi tập không đạt chuẩn schema ({exc.errors()[0]['msg']}).")
    return validated, warnings


def apply_log_edits(plan, edited_rows, shoe_name_to_id=None, default_shoe_id=None):
    schedule = plan.get("schedule", [])
    shoe_name_to_id = shoe_name_to_id or {}
    for k, changes in (edited_rows or {}).items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < len(schedule)) or not isinstance(changes, dict):
            continue
        item = schedule[idx]
        if "shoe_name" in changes:
            item["shoe_id"] = shoe_name_to_id.get(to_text(changes["shoe_name"]))
        if "actual_km" in changes:
            v = to_float(changes["actual_km"])
            item["actual_km"] = round(v, 1) if (v is not None and v >= 0) else None
            if v and v > 0 and "completed" not in changes:
                mark_session_done(item, actual_km=v, default_shoe_id=default_shoe_id)
        if "actual_pace" in changes:
            ps = pace_to_sec(changes["actual_pace"])
            item["actual_pace"] = sec_to_pace(ps) if ps else ""
        if "rpe" in changes:
            v = to_float(changes["rpe"])
            item["rpe"] = int(min(max(v, 1), 10)) if v is not None else None
        if "pain" in changes:
            v = to_float(changes["pain"])
            item["pain"] = int(min(max(v, 0), 10)) if v is not None else None
        if "completed" in changes:
            if bool(changes["completed"]):
                mark_session_done(item, default_shoe_id=default_shoe_id)
            else:
                item["completed"] = False


# ==========================================
# THỐNG KÊ CHO DASHBOARD
# ==========================================
def week_label(plan, i):
    idx = int(plan.get("week_index") or (i + 1))
    ws = parse_iso_date(plan.get("week_start"))
    return f"W{idx:02d}" + (f" {ws:%d/%m}" if ws else "")


def weekly_table(plans):
    rows = []
    for i, p in enumerate(plans):
        s = plan_stats(p)
        rows.append({
            "label": week_label(p, i),
            "planned_km": round(s["planned_km"], 1),
            "done_km": round(s["done_km"], 1),
            "remaining_km": round(max(s["planned_km"] - s["done_km"], 0.0), 1),
            "rate": s["rate"],
            "avg_pace_min": round(s["avg_pace"] / 60, 2) if s["avg_pace"] else None,
        })
    return rows


def type_distribution(plans):
    dist = {}
    for p in plans:
        for it in p.get("schedule", []):
            if is_run(it) and it.get("completed"):
                k = km_done(it)
                if k > 0:
                    wtype = it.get("workout_type")
                    dist[wtype] = round(dist.get(wtype, 0.0) + k, 1)
    return dist


def low_intensity_share(dist):
    total = sum(dist.values())
    return int(sum(v for t, v in dist.items() if t in LOW_INTENSITY_TYPES) / total * 100) if total > 0 else None


def completion_streak(plans, threshold=80):
    n = 0
    for p in reversed(plans):
        if plan_stats(p)["rate"] >= threshold:
            n += 1
        else:
            break
    return n


def build_history_text(plans, n=3):
    if not plans:
        return "Chưa có dữ liệu lịch sử. Đây là tuần đầu tiên của dự án."
    lines = ["LỊCH SỬ CÁC TUẦN GẦN NHẤT (số liệu thực tế runner đã ghi):"]
    for p in plans[-n:]:
        s = plan_stats(p)
        line = f"- {p.get('title', '')}: hoàn thành {s['done']}/{s['total']} buổi, {s['done_km']:.1f}/{s['planned_km']:.1f} km"
        if s["avg_pace"]:
            line += f", pace thực TB {sec_to_pace(s['avg_pace'])}"
        if s["rpe_avg"] is not None:
            line += f", RPE TB {s['rpe_avg']:.1f}/10"
        if s["hard_rpe_avg"] is not None:
            line += f" (buổi nặng {s['hard_rpe_avg']:.1f}/10)"
        if s["max_pain"] is not None:
            line += f", đau tối đa {s['max_pain']:.0f}/10"
        fb = to_text(p.get("user_feedback"))
        if fb:
            line += f" | Phản hồi của runner: {fb[:300]}"
        lines.append(line)
    return "\n".join(lines)


# ==========================================
# LƯU TRỮ (SQLite WAL + Supabase) & MIGRATE
# ==========================================
def make_default_projects():
    return {
        new_id(): {
            "name": "Dự án Half Marathon 21K",
            "profile": {
                "goal": "Half-Marathon (21K)", "current_pace": "07:30", "target_pace": "06:30", "target_time": "",
                "max_distance": 12.0, "injuries": "Không có",
                "notes": "Phân bổ 80% Easy/Long Run và 20% tốc độ.",
                "days": ["Thứ 2", "Thứ 3", "Thứ 5", "Thứ 7"], "race_date": "",
            },
            "shoes": [
                {
                    "id": new_id(), "name": "Giày Chạy Chính (Daily Trainer)",
                    "brand": "Stability / Cushion", "initial_km": 0.0, "max_km": 750.0, "is_default": True,
                }
            ],
            "plans": [], "draft": None, "memory": default_memory(),
        }
    }


def _parse_created(s):
    try:
        return datetime.strptime(str(s), "%d/%m/%Y %H:%M").date()
    except (TypeError, ValueError):
        return None


def migrate_projects(projects):
    for pdata in projects.values():
        pdata.setdefault("name", "Dự án")
        pdata.setdefault("profile", {}).setdefault("target_time", "")
        pdata.setdefault("shoes", [])
        pdata.setdefault("plans", [])
        pdata.setdefault("draft", None)
        pdata.setdefault("memory", default_memory())
        for i, plan in enumerate(pdata["plans"]):
            plan.setdefault("id", new_id())
            plan.setdefault("title", f"Tuần {i + 1}")
            plan.setdefault("created_at", "")
            plan.setdefault("week_summary", "")
            plan.setdefault("user_feedback", "")
            plan.setdefault("schedule", [])
            plan.setdefault("week_index", i + 1)
            if not plan.get("week_start"):
                created = _parse_created(plan.get("created_at"))
                plan["week_start"] = monday_of(created).isoformat() if created else ""
            ws = parse_iso_date(plan["week_start"])
            for item in plan["schedule"]:
                item.setdefault("completed", False)
                item.setdefault("actual_km", None)
                item.setdefault("actual_pace", "")
                item.setdefault("rpe", None)
                item.setdefault("pain", None)
                item.setdefault("shoe_id", None)
                item.setdefault("telemetry", None)
                if not item.get("date"):
                    d = session_date(ws, normalize_day(item.get("day")))
                    item["date"] = d.isoformat() if d else ""
    return projects


def import_projects(existing, data):
    if not isinstance(data, dict):
        raise ValueError("File không đúng định dạng sao lưu.")
    added = {}
    for pid, pdata in data.items():
        if not isinstance(pdata, dict) or ("plans" not in pdata and "profile" not in pdata):
            continue
        new_pid = pid if (pid not in existing and pid not in added) else new_id()
        added[new_pid] = pdata
    if not added:
        raise ValueError("Không tìm thấy dự án nào trong file.")
    return migrate_projects(added)


class Storage:
    def __init__(self, data_dir="data"):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.db_path = os.path.join(data_dir, "running.db")
        self.legacy_path = os.path.join(data_dir, "running_data.json")
        self.recovery_warning = None
        self.sb = self._init_supabase()

        try:
            self._init_db()
            self._read_rows()
        except sqlite3.DatabaseError:
            self._quarantine_db()

    def _init_supabase(self):
        if create_client is None:
            return None
        url, key = None, None
        try:
            if st is not None and "SUPABASE_URL" in st.secrets and "SUPABASE_KEY" in st.secrets:
                url = st.secrets["SUPABASE_URL"]
                key = st.secrets["SUPABASE_KEY"]
        except Exception:
            pass
        url = url or os.environ.get("SUPABASE_URL")
        key = key or os.environ.get("SUPABASE_KEY")
        if url and key:
            try:
                return create_client(url.strip(), key.strip())
            except Exception as e:
                self.recovery_warning = f"Lỗi kết nối Supabase (đang dùng dữ liệu máy): {e}"
        return None

    def _quarantine_db(self):
        backup = f"{self.db_path}.corrupt-{now_vn():%Y%m%d-%H%M%S}"
        shutil.copy(self.db_path, backup)
        os.remove(self.db_path)
        self._init_db()
        self.recovery_warning = f"Database bị lỗi, đã sao lưu tại: {backup}"

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.execute("PRAGMA synchronous=NORMAL;")
        return closing(conn)

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS projects ("
                "id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            conn.commit()

    def _read_rows(self):
        with self._connect() as conn:
            return conn.execute("SELECT id, data FROM projects ORDER BY rowid").fetchall()

    def _save_local(self, pid, pdata):
        payload = json.dumps(pdata, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO projects (id, data, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
                (pid, payload, now_vn().isoformat()),
            )
            conn.commit()

    def save_project(self, pid, pdata):
        self._save_local(pid, pdata)
        if self.sb is not None:
            try:
                self.sb.table("app_storage").upsert({"key": f"project_{pid}", "value": pdata}).execute()
            except Exception as e:
                return f"Đã lưu trên máy nhưng không đồng bộ được Cloud: {e}"
        return None

    def save_all(self, projects):
        for pid, pdata in projects.items():
            self.save_project(pid, pdata)

    def delete_project(self, pid):
        with self._connect() as conn:
            conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
            conn.commit()
        if self.sb is not None:
            try:
                self.sb.table("app_storage").delete().eq("key", f"project_{pid}").execute()
            except Exception:
                pass

    def load_all(self):
        warning = self.recovery_warning
        stamp = now_vn().strftime("%Y%m%d-%H%M%S")

        if self.sb is not None:
            try:
                res = self.sb.table("app_storage").select("key, value").like("key", "project_%").execute()
                if res.data:
                    cloud_projects = {
                        row["key"].removeprefix("project_"): row["value"]
                        for row in res.data if isinstance(row.get("value"), dict)
                    }
                    if cloud_projects:
                        migrated = migrate_projects(cloud_projects)
                        for pid, pdata in migrated.items():
                            self._save_local(pid, pdata)
                        return migrated, warning
            except Exception as e:
                warning = (warning or "") + f" Lỗi đọc dữ liệu từ Cloud: {e}"

        rows = self._read_rows()
        projects = {}
        for pid, payload in rows:
            try:
                projects[pid] = json.loads(payload)
            except json.JSONDecodeError:
                warning = (warning or "") + f" Bỏ qua dự án {pid} vì dữ liệu hỏng."
        if projects:
            projects = migrate_projects(projects)
            if self.sb is not None:
                self.save_all(projects)
            return projects, warning

        if os.path.exists(self.legacy_path):
            try:
                with open(self.legacy_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data:
                    projects = migrate_projects(data)
            except Exception:
                backup = f"{self.legacy_path}.corrupt-{stamp}"
                try:
                    shutil.copy(self.legacy_path, backup)
                    warning = f"File dữ liệu cũ bị lỗi, đã sao lưu tại: {backup}"
                except OSError:
                    pass

        if not projects:
            projects = make_default_projects()
        self.save_all(projects)
        return projects, warning


# ==========================================
# XUẤT FILE: .ics VÀ CSV
# ==========================================
def _ics_escape(s):
    return (str(s).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _ics_fold(line):
    out, cur, size = [], "", 0
    for ch in line:
        b = len(ch.encode("utf-8"))
        if size + b > 73:
            out.append(cur)
            cur, size = " " + ch, 1 + b
        else:
            cur += ch
            size += b
    out.append(cur)
    return "\r\n".join(out)


def plan_to_ics(project_name, plan):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    events = []
    for i, it in enumerate(plan.get("schedule", [])):
        d = parse_iso_date(it.get("date"))
        if not d or not is_run(it):
            continue
        desc = []
        if it.get("pace_target"):
            desc.append(f"Pace mục tiêu: {it['pace_target']} /km")
        if it.get("notes"):
            desc.append(str(it["notes"]))
        events += [
            "BEGIN:VEVENT",
            f"UID:{plan.get('id')}-{i}@running-coach",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{d:%Y%m%d}",
            f"DTEND;VALUE=DATE:{d + timedelta(days=1):%Y%m%d}",
            "SUMMARY:" + _ics_escape(f"{it.get('workout_type')} {km_planned(it):.1f} km"),
            "DESCRIPTION:" + _ics_escape("\n".join(desc)),
            "END:VEVENT",
        ]
    if not events:
        return ""
    head = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//AI Running Coach//VN//",
            "CALSCALE:GREGORIAN", f"X-WR-CALNAME:{_ics_escape(project_name)}"]
    return "\r\n".join(_ics_fold(line) for line in head + events + ["END:VCALENDAR"]) + "\r\n"


def project_to_csv(project):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Tuần", "Bắt đầu tuần", "Ngày", "Ngày tháng", "Loại", "Km kế hoạch", "Pace kế hoạch",
                "Hoàn thành", "Km thực", "Pace thực", "RPE", "Đau", "Ghi chú"])
    for p in project.get("plans", []):
        for it in p.get("schedule", []):
            w.writerow([
                p.get("title", ""), p.get("week_start", ""), it.get("day", ""), it.get("date", ""),
                it.get("workout_type", ""), km_planned(it), it.get("pace_target", ""),
                "x" if it.get("completed") else "",
                "" if to_float(it.get("actual_km")) is None else it.get("actual_km"),
                it.get("actual_pace", ""),
                "" if it.get("rpe") is None else it.get("rpe"),
                "" if it.get("pain") is None else it.get("pain"),
                it.get("notes", ""),
            ])
    return buf.getvalue()


# ==========================================
# GỌI AI (google-genai) — TỰ ĐỘNG ƯU TIÊN HYDROGEN -> 3.8 FLASH
# ==========================================
_RESOLVED_MODEL_CACHE = {}


def extract_valid_json(raw_response):
    clean_text = (raw_response or "").strip()
    clean_text = re.sub(r'^```(json)?\s*', '', clean_text, flags=re.IGNORECASE)
    clean_text = re.sub(r'\s*```$', '', clean_text)
    try:
        return json.loads(clean_text)
    except json.JSONDecodeError:
        pass
    start, end = clean_text.find("{"), clean_text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(clean_text[start:end + 1])
        except json.JSONDecodeError:
            pass
    raise AIOutputError(f"Dữ liệu JSON từ AI bị lỗi hoặc bị cắt cụt. Trích đoạn cuối: {clean_text[-80:]}")


def classify_error(exc):
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    text = f"{type(exc).__name__} {exc}".lower()
    if code == 429 or any(k in text for k in ("resource_exhausted", "quota", "rate limit", "429")):
        return "quota"
    if code in (401, 403) or any(k in text for k in ("api key", "api_key_invalid", "permission_denied", "unauthenticated")):
        return "auth"
    if code == 404 or "not_found" in text or "not found" in text:
        return "model"
    if code in (500, 502, 503, 504) or any(k in text for k in ("unavailable", "overloaded", "deadline", "timeout", "503")):
        return "transient"
    return "other"


def _default_factory(key):
    if genai is None:
        raise RuntimeError("Chưa cài thư viện google-genai (pip install google-genai).")
    return genai.Client(api_key=key)


def _resolve_model_alias(client, model_name):
    if model_name in _RESOLVED_MODEL_CACHE:
        return _RESOLVED_MODEL_CACHE[model_name]
    target = model_name.lower()
    keywords = ["hydrogen"] if "hydrogen" in target else (["3.8", "flash"] if "3.8" in target else [])
    if not keywords:
        _RESOLVED_MODEL_CACHE[model_name] = None
        return None
    try:
        for m in client.models.list():
            actions = getattr(m, "supported_actions", None)
            if actions is not None and "generateContent" not in actions:
                continue
            cand = (getattr(m, "name", "") or "").removeprefix("models/")
            low = cand.lower()
            if cand != model_name and all(kw in low for kw in keywords):
                _RESOLVED_MODEL_CACHE[model_name] = cand
                return cand
    except Exception:
        pass
    _RESOLVED_MODEL_CACHE[model_name] = None
    return None


def _call_model(client, model_name, prompt, schema=None):
    cfg = dict(temperature=0.2, max_output_tokens=8192, response_mime_type="application/json")
    if schema is not None:
        cfg["response_schema"] = schema
    response = client.models.generate_content(
        model=model_name, contents=prompt, config=types.GenerateContentConfig(**cfg)
    )
    return extract_valid_json(response.text)


def _normalize_model_list(model_name):
    if model_name is None or model_name == "auto":
        return list(MODEL_PRIORITY)
    if isinstance(model_name, (list, tuple)):
        return [m for m in model_name if str(m).strip()] or list(MODEL_PRIORITY)
    return [str(model_name).strip()]


def run_with_models_and_keys(api_keys, models, task_for_model, *, client_factory=None, sleep=time.sleep, max_transient=2):
    if not api_keys:
        return None, None, "Chưa có API key. Hãy thêm key vào HARDCODED_API_KEYS trong coach_core.py."
    factory = client_factory or _default_factory
    last_error = "Không có API key."

    for model_name in models:
        active_model = model_name
        alias_checked = False
        for key in api_keys:
            use_schema, retried_other, transient = True, False, 0
            try:
                client = factory(key)
            except Exception as e:
                last_error = f"Không tạo được client: {e}"
                continue

            while True:
                try:
                    result = task_for_model(client, active_model, use_schema)
                    return result, active_model, ""
                except Exception as e:
                    kind = classify_error(e)
                    last_error = f"[{active_model}] {type(e).__name__}: {str(e)[:300]}"
                    if kind == "model" and not alias_checked:
                        alias_checked = True
                        resolved = _resolve_model_alias(client, active_model)
                        if resolved:
                            active_model = resolved
                            continue
                    if kind in ("quota", "auth", "model"):
                        break
                    if kind == "transient" and transient < max_transient:
                        transient += 1
                        sleep(1.5 * transient)
                        continue
                    if kind == "other" and not retried_other:
                        retried_other, use_schema = True, False
                        continue
                    break

    return None, None, f"Lỗi tạo lịch (đã thử hết model & key): {last_error}"


def _race_info(profile, today):
    race_date = profile.get("race_date", "")
    left = days_to_race(profile, today)
    taper_d = taper_days_for_goal(profile.get("goal"))
    if not race_date:
        return "Không có ngày thi đấu cụ thể."
    if left is None:
        return "Lỗi định dạng ngày Race."
    if left <= 0:
        return f"{race_date} (Đã đến ngày Race!)."
    if left <= taper_d:
        return f"{race_date} (Còn {left} ngày — giai đoạn TAPER {taper_d} ngày cho {profile.get('goal')}: giảm khối lượng, giữ 1-2 đoạn ngắn ở Race Pace để giữ cảm giác chân)."
    return f"{race_date} (Còn {left} ngày)."


def build_prompt(profile, history, week_index, week_start, today, phase, zones, cap, cap_reason, signals,
                 has_history=False, insights=None, vdot=None, prev_sunday_hard=False):
    days_str = ", ".join(profile.get("days", []))
    max_dist = float(profile.get("max_distance") or 8.0)
    target_pace = resolve_target_pace(profile)
    target_line = f", Thời gian đích: {profile['target_time']}" if parse_duration(profile.get("target_time")) else ""
    vdot_line = f" (VDOT hiện tại ≈ {vdot:.1f})" if vdot else ""
    rules = [
        f"- Chỉ xếp buổi tập vào các ngày: {days_str}. Mỗi ngày tối đa 1 buổi.",
        f"- distance_km của mỗi buổi KHÔNG vượt quá {max_dist:g} km (và Long Run ≤ 35% tổng km tuần nếu có ≥ 3 buổi).",
        "- workout_type chỉ được là một trong: " + ", ".join(WORKOUT_TYPES) + ".",
        "- Tên ngày phải đúng một trong: " + ", ".join(ALL_DAYS) + ".",
        "- Tuân thủ chuẩn 80/20: tối đa 2 buổi cường độ cao (Interval/Tempo/Threshold) mỗi tuần, tổng km buổi nặng ≤ 25% tổng km tuần, KHÔNG xếp 2 buổi nặng sát ngày.",
        "- pace_target dạng mm:ss và BẮT BUỘC nằm trong [VÙNG PACE VDOT] theo thể lực hiện tại (không ép chạy theo pace mục tiêu khi VDOT chưa tới; chỉ ghi chú đoạn chạy thử Race Pace nếu ở giai đoạn Peak/Taper).",
        "- distance_km của mỗi buổi PHẢI là số chẵn hoặc số lẻ 0.5 km (ví dụ: 3.0, 3.5, 4.0, 5.5).",
    ]
    if prev_sunday_hard:
        rules.append("- Chủ Nhật tuần trước là buổi nặng: KHÔNG xếp Interval/Tempo/Threshold vào Thứ 2 tuần này.")
    if cap:
        rules.append(f"- TỔNG km cả tuần KHÔNG vượt quá {cap:g} km ({cap_reason}).")
    else:
        rules.append("- Tuần đầu tiên: bắt đầu thận trọng, không dồn khối lượng.")
    if signals.get("physio_fatigue"):
        rules.append("- BẮT BUỘC giảm tải phục hồi tuần này: " + "; ".join(signals["reasons"]) + ".")
    elif signals.get("missed_week"):
        rules.append("- Tuần trước runner bận nên hụt buổi (không chấn thương): khôi phục êm khối lượng trong trần cho phép, ưu tiên Easy/Long Run nhẹ nhàng.")
    elif signals.get("hold"):
        rules.append("- Giữ nguyên khối lượng và độ khó tuần này (không tăng Long Run hoặc tốc độ) để ổn định nền hiếu khí.")
    if signals.get("boost"):
        rules.append("- Các buổi chất lượng tuần trước hoàn thành tốt với RPE nhẹ: có thể tăng nhẹ độ thử thách trong giới hạn VDOT và trần ACWR, đồng thời nhắc tới sự tiến bộ trong week_summary.")
    if signals.get("last_feedback"):
        rules.append(f"- BẮT BUỘC phản hồi trực tiếp và điều chỉnh giáo án theo cảm nhận tuần trước của runner: \"{signals['last_feedback']}\".")
    if has_history:
        rules.append("- Coi thông số hồ sơ ban đầu là điểm xuất phát; thiết kế giáo án dựa trên VDOT, ACWR và cảm nhận thực tế trong [LỊCH SỬ].")
    if to_text(profile.get("injuries")) not in ("", "Không có"):
        rules.append("- Runner có chấn thương: tránh Interval và giảm cường độ nếu liên quan.")
    rules.append("- Chỉ trả về JSON hợp lệ, không thêm giải thích hay markdown.")

    zone_block = ("[VÙNG PACE VDOT HIỆN TẠI (tính theo %vVO2max — hãy dùng chính xác, đừng tự đoán)]\n" + zones_text(zones)) if zones else ""
    insight_block = ""
    if insights:
        insight_block = (
            "[PHÂN TÍCH TỰ ĐỘNG TỪ DỮ LIỆU THẬT (đã lọc nhiễu; tín hiệu sinh lý phải tuân theo, "
            "thói quen thì ưu tiên nếu không vi phạm ràng buộc bên dưới)]\n"
            + "\n".join(f"- {b}" for b in insights)
        )
    return f"""
Bạn là Huấn luyện viên Chạy bộ AI chuyên nghiệp (chuẩn Jack Daniels VDOT & 80/20). Thiết kế giáo án 1 tuần dạng JSON.

[THÔNG TIN RUNNER]
- Hôm nay: {today.strftime('%d/%m/%Y')} ({ALL_DAYS[today.weekday()]})
- Tuần số: {week_index} (từ {week_start:%d/%m/%Y} đến {week_start + timedelta(days=6):%d/%m/%Y})
- Giai đoạn huấn luyện: {PHASE_LABEL[phase]}
- Mục tiêu: {profile.get('goal')}
- Năng lực hiện tại: {profile.get('current_pace')} /km{vdot_line} | Race Pace mục tiêu: {target_pace} /km{target_line}
- Ngày thi đấu: {_race_info(profile, today)}
- Trần quãng đường 1 buổi: {max_dist:g} km
- Chấn thương: {to_text(profile.get('injuries')) or 'Không có'}
- Ghi chú của runner: {to_text(profile.get('notes')) or 'Không có'}
- Các ngày có thể tập: {days_str}

{zone_block}

[LỊCH SỬ]
{history}

{insight_block}

[RÀNG BUỘC BẮT BUỘC]
{chr(10).join(rules)}

[CẤU TRÚC JSON]
{{
    "default_title": "Tuần {week_index}: [Tên]",
    "week_summary": "Lời khuyên ngắn gọn (<50 từ)",
    "schedule": [
        {{
            "day": "Thứ X",
            "workout_type": "Easy Run",
            "distance_km": 5.0,
            "pace_target": "06:30",
            "notes": "Ghi chú ngắn"
        }}
    ]
}}
"""


def generate_running_plan(api_keys, profile, plans, model_name=None, *, week_start=None, today=None,
                          client_factory=None, sleep=time.sleep, memory=None):
    today = today or today_vn()
    week_start = monday_of(week_start or default_week_start(today))
    week_index = next_week_index(plans)
    goal = profile.get("goal")
    ref_date = max(today, week_start)
    days_left = days_to_race(profile, ref_date)
    total_prep_days = project_total_prep_days(profile, plans, today)
    phase = training_phase(days_left, goal=goal, total_prep_days=total_prep_days)
    has_injury = to_text(profile.get("injuries")) not in ("", "Không có")

    vdot = resolve_effective_vdot(profile, plans)
    eff_pace_sec = resolve_effective_pace(profile, plans)
    eff_max_dist = resolve_effective_max_dist(profile, plans)
    effective_profile = dict(
        profile,
        current_pace=sec_to_pace(eff_pace_sec) if eff_pace_sec else profile.get("current_pace"),
        target_pace=resolve_target_pace(profile),
        max_distance=eff_max_dist,
    )

    zones = compute_zones(effective_profile, phase, plans)
    signals = load_signals(plans)
    cap, cap_reason, chronic_km, is_deload = compute_weekly_cap(
        plans, week_index, days_left, goal=goal, phase=phase, has_injury=has_injury
    )
    prev_sun_hard = _prev_week_had_sunday_hard(plans)
    insights = build_insight_block(plans, memory)
    prompt = build_prompt(
        effective_profile, build_history_text(plans), week_index, week_start, today,
        phase, zones, cap, cap_reason, signals, has_history=bool(plans), insights=insights,
        vdot=vdot, prev_sunday_hard=prev_sun_hard,
    )

    def task(client, active_model, use_schema):
        data = _call_model(client, active_model, prompt, PlanModel if use_schema else None)
        if not isinstance(data, dict) or not isinstance(data.get("schedule"), list):
            raise AIOutputError("JSON thiếu cấu trúc 'schedule'.")
        cleaned, warns = validate_plan(
            data["schedule"], effective_profile, week_start=week_start,
            zones=zones, cap_km=cap, prev_sunday_hard=prev_sun_hard,
        )
        if not cleaned:
            raise AIOutputError("AI không trả về buổi tập hợp lệ nào.")
        return {
            "default_title": to_text(data.get("default_title")) or f"Tuần {week_index}",
            "week_summary": to_text(data.get("week_summary")),
            "schedule": cleaned, "warnings": warns,
            "ai_schedule": copy.deepcopy(cleaned),
        }

    models = _normalize_model_list(model_name)
    result, used_model, err = run_with_models_and_keys(
        api_keys, models, task, client_factory=client_factory, sleep=sleep
    )
    if err:
        return {"error": err}
    result.update({
        "week_start": week_start.isoformat(), "week_index": week_index, "phase": phase,
        "vdot": vdot, "chronic_km": chronic_km, "is_deload": is_deload,
        "cap_km": cap, "cap_reason": cap_reason, "model_used": used_model, "insights": insights,
        "zones": {t: [round(lo), round(hi)] for t, (lo, hi) in zones.items()},
    })
    return result


def regenerate_session(api_keys, profile, draft, day, model_name=None, hint="", *,
                       client_factory=None, sleep=time.sleep):
    others = [it for it in draft.get("schedule", []) if normalize_day(it.get("day")) != day]
    cap = draft.get("cap_km")
    remaining = max(cap - sum(km_planned(o) for o in others if is_run(o)), 1.0) if cap else None
    zones = {t: tuple(v) for t, v in (draft.get("zones") or {}).items()}
    ws = parse_iso_date(draft.get("week_start"))
    prof = dict(profile, days=sorted(set(profile.get("days") or []) | {day}))
    max_dist = float(profile.get("max_distance") or 8.0)

    ctx = "\n".join(f"- {o.get('day')}: {o.get('workout_type')} {km_planned(o):.1f} km @ {o.get('pace_target')}" for o in others) or "(không có)"
    prompt = f"""
Bạn là Huấn luyện viên Chạy bộ AI. Hãy thiết kế LẠI đúng 1 buổi tập cho {day} trong tuần đang soạn.

[CÁC BUỔI KHÁC TRONG TUẦN]
{ctx}

[RÀNG BUỘC]
- Mục tiêu: {profile.get('goal')}. Chấn thương: {to_text(profile.get('injuries')) or 'Không có'}.
- distance_km không vượt quá {max_dist:g}{f'; km còn lại của tuần tối đa {remaining:.1f}' if remaining else ''}.
- workout_type chỉ là một trong: {', '.join(WORKOUT_TYPES)}.
{('- Vùng pace VDOT:' + chr(10) + zones_text(zones)) if zones else ''}
- Yêu cầu thêm của runner: {to_text(hint) or 'không có'}
- Buổi mới phải KHÁC buổi hiện tại ở {day}. Chỉ trả về 1 đối tượng JSON.

[CẤU TRÚC JSON]
{{"day": "{day}", "workout_type": "Easy Run", "distance_km": 5.0, "pace_target": "06:30", "notes": "Ghi chú ngắn"}}
"""

    def task(client, active_model, use_schema):
        data = _call_model(client, active_model, prompt, SessionModel if use_schema else None)
        if isinstance(data, dict) and isinstance(data.get("schedule"), list) and data["schedule"]:
            data = data["schedule"][0]
        if not isinstance(data, dict):
            raise AIOutputError("JSON buổi tập không hợp lệ.")
        data["day"] = day
        cleaned, warns = validate_plan([data], prof, week_start=ws, zones=zones, cap_km=remaining)
        if not cleaned:
            raise AIOutputError("AI không trả về buổi tập hợp lệ.")
        return {"item": cleaned[0], "warnings": warns}

    models = _normalize_model_list(model_name)
    result, used_model, err = run_with_models_and_keys(
        api_keys, models, task, client_factory=client_factory, sleep=sleep
    )
    if err:
        return {"error": err}
    result["model_used"] = used_model
    return result
