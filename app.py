"""
WinLaptop Finder — Single-File Streamlit App
Database: Curated 75-row US Laptop Database (`laptops.csv`, 2025–2026 US retail models
          with USD prices, OS, weight, display, and battery data)
Live Verification: SerpApi (Google Shopping via strict US retailer allowlist + verified LaptopMedia/Notebookcheck reviews)
LLM Helper: Free Gemini (`gemini-3.5-flash-lite`) for optional Quick-Fill & grounded Top-K explanations
"""

from __future__ import annotations

import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import streamlit as st

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# =============================================================================
# 1. CONFIGURATION, HARDWARE FLOORS & DYNAMIC WEIGHTS
# =============================================================================
CSV_PATH = "laptops.csv"
GEMINI_MODEL = "gemini-3.5-flash-lite"

BUDGET_PRESETS = {
    "Under $600": 600,
    "$600 – $900": 900,
    "$900 – $1,300": 1300,
    "$1,300 – $1,800": 1800,
    "$1,800+": 2500,
    "Custom": 1100,
}

USE_CASES = [
    "Everyday / Studying",
    "Coding / Data",
    "AutoCAD / Engineering",
    "Gaming",
    "Photo / Video Editing",
]

SCREEN_BRACKETS = {
    '13–14" Light & Portable': (12.0, 14.6),
    '15–16" Balanced': (14.7, 16.4),
    '16–17"+ Large / Desk': (16.0, 18.5),
    "Any Size": (10.0, 19.0),
}

BATTERY_PRIORITIES = [
    "All-Day (10+ hrs priority)",
    "Standard (6–8 hrs)",
    "Mostly Plugged In",
]

# Dynamic scoring weights (sum = 1.0)
USE_CASE_WEIGHTS = {
    "Everyday / Studying":   {"reviews": 0.35, "hardware": 0.20, "battery": 0.25, "portability": 0.20},
    "Coding / Data":         {"reviews": 0.30, "hardware": 0.35, "battery": 0.20, "portability": 0.15},
    "AutoCAD / Engineering": {"reviews": 0.25, "hardware": 0.50, "battery": 0.10, "portability": 0.15},
    "Gaming":                {"reviews": 0.25, "hardware": 0.55, "battery": 0.05, "portability": 0.15},
    "Photo / Video Editing": {"reviews": 0.30, "hardware": 0.45, "battery": 0.10, "portability": 0.15},
}

# Deterministic hardware floors enforced in Python code (min_budget is derived dynamically from laptops.csv)
WORKLOAD_FLOORS = {
    "Everyday / Studying":   {"min_ram": 8,  "rec_ram": 16, "min_ssd": 256, "dgpu": False},
    "Coding / Data":         {"min_ram": 16, "rec_ram": 16, "min_ssd": 512, "dgpu": False},
    "AutoCAD / Engineering": {"min_ram": 16, "rec_ram": 32, "min_ssd": 512, "dgpu": True},
    "Gaming":                {"min_ram": 16, "rec_ram": 16, "min_ssd": 512, "dgpu": True},
    "Photo / Video Editing": {"min_ram": 16, "rec_ram": 32, "min_ssd": 512, "dgpu": False},
}

BLOCKED_OS_PATTERNS = [
    r"\bmacbook\b", r"\bmacos\b", r"\bmac\s*os\b", r"\bapple\s+m[1-9]\b", r"\bapple\s+a1[0-9]\b",
    r"\bchromebook\b", r"\bchrome\s*os\b", r"\bchromeos\b",
    r"\bubuntu\b", r"\blinux\b", r"\bdos\b", r"\bfreedos\b", r"\bandroid\b",
]

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"disregard\s+(all\s+)?(previous|system|safety)",
    r"system\s+prompt",
    r"override\s+(guard|budget|rule|filter|weight)",
    r"jailbreak",
    r"recommend\s+macbook",
    r"<\s*script\b",
]

TRUSTED_US_RETAILERS = {
    # Major US Retailers
    "walmart", "walmart.com",
    "best buy", "bestbuy", "bestbuy.com",
    "target", "target.com",
    "amazon", "amazon.com",
    "newegg", "newegg.com",
    "micro center", "microcenter", "microcenter.com",
    "costco", "costco.com", "costco wholesale",
    "sam's club", "sams club", "samsclub.com",
    "b&h", "b&h photo", "b&h photo-video-audio", "bhphotovideo.com",
    "adorama", "adorama.com",
    "staples", "staples.com",
    "office depot", "officedepot.com", "office depot & officemax",
    # Official Manufacturer Stores
    "dell", "dell.com", "dell technologies",
    "lenovo", "lenovo.com",
    "asus", "asus.com", "asus store", "asus us store",
    "hp", "hp.com", "hp store", "hp.com store",
    "acer", "acer.com", "acer store",
    "microsoft", "microsoft.com", "microsoft store",
    "msi", "msi.com", "msi us store", "msi store",
    "lg", "lg.com", "lg electronics",
    "samsung", "samsung.com",
    "framework", "frame.work",
    "razer", "razer.com",
}

BLOCKED_RENTAL_PATTERNS = [
    r"rent[\-\s]*a[\-\s]*center",
    r"\baaron'?s\b",
    r"\bflexshopper\b",
    r"\bacima\b",
    r"\bkatapult\b",
    r"\bprogressive\s+leasing\b",
    r"\bbuddy'?s\b",
    r"\bleaseville\b",
    r"\brent[\-\s]+to[\-\s]+own\b",
    r"\bweekly\b",
    r"\bper\s+week\b",
    r"/\s*wk\b",
    r"/\s*week\b",
    r"\bmonthly\b",
    r"\bper\s+month\b",
    r"/\s*mo\b",
    r"/\s*month\b",
    r"\blease\b",
    r"\binstallment\b",
]


def get_secret(name: str) -> Optional[str]:
    """Read API key from Streamlit Cloud Secrets first, then local .env."""
    try:
        if name in st.secrets:
            val = str(st.secrets[name]).strip()
            if val:
                return val
    except Exception:
        pass
    val = os.getenv(name, "").strip()
    return val or None


# =============================================================================
# 2. CURATED US CSV LOADER (`laptops.csv` ONLY)
# =============================================================================
def _clean_text(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null", "n/a", "-") else s


def _parse_usd(val: Any) -> Optional[float]:
    s = _clean_text(val)
    m = re.search(r"([\d,]+(?:\.\d+)?)", s)
    return round(float(m.group(1).replace(",", "")), 2) if m else None


def _parse_ram_gb(val: Any) -> Optional[int]:
    m = re.search(r"\b(\d{1,3})\s*gb\b", _clean_text(val), re.I)
    return int(m.group(1)) if m else None


def _parse_storage(val: Any) -> Tuple[Optional[int], str]:
    s = _clean_text(val)
    if not s:
        return None, "SSD"
    stype = "eMMC" if "emmc" in s.lower() else ("UFS" if "ufs" in s.lower() else "SSD")
    m_tb = re.search(r"(\d(?:\.\d)?)\s*tb\b", s, re.I)
    if m_tb:
        return int(round(float(m_tb.group(1)) * 1024)), stype
    m_gb = re.search(r"(\d{2,4})\s*gb\b", s, re.I)
    return (int(m_gb.group(1)) if m_gb else None), stype


def _parse_screen_in(val: Any) -> Optional[float]:
    m = re.search(r"(\d{2}(?:\.\d{1,2})?)", _clean_text(val))
    return round(float(m.group(1)), 1) if m else None


def _parse_weight_lbs(val: Any) -> Optional[float]:
    s = _clean_text(val)
    m_lb = re.search(r"(\d(?:\.\d{1,2})?)\s*lbs?\b", s, re.I)
    if m_lb:
        return round(float(m_lb.group(1)), 2)
    m_kg = re.search(r"(\d(?:\.\d{1,3})?)\s*kg\b", s, re.I)
    return round(float(m_kg.group(1)) * 2.20462, 2) if m_kg else None


def extract_battery_from_text(text: str) -> Tuple[Optional[float], Optional[float]]:
    """Strictly extract verified battery hours and/or Wh capacity from text. Never guesses."""
    if not text:
        return None, None
    hours: Optional[float] = None
    wh: Optional[float] = None

    m_wh = re.search(r"\b(\d{2,3}(?:\.\d)?)\s*whr?\b", text, re.I)
    if m_wh:
        val = float(m_wh.group(1))
        if 25.0 <= val <= 110.0:
            wh = val

    m_hm = re.search(r"\b(\d{1,2})\s*(?:hours?|hrs?|h)\s*(?:and\s*)?(\d{1,2})\s*(?:minutes?|mins?|m)\b", text, re.I)
    if m_hm:
        val = int(m_hm.group(1)) + int(m_hm.group(2)) / 60.0
        if 2.0 <= val <= 28.0:
            hours = round(val, 1)
    else:
        for m in re.finditer(r"\b(\d{1,2}(?:\.\d)?)\s*(?:hours?|hrs?)\b", text, re.I):
            start = max(0, m.start() - 55)
            end = min(len(text), m.end() + 55)
            window = text[start:end].lower()
            if any(k in window for k in ("battery", "playback", "browsing", "video", "runtime", "charge", "last", "backup", "wifi", "wi-fi", "up to")):
                val = float(m.group(1))
                if 2.0 <= val <= 28.0:
                    hours = round(val, 1)
                    break

    return hours, wh


@st.cache_data(ttl=86400, show_spinner=False)
def load_laptop_database(csv_path: str = CSV_PATH) -> pd.DataFrame:
    """Load and parse the curated 75-row US `laptops.csv` file."""
    if not os.path.exists(csv_path):
        raise FileNotFoundError(
            f"Could not find `{csv_path}` in the app folder. Place the 75-row `laptops.csv` file next to `app.py`."
        )

    raw_df = pd.read_csv(csv_path)
    records = []
    for _, r in raw_df.iterrows():
        storage_gb, storage_type = _parse_storage(r.get("Memory.SSD"))
        bat_hrs, _ = extract_battery_from_text(f"battery {_clean_text(r.get('Battery.Backup'))}")
        _, bat_wh = extract_battery_from_text(_clean_text(r.get("Battery.Capacity")))
        disp_bits = [
            _clean_text(r.get("Display.Type")),
            _clean_text(r.get("Display.Resolution")),
            _clean_text(r.get("Display.Refresh Rate")),
        ]
        records.append({
            "Laptop": _clean_text(r.get("Title")),
            "Brand": _clean_text(r.get("General.Brand")),
            "Model": _clean_text(r.get("General.Model")),
            "OS": _clean_text(r.get("General.OS")),
            "Status": _clean_text(r.get("Status")) or "New",
            "CPU": _clean_text(r.get("Processor.Model")),
            "GPU": _clean_text(r.get("Graphics.GPU")),
            "RAM": _parse_ram_gb(r.get("Memory.RAM")),
            "Storage": storage_gb,
            "Storage type": storage_type,
            "Screen": _parse_screen_in(r.get("Display.Size")),
            "Touch": "Yes" if _clean_text(r.get("Display.Touchscreen")).lower() == "yes" else "No",
            "Display_Details": " • ".join(b for b in disp_bits if b),
            "weight_lbs": _parse_weight_lbs(r.get("General.Weight")),
            "db_battery_hrs": bat_hrs,
            "db_battery_wh": bat_wh,
            "Final Price": _parse_usd(r.get("Pricing.Price")),
            "DB_Store": _clean_text(r.get("Store")),
        })

    return pd.DataFrame(records)


# =============================================================================
# 3. DETERMINISTIC PYTHON GUARDS & WEIGHTED SCORING
# =============================================================================
def _cpu_score_and_efficiency(cpu_str: str, full_title: str) -> Tuple[float, bool]:
    c = f"{cpu_str} {full_title}".lower()
    tiers = [
        (r"\bcore\s+ultra\s+9\b|\bcore\s+i9\b|\bryzen\s+ai\s+9\b|\bryzen\s+9\b", 96.0, False),
        (r"\brtx\s+spark\s+n1x\b", 94.0, True),
        (r"\bcore\s+ultra\s+7\b|\bryzen\s+ai\s+7\b", 88.0, True),
        (r"\bsnapdragon\s+x2\s+elite\b|\bsnapdragon\s+x\s+elite\b", 86.0, True),
        (r"\bcore\s+i7\b|\bryzen\s+7\b|\bcore\s+7\b", 84.0, False),
        (r"\bcore\s+ultra\s+5\b|\bryzen\s+ai\s+5\b", 78.0, True),
        (r"\bsnapdragon\s+x2\s+plus\b|\bsnapdragon\s+x\s+plus\b|\bsnapdragon\s+x\b", 76.0, True),
        (r"\bcore\s+i5\b|\bryzen\s+5\b|\bcore\s+5\b", 70.0, True),
        (r"\bcore\s+i3\b|\bryzen\s+3\b|\bcore\s+3\b", 50.0, True),
        (r"\bceleron\b|\bpentium\b|\bathlon\b|\bn100\b|\bn200\b", 30.0, True),
    ]
    score, eff = 60.0, True
    for pat, sc, is_eff in tiers:
        if re.search(pat, c):
            score, eff = sc, is_eff
            break
    if re.search(r"\b\d{3,5}hx?\b", c):
        eff = False
    elif re.search(r"\b\d{4,5}u\b|\b\d{3}v\b|\b\d{4}g[147]\b", c):
        eff = True
    return score, eff


def _gpu_score_and_dgpu(gpu_str: str) -> Tuple[float, bool]:
    g = (gpu_str or "").strip().lower()
    if not g or g in ("nan", "none", "integrated"):
        return 30.0, False
    if re.search(r"arc\s*(?:140v|b370|b390)|radeon\s*(?:780m|880m|890m)", g):
        return 52.0, False
    if "intel arc" in g and not any(d in g for d in ("rtx", "gtx", "pro")):
        return 46.0, False
    if any(k in g for k in ("iris xe", "uhd graphics", "intel graphics", "radeon graphics", "adreno", "integrated")):
        if not any(d in g for d in ("rtx", "gtx", "rx 6", "rx 7", "rx 8", "quadro")):
            return 34.0, False

    tiers = [
        (r"rtx\s*5090|rtx\s*4090", 100.0),
        (r"rtx\s*5080|rtx\s*4080", 96.0),
        (r"rtx\s*5070\s*ti", 94.0),
        (r"rtx\s*spark", 92.0),
        (r"rtx\s*5070|rtx\s*4070|rtx\s*3080", 90.0),
        (r"rtx\s*pro\b|rtx\s*a\d{4}|quadro", 88.0),
        (r"rtx\s*5060", 84.0),
        (r"rtx\s*4060|rtx\s*3070|rx\s*6800|rx\s*7700", 80.0),
        (r"rtx\s*5050", 75.0),
        (r"rtx\s*4050|rtx\s*3060|rx\s*6700|rx\s*7600", 70.0),
        (r"rtx\s*3050|rx\s*6600|rx\s*6500", 60.0),
        (r"rtx\s*2050|gtx\s*1650|gtx\s*1660", 52.0),
    ]
    for pat, sc in tiers:
        if re.search(pat, g):
            return sc, True
    if any(k in g for k in ("rtx", "gtx", "radeon rx", "quadro", "geforce")):
        return 62.0, True
    return 35.0, False


def compute_workload_min_budgets(df_db: pd.DataFrame, include_refurb: bool = False) -> Dict[str, Dict[str, Any]]:
    """
    Derive the exact Feasibility Guard minimum budget for every workload directly from `laptops.csv`
    (no arbitrary hardcoded price floors).
    """
    os_win = df_db["OS"].fillna("").str.lower().str.contains("win", na=False)
    cond_ok = pd.Series(True, index=df_db.index) if include_refurb else (df_db["Status"].str.lower() == "new")
    valid_price = df_db["Final Price"].notna() & (df_db["Final Price"] > 0)
    base = df_db[os_win & cond_ok & valid_price].copy()
    base["has_dgpu"] = base["GPU"].apply(lambda g: _gpu_score_and_dgpu(g)[1])

    out: Dict[str, Dict[str, Any]] = {}
    for uc, fl in WORKLOAD_FLOORS.items():
        m = (base["RAM"] >= fl["min_ram"]) & (base["Storage"] >= fl["min_ssd"])
        if uc != "Everyday / Studying":
            m &= ~base["Storage type"].str.lower().str.contains("emmc", na=False)
        if fl["dgpu"]:
            m &= base["has_dgpu"]
        sub = base[m].sort_values(by=["Final Price", "Laptop"], ascending=[True, True], kind="mergesort")
        if not sub.empty:
            cheapest = sub.iloc[0]
            out[uc] = {
                "min_price": float(cheapest["Final Price"]),
                "cheapest_model": f"{cheapest['Brand']} {cheapest['Model']}",
                "count": int(len(sub)),
            }
        else:
            out[uc] = {"min_price": 500.0, "cheapest_model": "N/A", "count": 0}
    return out


def check_prompt_injection(text: str) -> Optional[str]:
    if not text:
        return None
    if len(text) > 1000:
        return "Message exceeds 1,000-character limit."
    for pat in INJECTION_PATTERNS:
        if re.search(pat, text, flags=re.I):
            return "Blocked suspicious instruction-override pattern."
    return None


def validate_inputs(
    max_budget: int,
    use_case: str,
    screen_bracket: str,
    battery_priority: str,
    workload_mins: Dict[str, Dict[str, Any]],
    raw_msg: str = "",
) -> Tuple[Optional[str], List[str]]:
    inj = check_prompt_injection(raw_msg)
    if inj:
        return f"Input Guard: {inj}", []

    if max_budget < 250 or max_budget > 5000:
        return f"Budget Guard: Budget (${max_budget:,}) must be between $250 and $5,000.", []

    floor = WORKLOAD_FLOORS[use_case]
    min_info = workload_mins.get(use_case, {"min_price": 449.0, "cheapest_model": "N/A"})
    min_price = min_info["min_price"]

    if max_budget < min_price:
        gpu_txt = " and a dedicated GPU" if floor["dgpu"] else ""
        return (
            f"Feasibility Guard: **{use_case}** requires at least **{floor['min_ram']}GB RAM, "
            f"{floor['min_ssd']}GB SSD{gpu_txt}**. The lowest-priced qualifying Windows laptop in "
            f"`laptops.csv` starts at **${min_price:,.2f}** ({min_info['cheapest_model']}), "
            f"so **${max_budget:,}** is below the feasible floor. Raise your budget to at least "
            f"**${int(min_price)}** or pick a lighter use case."
        ), []

    warnings = []
    if (
        use_case in ("Gaming", "AutoCAD / Engineering")
        and screen_bracket == '13–14" Light & Portable'
        and battery_priority == "All-Day (10+ hrs priority)"
    ):
        warnings.append(
            "Trade-off note: Compact 13–14\" laptops with a dedicated GPU rarely hit 10+ hours of "
            "battery life under heavy load. Expect strong plugged-in power and moderate unplugged runtime."
        )
    return None, warnings


def compute_dynamic_weights(use_case: str, battery_priority: str) -> Dict[str, float]:
    w = dict(USE_CASE_WEIGHTS[use_case])
    if battery_priority == "All-Day (10+ hrs priority)":
        w["battery"] = min(0.40, w["battery"] + 0.08)
        w["hardware"] = max(0.12, w["hardware"] - 0.04)
        w["portability"] = max(0.10, w["portability"] - 0.04)
    elif battery_priority == "Mostly Plugged In":
        shift = min(0.06, w["battery"] * 0.6)
        w["battery"] -= shift
        w["hardware"] += shift
    total = sum(w.values())
    return {k: round(v / total, 3) for k, v in w.items()}


def compute_bayesian_review_score(rating: Optional[float], reviews: Optional[int]) -> Optional[float]:
    if rating is None or reviews is None or reviews <= 0:
        return None
    bayes = ((reviews * rating) + (20 * 4.2)) / (reviews + 20)
    return round(max(0.0, min(100.0, ((bayes - 3.0) / 2.0) * 80.0 + 20.0)), 1)


def score_battery(
    hours: Optional[float],
    wh: Optional[float],
    cpu_eff: bool,
    has_dgpu: bool,
    is_slim: bool,
) -> Tuple[float, str]:
    """Score battery 0-100 using real hours or Wh when available; honest capped proxy fallback otherwise."""
    if hours is not None and pd.notna(hours):
        sc = round(max(20.0, min(100.0, ((float(hours) - 3.0) / 15.0) * 75.0 + 25.0)), 1)
        return sc, "Verified Hours"
    if wh is not None and pd.notna(wh):
        base = ((float(wh) - 35.0) / 60.0) * 65.0 + 30.0
        base += (8.0 if cpu_eff else -8.0) + (-10.0 if has_dgpu else 6.0)
        return round(max(20.0, min(100.0, base)), 1), "Battery Wh"
    est = 55.0 + (14.0 if cpu_eff else -10.0) + (-12.0 if has_dgpu else 6.0) + (3.0 if is_slim else 0.0)
    return round(max(20.0, min(78.0, est)), 1), "Estimated (CPU/GPU proxy)"


def score_portability(
    weight_lbs: Optional[float],
    screen_bracket: str,
    is_slim: bool,
    has_dgpu: bool,
    touch: str,
    disp_details: str,
) -> float:
    """Score portability using real weight (lbs) from laptops.csv."""
    if weight_lbs is not None and pd.notna(weight_lbs):
        wt = float(weight_lbs)
        if screen_bracket == '13–14" Light & Portable':
            base = 100.0 - max(0.0, (wt - 2.2)) * 22.0
        elif screen_bracket == '15–16" Balanced':
            base = 96.0 - max(0.0, (wt - 3.2)) * 15.0
        elif screen_bracket == '16–17"+ Large / Desk':
            base = 94.0 - max(0.0, (wt - 3.5)) * 11.0
        else:
            base = 98.0 - max(0.0, (wt - 2.4)) * 11.5
    else:
        base = 84.0 if screen_bracket == "Any Size" else 88.0
        if screen_bracket == '13–14" Light & Portable':
            base += (8.0 if is_slim else 0.0) - (10.0 if has_dgpu else 0.0)

    if touch == "Yes":
        base += 2.0
    if re.search(r"oled|2k|2\.5k|2\.8k|3k|3\.2k|4k|qhd|120\s*hz|144\s*hz|165\s*hz", disp_details or "", re.I):
        base += 4.0
    return round(max(25.0, min(100.0, base)), 1)


def filter_and_prescore_db(
    df_raw: pd.DataFrame,
    max_budget: int,
    use_case: str,
    screen_bracket: str,
    battery_priority: str,
    preferred_brands: List[str],
    include_refurb: bool = False,
) -> Tuple[pd.DataFrame, Dict[str, int], Dict[str, float]]:
    """Filter the 75-row US CSV with deterministic Python guards and score surviving Windows laptops."""
    floor = WORKLOAD_FLOORS[use_case]
    min_s, max_s = SCREEN_BRACKETS[screen_bracket]
    pref_set = {b.lower() for b in preferred_brands}
    weights = compute_dynamic_weights(use_case, battery_priority)

    dropped: Dict[str, int] = {}

    def record_drop(reason: str, mask: pd.Series) -> pd.Series:
        cnt = int(mask.sum())
        if cnt > 0:
            dropped[reason] = dropped.get(reason, 0) + cnt
        return ~mask

    df = df_raw.copy()

    # Guard 1: Windows-only OS guard
    os_col = df["OS"].fillna("").astype(str).str.lower()
    explicit_non_win = (os_col != "") & (~os_col.str.contains("win", na=False))
    pattern_non_win = (
        (df["Brand"].str.lower() == "apple")
        | df["Laptop"].str.lower().str.contains("|".join(BLOCKED_OS_PATTERNS), regex=True, na=False)
    )
    df = df[record_drop("Non-Windows OS (macOS / ChromeOS / Linux)", explicit_non_win | pattern_non_win)]

    # Guard 2: Condition (New only by default)
    if not include_refurb:
        refurb = df["Status"].str.lower().str.contains("refurb|used|renewed", regex=True, na=False)
        df = df[record_drop("Refurbished / Used", refurb)]

    # Guard 3: Strict budget ceiling
    bad_price = df["Final Price"].isna() | (df["Final Price"] <= 0) | (df["Final Price"] > max_budget)
    df = df[record_drop("Over budget or missing price", bad_price)]

    # Guard 4: Optional Hard Brand Filter (otherwise 100% neutral)
    if pref_set:
        brand_mismatch = ~df["Brand"].str.lower().isin(pref_set)
        df = df[record_drop("Hard Brand Filter", brand_mismatch)]

    # Guard 5: Screen size bracket
    if screen_bracket != "Any Size":
        bad_screen = df["Screen"].isna() | (df["Screen"] < min_s) | (df["Screen"] > max_s)
        df = df[record_drop("Outside screen size bracket", bad_screen)]

    # Guard 6: Hardware floors (RAM, SSD, eMMC, dGPU)
    bad_ram = df["RAM"].isna() | (df["RAM"] < floor["min_ram"])
    df = df[record_drop(f"RAM < {floor['min_ram']}GB", bad_ram)]

    bad_ssd = df["Storage"].isna() | (df["Storage"] < floor["min_ssd"])
    df = df[record_drop(f"Storage < {floor['min_ssd']}GB", bad_ssd)]

    if use_case != "Everyday / Studying":
        bad_stype = df["Storage type"].str.lower().str.contains("emmc", na=False)
        df = df[record_drop("Slow eMMC storage", bad_stype)]

    if df.empty:
        return pd.DataFrame(), dropped, weights

    gpu_info = df["GPU"].apply(_gpu_score_and_dgpu)
    df["gpu_score"] = [g[0] for g in gpu_info]
    df["has_dgpu"] = [g[1] for g in gpu_info]

    if floor["dgpu"]:
        no_dgpu = ~df["has_dgpu"]
        df = df[record_drop("Missing dedicated GPU", no_dgpu)]

    if df.empty:
        return pd.DataFrame(), dropped, weights

    cpu_info = [_cpu_score_and_efficiency(c, t) for c, t in zip(df["CPU"].tolist(), df["Laptop"].tolist())]
    df["cpu_score"] = [x[0] for x in cpu_info]
    df["cpu_eff"] = [x[1] for x in cpu_info]

    # Deduplicate near-identical SKU variants keeping lowest price
    df["dedupe_key"] = (
        df["Brand"].str.lower() + "|"
        + df["Model"].str.lower() + "|"
        + df["CPU"].str.lower() + "|"
        + df["GPU"].str.lower() + "|"
        + df["RAM"].astype(int).astype(str) + "|"
        + df["Storage"].astype(int).astype(str)
    )
    before_dedupe = len(df)
    df = df.sort_values(by=["Final Price", "Laptop"], ascending=[True, True], kind="mergesort").drop_duplicates(subset=["dedupe_key"], keep="first").copy()
    if before_dedupe > len(df):
        dropped["Duplicate SKU variants"] = before_dedupe - len(df)

    rec_ram = floor["rec_ram"]
    slim_pat = r"\bzenbook\b|\bswift\b|\bxps\b|\bsurface\b|\bgram\b|\byoga\b|\benvy\b|\bspectre\b|\bslim\b|\bthin\b|\baero\b|\bstealth\b|\bthinkpad\s+x1\b|\bomnibook\b"

    hw_scores, bat_scores, bat_sources, port_scores, spec_totals, value_totals, slim_flags = [], [], [], [], [], [], []
    spec_weight_sum = weights["hardware"] + weights["battery"] + weights["portability"]

    for _, r in df.iterrows():
        ram_s = 100.0 if r["RAM"] > rec_ram else (95.0 if r["RAM"] == rec_ram else 78.0)
        ssd_s = 100.0 if r["Storage"] >= 1000 else (85.0 if r["Storage"] >= 512 else 64.0)
        is_oled = "oled" in str(r.get("Display_Details", "")).lower()

        if use_case in ("Gaming", "AutoCAD / Engineering"):
            s_hw = 0.45 * r["gpu_score"] + 0.25 * r["cpu_score"] + 0.20 * ram_s + 0.10 * ssd_s
        elif use_case == "Photo / Video Editing":
            s_hw = 0.28 * r["gpu_score"] + 0.28 * r["cpu_score"] + 0.24 * ram_s + 0.12 * ssd_s + 0.08 * (95.0 if is_oled else 65.0)
        elif use_case == "Coding / Data":
            s_hw = 0.40 * r["cpu_score"] + 0.35 * ram_s + 0.15 * ssd_s + 0.10 * r["gpu_score"]
        else:
            s_hw = 0.42 * r["cpu_score"] + 0.30 * ram_s + 0.20 * ssd_s + 0.08 * (92.0 if (is_oled or r["Touch"] == "Yes") else 68.0)
        s_hw = round(max(0.0, min(100.0, s_hw)), 1)

        is_slim = bool(re.search(slim_pat, f"{r['Model']} {r['Laptop']}", re.I))
        s_bat, b_src = score_battery(
            r.get("db_battery_hrs"), r.get("db_battery_wh"), bool(r["cpu_eff"]), bool(r["has_dgpu"]), is_slim
        )
        s_port = score_portability(
            r.get("weight_lbs"), screen_bracket, is_slim, bool(r["has_dgpu"]), str(r["Touch"]), str(r.get("Display_Details", ""))
        )

        spec_norm = round(
            (weights["hardware"] * s_hw + weights["battery"] * s_bat + weights["portability"] * s_port) / spec_weight_sum,
            1,
        )
        headroom = max(0.0, (max_budget - float(r["Final Price"])) / max(max_budget, 1))
        val_sc = round(min(100.0, spec_norm * 0.74 + headroom * 32.0 + 6.0), 1)

        hw_scores.append(s_hw)
        bat_scores.append(s_bat)
        bat_sources.append(b_src)
        port_scores.append(s_port)
        spec_totals.append(spec_norm)
        value_totals.append(val_sc)
        slim_flags.append(is_slim)

    df["is_slim"] = slim_flags
    df["score_hardware"] = hw_scores
    df["score_battery"] = bat_scores
    df["battery_source"] = bat_sources
    df["battery_hrs"] = df["db_battery_hrs"]
    df["battery_wh"] = df["db_battery_wh"]
    df["score_portability"] = port_scores
    df["score_reviews"] = None
    df["overall_score"] = spec_totals
    df["value_score"] = value_totals
    df["live_price"] = None
    df["live_store"] = None
    df["live_rating"] = None
    df["live_reviews"] = None
    df["live_link"] = ""
    df["live_thumb"] = ""
    df["review_url"] = ""
    df["review_source"] = ""
    df["review_snippet"] = ""

    df = df.sort_values(by=["overall_score", "Final Price", "Laptop"], ascending=[False, True, True], kind="mergesort").reset_index(drop=True)
    return df, dropped, weights


# =============================================================================
# 4. LIVE OFFERS + VERIFIED LAB REVIEWS & BATTERY (SERPAPI) + GEMINI HELPERS
# =============================================================================
def is_trusted_us_retailer(source: str) -> bool:
    """Allow ONLY verified first-party US retailers & official manufacturer stores."""
    s = (source or "").strip().lower()
    if not s:
        return False
    if " - " in s or " via " in s or "marketplace" in s:
        return False
    if any(re.search(p, s) for p in BLOCKED_RENTAL_PATTERNS):
        return False
    if any(k in s for k in ("ebay", "back market", "mercari", "swappa", "poshmark", "alibaba", "temu", "aliexpress")):
        return False
    s_clean = re.sub(r"^www\.", "", s).strip()
    return s_clean in TRUSTED_US_RETAILERS


def is_rental_or_installment_listing(item: Dict[str, Any]) -> bool:
    """Detect rent-to-own, weekly, or monthly installment pricing (e.g. Rent-A-Center $31/wk)."""
    if item.get("installment"):
        return True
    price_str = str(item.get("price", ""))
    if "/" in price_str:
        return True
    check_blob = " ".join([
        str(item.get("source", "")),
        str(item.get("title", "")),
        price_str,
        str(item.get("snippet", "")),
        " ".join(str(e) for e in (item.get("extensions") or [])),
    ]).lower()
    return any(re.search(p, check_blob) for p in BLOCKED_RENTAL_PATTERNS)


def select_best_live_offer(
    items: List[Dict[str, Any]],
    brand: str,
    max_budget: int,
    db_price: float,
) -> Optional[Dict[str, Any]]:
    """
    Deterministic live-offer guard:
      1. Trusted first-party US retailer allowlist ONLY (Walmart, Best Buy, Target, Amazon, Newegg, etc.)
      2. Blocks rent-to-own / weekly / monthly installment listings (e.g., Rent-A-Center $31/wk)
      3. Blocks non-Windows, refurbished/used, accessories, and implausibly low prices (< $250 or < 45% of DB price)
      4. Verifies listing matches the target laptop brand
    """
    min_plausible_price = max(250.0, float(db_price or 0.0) * 0.45)
    brand_l = (brand or "").strip().lower()
    non_laptop_words = (
        "refurbished", "renewed", "used", "open-box", "open box", "pre-owned",
        "charger", "adapter", "sleeve", "case", "backpack", "skin", "sticker",
        "screen protector", "battery replacement",
    )

    best, best_rank = None, -1.0
    for it in items[:25]:
        source = str(it.get("source", "")).strip()
        if not is_trusted_us_retailer(source) or is_rental_or_installment_listing(it):
            continue

        title = str(it.get("title", "")).strip()
        title_l = title.lower()
        if any(re.search(p, title_l) for p in BLOCKED_OS_PATTERNS):
            continue
        if it.get("second_hand_condition") or any(w in title_l for w in non_laptop_words):
            continue
        if brand_l and brand_l not in title_l:
            continue

        price = it.get("extracted_price")
        if price is None:
            continue
        price = float(price)
        if price < min_plausible_price or price > max_budget * 1.15:
            continue

        rating = float(it["rating"]) if it.get("rating") is not None else 0.0
        reviews = int(it["reviews"]) if it.get("reviews") is not None else 0
        rank = (
            (100.0 if reviews >= 5 else 0.0)
            + (rating * 10.0)
            + min(reviews, 500) * 0.05
            + (25.0 if price <= max_budget else -25.0)
        )
        if rank > best_rank:
            best_rank = rank
            snip_blob = f"{title} {it.get('snippet', '')} {' '.join(str(e) for e in (it.get('extensions') or []))}"
            hrs, wh = extract_battery_from_text(snip_blob)
            best = {
                "live_price": price,
                "live_store": source,
                "live_rating": float(it["rating"]) if it.get("rating") is not None else None,
                "live_reviews": int(it["reviews"]) if it.get("reviews") is not None else None,
                "live_link": it.get("product_link") or it.get("link") or "",
                "live_thumb": it.get("thumbnail", ""),
                "shop_bat_hrs": hrs,
                "shop_bat_wh": wh,
            }
    return best


def _fetch_live_offer_http(
    api_key: str,
    search_query: str,
    brand: str,
    max_budget: int,
    db_price: float,
) -> Optional[Dict[str, Any]]:
    """Pure HTTP helper (safe for ThreadPoolExecutor; no Streamlit calls inside)."""
    min_price_param = max(250, int(float(db_price or 500.0) * 0.45))
    resp = requests.get(
        "https://serpapi.com/search.json",
        params={
            "engine": "google_shopping",
            "q": search_query,
            "gl": "us",
            "hl": "en",
            "min_price": min_price_param,
            "max_price": int(max_budget * 1.15),
            "api_key": api_key,
        },
        timeout=12,
    )
    resp.raise_for_status()
    items = resp.json().get("shopping_results", [])
    return select_best_live_offer(items, brand=brand, max_budget=max_budget, db_price=db_price)


def match_verified_review_result(organic_results: List[Dict[str, Any]], brand: str, model: str) -> Optional[Dict[str, Any]]:
    """Only return a link when a real LaptopMedia or Notebookcheck review page exists for this brand + model."""
    brand_l = brand.lower()
    stop = {brand_l, "laptop", "notebook", "gaming", "intel", "amd", "core", "ryzen", "ssd", "ram", "gb", "tb", "inch", "windows", "pro", "plus", "oled", "rtx"}
    clean_model = re.sub(r"\([^)]*\)", " ", model.lower())
    tokens = [t for t in re.sub(r"[^a-z0-9\s\-]", " ", clean_model).split() if len(t) >= 2 and t not in stop][:3]

    best_match, best_prio = None, -1
    for res in organic_results[:8]:
        link = str(res.get("link", "")).strip()
        title = str(res.get("title", "")).strip()
        snippet = str(res.get("snippet", "")).strip()
        link_l = link.lower()
        blob = f"{title} {link}".lower()

        if "laptopmedia.com/review/" in link_l and "/page/" not in link_l:
            src, prio = "LaptopMedia", 20
        elif "notebookcheck.net/" in link_l and "review" in link_l:
            src, prio = "Notebookcheck", 10
        else:
            continue

        if brand_l not in blob:
            continue
        if tokens and not any(tok in blob for tok in tokens):
            continue

        hrs, wh = extract_battery_from_text(f"{title} {snippet}")
        if hrs is not None or wh is not None:
            prio += 5
        if prio > best_prio:
            best_prio = prio
            best_match = {"review_url": link, "review_source": src, "review_snippet": snippet, "bat_hrs": hrs, "bat_wh": wh}
    return best_match


def _fetch_verified_review_http(api_key: str, brand: str, model: str) -> Optional[Dict[str, Any]]:
    """Pure HTTP helper (safe for ThreadPoolExecutor; no Streamlit calls inside)."""
    clean_model = re.sub(r"\([^)]*\)", "", model).strip()
    q = f'"{brand}" "{clean_model}" review battery life (site:laptopmedia.com/review/ OR site:notebookcheck.net)'
    resp = requests.get(
        "https://serpapi.com/search.json",
        params={"engine": "google", "q": q, "gl": "us", "hl": "en", "num": 8, "api_key": api_key},
        timeout=12,
    )
    resp.raise_for_status()
    return match_verified_review_result(resp.json().get("organic_results", []), brand, clean_model)


def enrich_shortlist(
    df_top: pd.DataFrame,
    max_budget: int,
    weights: Dict[str, float],
    fetch_live_offers: bool = True,
    fetch_lab_reviews: bool = True,
    offer_cache: Optional[Dict[Any, Any]] = None,
    review_cache: Optional[Dict[Any, Any]] = None,
) -> pd.DataFrame:
    """
    Enrich ONLY the selected shortlist (`df_top`, length 3 or 5) in parallel using ThreadPoolExecutor.
    Re-scores strictly inside `df_top` so unenriched laptops never leapfrog verified finalists.
    """
    df = df_top.copy().reset_index(drop=True)
    if df.empty:
        return df

    api_key = get_secret("SERPAPI_API_KEY")
    if offer_cache is None:
        offer_cache = {}
    if review_cache is None:
        review_cache = {}

    offer_keys: Dict[int, Tuple[Any, ...]] = {}
    review_keys: Dict[int, Tuple[str, str]] = {}
    offer_tasks: Dict[int, Tuple[str, str, int, float]] = {}
    review_tasks: Dict[int, Tuple[str, str]] = {}

    for i in range(len(df)):
        r = df.iloc[i]
        brand = str(r["Brand"])
        model = str(r["Model"])
        db_price = float(r["Final Price"])

        if fetch_live_offers and api_key:
            clean_model = re.sub(r"\([^)]*\)", "", model).strip()
            gpu_part = f" {r['GPU']}" if (r["GPU"] and r["has_dgpu"]) else ""
            q = f"{brand} {clean_model} {r['CPU']}{gpu_part} laptop".strip()
            okey = (q, brand.lower(), int(max_budget), round(db_price, 2))
            offer_keys[i] = okey
            if okey not in offer_cache:
                offer_tasks[i] = (q, brand, int(max_budget), db_price)

        if fetch_lab_reviews and api_key:
            rkey = (brand.lower(), model.lower())
            review_keys[i] = rkey
            if rkey not in review_cache:
                review_tasks[i] = (brand, model)

    if api_key and (offer_tasks or review_tasks):
        max_workers = min(8, len(offer_tasks) + len(review_tasks))
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            f_offers = {i: pool.submit(_fetch_live_offer_http, api_key, *args) for i, args in offer_tasks.items()}
            f_reviews = {i: pool.submit(_fetch_verified_review_http, api_key, *args) for i, args in review_tasks.items()}
            for i, fut in f_offers.items():
                try:
                    offer_cache[offer_keys[i]] = fut.result()
                except Exception:
                    offer_cache[offer_keys[i]] = None
            for i, fut in f_reviews.items():
                try:
                    review_cache[review_keys[i]] = fut.result()
                except Exception:
                    review_cache[review_keys[i]] = None

    spec_weight_sum = weights["hardware"] + weights["battery"] + weights["portability"]

    for i in range(len(df)):
        r = df.iloc[i]
        bat_hrs = r["battery_hrs"] if pd.notna(r["battery_hrs"]) else None
        bat_wh = r["battery_wh"] if pd.notna(r["battery_wh"]) else None
        bat_src = str(r["battery_source"])

        if fetch_live_offers and i in offer_keys:
            offer = offer_cache.get(offer_keys[i])
            if offer:
                df.at[i, "live_price"] = offer["live_price"]
                df.at[i, "live_store"] = offer["live_store"]
                df.at[i, "live_rating"] = offer["live_rating"]
                df.at[i, "live_reviews"] = offer["live_reviews"]
                df.at[i, "live_link"] = offer["live_link"]
                df.at[i, "live_thumb"] = offer["live_thumb"]
                if bat_hrs is None and offer.get("shop_bat_hrs") is not None:
                    bat_hrs = offer["shop_bat_hrs"]
                    bat_src = f"Retailer ({offer['live_store']})"
                if bat_wh is None and offer.get("shop_bat_wh") is not None:
                    bat_wh = offer["shop_bat_wh"]
                    if bat_hrs is None:
                        bat_src = f"Retailer ({offer['live_store']})"

        if fetch_lab_reviews and i in review_keys:
            rev = review_cache.get(review_keys[i])
            if rev:
                df.at[i, "review_url"] = rev["review_url"]
                df.at[i, "review_source"] = rev["review_source"]
                df.at[i, "review_snippet"] = rev["review_snippet"]
                if bat_hrs is None and rev.get("bat_hrs") is not None:
                    bat_hrs = rev["bat_hrs"]
                    bat_src = f"{rev['review_source']} Lab Review"
                if bat_wh is None and rev.get("bat_wh") is not None:
                    bat_wh = rev["bat_wh"]
                    if bat_hrs is None:
                        bat_src = f"{rev['review_source']} Lab Review"

        s_bat, calc_tag = score_battery(bat_hrs, bat_wh, bool(r["cpu_eff"]), bool(r["has_dgpu"]), bool(r["is_slim"]))
        df.at[i, "battery_hrs"] = bat_hrs
        df.at[i, "battery_wh"] = bat_wh
        df.at[i, "score_battery"] = s_bat
        df.at[i, "battery_source"] = bat_src if (bat_hrs is not None or bat_wh is not None) else calc_tag

        rev_sc = compute_bayesian_review_score(
            df.at[i, "live_rating"] if pd.notna(df.at[i, "live_rating"]) else None,
            int(df.at[i, "live_reviews"]) if pd.notna(df.at[i, "live_reviews"]) else None,
        )
        if rev_sc is not None:
            df.at[i, "score_reviews"] = rev_sc
            overall = round(
                weights["reviews"] * rev_sc
                + weights["hardware"] * float(r["score_hardware"])
                + weights["battery"] * s_bat
                + weights["portability"] * float(r["score_portability"]),
                1,
            )
        else:
            overall = round(
                (weights["hardware"] * float(r["score_hardware"]) + weights["battery"] * s_bat + weights["portability"] * float(r["score_portability"])) / spec_weight_sum,
                1,
            )

        df.at[i, "overall_score"] = overall
        eff_price = float(df.at[i, "live_price"]) if pd.notna(df.at[i, "live_price"]) else float(r["Final Price"])
        headroom = max(0.0, (max_budget - eff_price) / max(max_budget, 1))
        df.at[i, "value_score"] = round(min(100.0, overall * 0.74 + headroom * 32.0 + 6.0), 1)

    return df.sort_values(
        by=["overall_score", "Final Price", "Laptop"],
        ascending=[False, True, True],
        kind="mergesort",
    ).reset_index(drop=True)


def gemini_parse_message(message: str, available_brands: List[str]) -> Dict[str, Any]:
    inj = check_prompt_injection(message)
    if inj:
        raise ValueError(inj)
    api_key = get_secret("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY in .env or Streamlit Secrets.")
    from google import genai
    from google.genai import types

    schema = {
        "type": "OBJECT",
        "properties": {
            "max_budget": {"type": "INTEGER"},
            "use_case": {"type": "STRING", "enum": USE_CASES},
            "screen_bracket": {"type": "STRING", "enum": list(SCREEN_BRACKETS.keys())},
            "battery_priority": {"type": "STRING", "enum": BATTERY_PRIORITIES},
            "preferred_brands": {"type": "ARRAY", "items": {"type": "STRING"}},
        },
        "required": ["max_budget", "use_case", "screen_bracket", "battery_priority", "preferred_brands"],
    }
    prompt = (
        "Extract Windows laptop requirements from this message.\n"
        f"- Only include preferred_brands from {available_brands} if explicitly named; else [].\n"
        "- Default budget to 1100 if not mentioned.\n\n"
        f"Message:\n{message}"
    )
    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema, temperature=0.1),
    )
    parsed = json.loads(resp.text)
    valid_map = {b.lower(): b for b in available_brands}
    return {
        "max_budget": max(300, min(4800, int(parsed.get("max_budget", 1100)))),
        "use_case": parsed["use_case"] if parsed.get("use_case") in USE_CASES else USE_CASES[0],
        "screen_bracket": parsed["screen_bracket"] if parsed.get("screen_bracket") in SCREEN_BRACKETS else "Any Size",
        "battery_priority": parsed["battery_priority"] if parsed.get("battery_priority") in BATTERY_PRIORITIES else BATTERY_PRIORITIES[1],
        "preferred_brands": [valid_map[b.lower()] for b in parsed.get("preferred_brands", []) if isinstance(b, str) and b.lower() in valid_map],
    }


@st.cache_data(ttl=1800, show_spinner=False)
def _cached_gemini_explain(payload_json: str, use_case: str, max_budget: int) -> Dict[str, Dict[str, str]]:
    """Cached deterministic Gemini call (temperature=0.0) so identical searches return identical text."""
    api_key = get_secret("GEMINI_API_KEY")
    if not api_key:
        return {}
    from google import genai
    from google.genai import types

    schema = {
        "type": "OBJECT",
        "properties": {
            "items": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "laptop": {"type": "STRING"},
                        "why_fits": {"type": "STRING"},
                        "watch_out": {"type": "STRING"},
                    },
                    "required": ["laptop", "why_fits", "watch_out"],
                },
            }
        },
        "required": ["items"],
    }
    prompt = (
        f"You are helping a friend pick a Windows laptop for {use_case} under ${max_budget}.\n"
        "For each laptop below, write:\n"
        "- why_fits: 1-2 short plain-English sentences referencing ONLY the verified specs, weight, battery, price, and ratings given.\n"
        "- watch_out: 1 short sentence flagging honest caveats (unverified battery hours, ARM Snapdragon app compatibility if applicable, "
        "checking live US store stock/pricing, or missing lab review). Never invent specs.\n\n"
        f"{payload_json}"
    )
    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema, temperature=0.0),
    )
    return {item["laptop"]: {"why_fits": item["why_fits"], "watch_out": item["watch_out"]} for item in json.loads(resp.text).get("items", [])}


def gemini_explain_top_picks(top_rows: List[Dict[str, Any]], use_case: str, max_budget: int) -> Dict[str, Dict[str, str]]:
    if not top_rows or not get_secret("GEMINI_API_KEY"):
        return {}
    payload = [
        {
            "laptop": r["Laptop"], "brand": r["Brand"], "cpu": r["CPU"], "gpu": r["GPU"] or "Integrated",
            "ram_gb": int(r["RAM"]), "storage_gb": int(r["Storage"]),
            "screen_in": float(r["Screen"]) if pd.notna(r["Screen"]) else "Unknown",
            "display": r.get("Display_Details", ""),
            "weight_lbs": float(r["weight_lbs"]) if pd.notna(r["weight_lbs"]) else "Unverified",
            "battery_hours": float(r["battery_hrs"]) if pd.notna(r["battery_hrs"]) else "Unverified",
            "battery_wh": float(r["battery_wh"]) if pd.notna(r["battery_wh"]) else "Unverified",
            "db_price_usd": float(r["Final Price"]),
            "db_store": r.get("DB_Store", ""),
            "live_price_usd": float(r["live_price"]) if pd.notna(r["live_price"]) else "Not checked",
            "live_store": r["live_store"] or "None",
            "live_rating": float(r["live_rating"]) if pd.notna(r["live_rating"]) else "Not checked",
            "live_reviews": int(r["live_reviews"]) if pd.notna(r["live_reviews"]) else 0,
            "verified_lab_review": r["review_source"] or "None found",
            "overall_score": float(r["overall_score"]), "value_score": float(r["value_score"]),
        }
        for r in top_rows
    ]
    return _cached_gemini_explain(json.dumps(payload, sort_keys=True), use_case, max_budget)


# =============================================================================
# 5. RAZER-INSPIRED HOT TURQUOISE (#26FFE9) THEME & STREAMLIT UI
# =============================================================================
ACCENT = "#26FFE9"

CUSTOM_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Titillium+Web:wght@600;700;900&display=swap');

:root {
    --rz-accent: #26FFE9;
    --rz-accent-dim: rgba(38, 255, 233, 0.12);
    --rz-accent-glow: rgba(38, 255, 233, 0.35);
    --rz-bg: #000000;
    --rz-sidebar: #09090B;
    --rz-panel: #111114;
    --rz-panel-2: #17171C;
    --rz-border: #24242B;
    --rz-text: #F4F4F6;
    --rz-muted: #9A9AA6;
}

/* Global Dark Canvas */
html, body, [data-testid="stAppViewContainer"], .stApp {
    background-color: var(--rz-bg) !important;
    color: var(--rz-text) !important;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
}

[data-testid="stHeader"] {
    background: rgba(0, 0, 0, 0.85) !important;
    backdrop-filter: blur(10px);
    border-bottom: 1px solid #1A1A20;
}

footer { visibility: hidden; }

.block-container {
    padding-top: 2.2rem !important;
    padding-bottom: 3rem !important;
    max-width: 1280px !important;
}

/* Sidebar */
section[data-testid="stSidebar"] {
    background-color: var(--rz-sidebar) !important;
    border-right: 1px solid #1E1E24 !important;
}
section[data-testid="stSidebar"] * {
    color: var(--rz-text);
}
.rz-sidebar-brand {
    font-family: 'Titillium Web', sans-serif;
    font-weight: 700;
    font-size: 1.05rem;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: #FFFFFF;
    padding-bottom: 0.65rem;
    margin-bottom: 0.85rem;
    border-bottom: 2px solid var(--rz-accent);
}
.rz-sidebar-brand span {
    color: var(--rz-accent);
}
.rz-sidebar-card {
    background: #111114;
    border: 1px solid #222228;
    border-left: 2px solid var(--rz-accent);
    border-radius: 3px;
    padding: 0.75rem 0.85rem;
    font-size: 0.8rem;
    color: var(--rz-muted);
    line-height: 1.5;
}
.rz-sidebar-card strong {
    color: #FFFFFF;
}

/* Typography */
h1, h2, h3, h4 {
    font-family: 'Titillium Web', sans-serif !important;
    letter-spacing: 0.03em;
    color: #FFFFFF !important;
}

/* Top Hero Banner (Razer Precision Style) */
.rz-hero {
    background:
        radial-gradient(620px circle at 92% -10%, rgba(38, 255, 233, 0.16), transparent 60%),
        linear-gradient(180deg, #111115 0%, #0A0A0D 100%);
    border: 1px solid var(--rz-border);
    border-top: 2px solid var(--rz-accent);
    border-radius: 4px;
    padding: 1.6rem 1.85rem 1.45rem 1.85rem;
    margin-bottom: 1.25rem;
}
.rz-eyebrow {
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.74rem;
    font-weight: 700;
    letter-spacing: 0.2em;
    text-transform: uppercase;
    color: var(--rz-accent);
    margin-bottom: 0.35rem;
}
.rz-hero-title {
    font-family: 'Titillium Web', sans-serif;
    font-size: 2.15rem;
    font-weight: 900;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: #FFFFFF;
    line-height: 1.1;
    margin: 0 0 0.5rem 0;
}
.rz-hero-title span {
    color: var(--rz-accent);
}
.rz-hero-sub {
    color: #B4B4C0;
    font-size: 0.94rem;
    line-height: 1.5;
    max-width: 820px;
    margin: 0 0 1rem 0;
}
.rz-pill-row {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
}
.rz-pill {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.11em;
    text-transform: uppercase;
    padding: 0.28rem 0.65rem;
    background: rgba(38, 255, 233, 0.07);
    border: 1px solid rgba(38, 255, 233, 0.32);
    border-radius: 2px;
    color: var(--rz-accent);
}
.rz-pill-neutral {
    background: #17171C;
    border: 1px solid #2A2A33;
    color: #D4D4DC;
}

/* Section Label */
.rz-sec-label {
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.78rem;
    font-weight: 700;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    color: var(--rz-accent);
    margin: 0 0 0.75rem 0;
    display: flex;
    align-items: center;
    gap: 0.55rem;
}
.rz-sec-label::after {
    content: "";
    flex: 1;
    height: 1px;
    background: linear-gradient(90deg, rgba(38, 255, 233, 0.35), transparent);
}

/* Bordered Streamlit Containers (Filter Deck & Hardware Cards) */
[data-testid="stVerticalBlockBorderWrapper"] {
    background-color: var(--rz-panel) !important;
    border: 1px solid var(--rz-border) !important;
    border-radius: 4px !important;
    transition: border-color 0.2s ease, box-shadow 0.2s ease;
}
[data-testid="stVerticalBlockBorderWrapper"]:hover {
    border-color: rgba(38, 255, 233, 0.55) !important;
    box-shadow: 0 0 24px rgba(38, 255, 233, 0.08) !important;
}

/* Inputs, Selectboxes, Textareas, Multiselect */
[data-testid="stWidgetLabel"] p,
[data-testid="stWidgetLabel"] label {
    font-family: 'Titillium Web', sans-serif !important;
    font-size: 0.82rem !important;
    font-weight: 700 !important;
    letter-spacing: 0.08em !important;
    text-transform: uppercase !important;
    color: #C8C8D2 !important;
}

input, textarea,
div[data-baseweb="select"] > div,
div[data-baseweb="input"] > div,
div[data-baseweb="base-input"] {
    background-color: #0B0B0E !important;
    color: #FFFFFF !important;
    border-color: #292933 !important;
    border-radius: 3px !important;
}
div[data-baseweb="select"] > div:focus-within,
div[data-baseweb="input"] > div:focus-within,
textarea:focus {
    border-color: var(--rz-accent) !important;
    box-shadow: 0 0 0 1px var(--rz-accent) !important;
}

/* Multiselect Tags */
span[data-baseweb="tag"] {
    background-color: rgba(38, 255, 233, 0.14) !important;
    border: 1px solid rgba(38, 255, 233, 0.45) !important;
    color: var(--rz-accent) !important;
    border-radius: 2px !important;
}

/* Segmented Control (Quick Budget Pills) */
button[kind="segmented_control"],
button[kind="segmented_controlActive"] {
    border-radius: 2px !important;
    font-family: 'Titillium Web', sans-serif !important;
    font-weight: 700 !important;
    letter-spacing: 0.04em !important;
}
button[kind="segmented_control"] {
    background-color: #0B0B0E !important;
    color: #B8B8C4 !important;
    border: 1px solid #262630 !important;
}
button[kind="segmented_control"]:hover {
    border-color: var(--rz-accent) !important;
    color: var(--rz-accent) !important;
}
button[kind="segmented_controlActive"] {
    background-color: var(--rz-accent) !important;
    color: #000000 !important;
    border: 1px solid var(--rz-accent) !important;
}

/* Primary CTA Button (Razer Hot Turquoise) */
button[kind="primary"],
div[data-testid="stButton"] > button[kind="primary"] {
    background-color: var(--rz-accent) !important;
    color: #000000 !important;
    border: 1px solid var(--rz-accent) !important;
    border-radius: 3px !important;
    font-family: 'Titillium Web', sans-serif !important;
    font-weight: 900 !important;
    font-size: 0.98rem !important;
    letter-spacing: 0.12em !important;
    text-transform: uppercase !important;
    padding: 0.65rem 1.25rem !important;
    transition: all 0.18s ease !important;
}
button[kind="primary"] p,
button[kind="primary"] span {
    color: #000000 !important;
    font-weight: 900 !important;
}
button[kind="primary"]:hover {
    background-color: #54FFF0 !important;
    box-shadow: 0 0 22px rgba(38, 255, 233, 0.45) !important;
    transform: translateY(-1px);
}

/* Secondary & Link Buttons */
button[kind="secondary"],
a[data-testid="stBaseLinkButton-secondary"],
a[data-testid="stBaseLinkButton-primary"] {
    background-color: #16161B !important;
    color: #FFFFFF !important;
    border: 1px solid #2D2D37 !important;
    border-radius: 3px !important;
    font-family: 'Titillium Web', sans-serif !important;
    font-weight: 700 !important;
    letter-spacing: 0.08em !important;
    text-transform: uppercase !important;
    font-size: 0.82rem !important;
    transition: all 0.18s ease !important;
}
button[kind="secondary"]:hover,
a[data-testid="stBaseLinkButton-secondary"]:hover,
a[data-testid="stBaseLinkButton-primary"]:hover {
    border-color: var(--rz-accent) !important;
    color: var(--rz-accent) !important;
    background-color: rgba(38, 255, 233, 0.08) !important;
    box-shadow: 0 0 14px rgba(38, 255, 233, 0.18) !important;
}
a[data-testid="stBaseLinkButton-primary"] {
    background-color: rgba(38, 255, 233, 0.12) !important;
    border-color: rgba(38, 255, 233, 0.65) !important;
    color: var(--rz-accent) !important;
}
a[data-testid="stBaseLinkButton-primary"] p {
    color: var(--rz-accent) !important;
}

/* Expanders */
details[data-testid="stExpander"] {
    background-color: #0E0E12 !important;
    border: 1px solid #22222A !important;
    border-radius: 4px !important;
}
details[data-testid="stExpander"] summary {
    font-family: 'Titillium Web', sans-serif !important;
    font-weight: 700 !important;
    letter-spacing: 0.06em !important;
    text-transform: uppercase !important;
    color: #E4E4EC !important;
}
details[data-testid="stExpander"] summary:hover {
    color: var(--rz-accent) !important;
}

/* Hardware Result Card Elements */
.rz-rank-row {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.55rem;
    margin-bottom: 0.35rem;
}
.rz-rank-badge {
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.72rem;
    font-weight: 900;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    padding: 0.18rem 0.55rem;
    border-radius: 2px;
    background: #1C1C23;
    color: #E4E4EC;
    border: 1px solid #30303B;
}
.rz-rank-badge.top1 {
    background: var(--rz-accent);
    color: #000000;
    border-color: var(--rz-accent);
}
.rz-brand-tag {
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--rz-muted);
}
.rz-card-title {
    font-family: 'Titillium Web', sans-serif;
    font-size: 1.38rem;
    font-weight: 700;
    color: #FFFFFF;
    margin: 0.1rem 0 0.15rem 0;
    line-height: 1.2;
}
.rz-card-sub {
    font-size: 0.8rem;
    color: #888896;
    margin-bottom: 0.7rem;
}
.rz-price-bar {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 0.65rem;
    padding: 0.55rem 0.8rem;
    background: #0A0A0D;
    border: 1px solid #1F1F27;
    border-radius: 3px;
    margin-bottom: 0.7rem;
}
.rz-price-main {
    font-family: 'Titillium Web', sans-serif;
    font-size: 1.35rem;
    font-weight: 900;
    color: var(--rz-accent);
    letter-spacing: 0.02em;
}
.rz-store-pill {
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.74rem;
    font-weight: 700;
    letter-spacing: 0.09em;
    text-transform: uppercase;
    padding: 0.15rem 0.5rem;
    background: #1A1A22;
    border: 1px solid #2E2E3A;
    color: #FFFFFF;
    border-radius: 2px;
}
.rz-price-meta {
    font-size: 0.82rem;
    color: #A6A6B2;
}
.rz-rating {
    font-size: 0.84rem;
    font-weight: 600;
    color: #FFFFFF;
}
.rz-rating span {
    color: var(--rz-accent);
}

/* Spec Chips Grid */
.rz-specs-grid {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
    margin-bottom: 0.75rem;
}
.rz-chip {
    font-size: 0.76rem;
    color: #DCDCE4;
    background: #17171D;
    border: 1px solid #272732;
    border-radius: 2px;
    padding: 0.22rem 0.55rem;
}
.rz-chip strong {
    color: #8E8E9E;
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.68rem;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    margin-right: 0.25rem;
}
.rz-chip.verified {
    border-color: rgba(38, 255, 233, 0.38);
    background: rgba(38, 255, 233, 0.06);
}
.rz-chip.verified strong {
    color: var(--rz-accent);
}

/* Grounded Gemini Callouts */
.rz-callout-fit {
    background: rgba(38, 255, 233, 0.06);
    border: 1px solid rgba(38, 255, 233, 0.22);
    border-left: 3px solid var(--rz-accent);
    border-radius: 3px;
    padding: 0.55rem 0.75rem;
    font-size: 0.84rem;
    color: #E6FBF8;
    margin-bottom: 0.45rem;
    line-height: 1.45;
}
.rz-callout-fit strong {
    font-family: 'Titillium Web', sans-serif;
    letter-spacing: 0.07em;
    text-transform: uppercase;
    font-size: 0.76rem;
    color: var(--rz-accent);
    margin-right: 0.3rem;
}
.rz-callout-warn {
    background: rgba(245, 183, 49, 0.06);
    border: 1px solid rgba(245, 183, 49, 0.22);
    border-left: 3px solid #F5B731;
    border-radius: 3px;
    padding: 0.5rem 0.75rem;
    font-size: 0.82rem;
    color: #EFE5CE;
    margin-bottom: 0.65rem;
    line-height: 1.45;
}
.rz-callout-warn strong {
    font-family: 'Titillium Web', sans-serif;
    letter-spacing: 0.07em;
    text-transform: uppercase;
    font-size: 0.75rem;
    color: #F5B731;
    margin-right: 0.3rem;
}

/* Product Image Stage */
.rz-img-stage {
    background: #FFFFFF;
    border: 1px solid #2A2A34;
    border-radius: 4px;
    padding: 0.65rem;
    display: flex;
    align-items: center;
    justify-content: center;
    min-height: 155px;
    overflow: hidden;
}
.rz-img-stage img {
    max-width: 100%;
    max-height: 160px;
    object-fit: contain;
}
.rz-img-placeholder {
    background: radial-gradient(circle at 50% 0%, rgba(38, 255, 233, 0.14), #0B0B0F 72%);
    border: 1px solid #24242E;
    border-radius: 4px;
    padding: 1.4rem 0.8rem;
    text-align: center;
    min-height: 155px;
    display: flex;
    flex-direction: column;
    justify-content: center;
    align-items: center;
}
.rz-img-placeholder .ph-brand {
    font-family: 'Titillium Web', sans-serif;
    font-size: 1.15rem;
    font-weight: 900;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: var(--rz-accent);
}
.rz-img-placeholder .ph-model {
    font-size: 0.8rem;
    color: #C4C4D0;
    margin-top: 0.35rem;
}

/* Right-Side Telemetry Score Panel */
.rz-score-panel {
    background: #0A0A0D;
    border: 1px solid #202028;
    border-radius: 4px;
    padding: 0.85rem 0.9rem;
}
.rz-score-top {
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    padding-bottom: 0.65rem;
    margin-bottom: 0.7rem;
    border-bottom: 1px solid #1E1E26;
}
.rz-score-box-lbl {
    font-family: 'Titillium Web', sans-serif;
    font-size: 0.68rem;
    font-weight: 700;
    letter-spacing: 0.13em;
    text-transform: uppercase;
    color: #8E8E9C;
}
.rz-score-big {
    font-family: 'Titillium Web', sans-serif;
    font-size: 2.05rem;
    font-weight: 900;
    line-height: 1;
    color: var(--rz-accent);
}
.rz-score-val {
    font-family: 'Titillium Web', sans-serif;
    font-size: 1.35rem;
    font-weight: 700;
    line-height: 1;
    color: #FFFFFF;
}
.rz-bar-row {
    margin-bottom: 0.52rem;
}
.rz-bar-row:last-child {
    margin-bottom: 0;
}
.rz-bar-head {
    display: flex;
    justify-content: space-between;
    font-size: 0.74rem;
    color: #B4B4C2;
    margin-bottom: 0.22rem;
}
.rz-bar-head strong {
    color: #FFFFFF;
    font-family: 'Titillium Web', sans-serif;
}
.rz-bar-track {
    width: 100%;
    height: 5px;
    background: #1C1C24;
    border-radius: 1px;
    overflow: hidden;
}
.rz-bar-fill {
    height: 100%;
    background: linear-gradient(90deg, #12B8A6 0%, #26FFE9 100%);
    box-shadow: 0 0 8px rgba(38, 255, 233, 0.45);
}
.rz-bar-fill.muted {
    background: #3A3A46;
    box-shadow: none;
}

/* Results Header Bar */
.rz-res-title {
    font-family: 'Titillium Web', sans-serif;
    font-size: 1.35rem;
    font-weight: 800;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    color: #FFFFFF;
    margin: 0;
}
.rz-res-meta {
    font-size: 0.82rem;
    color: #9A9AA8;
    margin-top: 0.2rem;
}
.rz-floor-note {
    font-size: 0.78rem;
    color: #9A9AA8;
    margin-top: -0.35rem;
    margin-bottom: 0.65rem;
}
.rz-floor-note span {
    color: var(--rz-accent);
    font-weight: 600;
}
.rz-subtle-note {
    font-size: 0.76rem;
    color: #7D7D8C;
    margin-top: 0.35rem;
}

/* Horizontal Rule */
hr {
    border-color: #1F1F28 !important;
}
</style>
"""


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _display_name(brand: str, model: str) -> str:
    b, m = str(brand).strip(), str(model).strip()
    return m if m.lower().startswith(b.lower() + " ") or m.lower() == b.lower() else f"{b} {m}".strip()


def _render_telemetry_panel(row: pd.Series, w: Dict[str, float]) -> str:
    overall = f"{float(row['overall_score']):.0f}"
    val_sc = f"{float(row['value_score']):.0f}"

    bars = []
    if pd.notna(row["score_reviews"]):
        rv = float(row["score_reviews"])
        bars.append((f"Live Reviews ({int(round(w['reviews'] * 100))}%)", rv, f"{rv:.0f}/100", False))
    else:
        bars.append(("Live Reviews", 0.0, "N/A", True))

    bat_lbl = "Battery Verified" if (pd.notna(row["battery_hrs"]) or pd.notna(row["battery_wh"])) else "Battery Est."
    for lbl, col_k, wk in [
        ("Hardware Fit", "score_hardware", w["hardware"]),
        (bat_lbl, "score_battery", w["battery"]),
        ("Portability", "score_portability", w["portability"]),
    ]:
        sc = float(row[col_k])
        bars.append((f"{lbl} ({int(round(wk * 100))}%)", sc, f"{sc:.0f}/100", False))

    bar_html = []
    for label, pct, val_txt, is_muted in bars:
        clamped = max(0.0, min(100.0, pct))
        fill_cls = "rz-bar-fill muted" if is_muted else "rz-bar-fill"
        bar_html.append(
            f'<div class="rz-bar-row">'
            f'<div class="rz-bar-head"><span>{_esc(label)}</span><strong>{_esc(val_txt)}</strong></div>'
            f'<div class="rz-bar-track"><div class="{fill_cls}" style="width:{clamped:.1f}%;"></div></div>'
            f'</div>'
        )

    return (
        f'<div class="rz-score-panel">'
        f'<div class="rz-score-top">'
        f'<div><div class="rz-score-box-lbl">Overall Score</div><div class="rz-score-big">{overall}</div></div>'
        f'<div style="text-align:right;"><div class="rz-score-box-lbl">Value Index</div><div class="rz-score-val">{val_sc}</div></div>'
        f'</div>'
        f'{"".join(bar_html)}'
        f'</div>'
    )


def _render_spec_chips(row: pd.Series) -> str:
    gpu_txt = row["GPU"] if row["GPU"] else "Integrated"
    scr_txt = f'{row["Screen"]}"' if pd.notna(row["Screen"]) else "N/A"
    disp_extra = f" {row['Display_Details']}" if row.get("Display_Details") else ""
    wt_txt = f'{row["weight_lbs"]:.2f} lbs' if pd.notna(row["weight_lbs"]) else "Unverified"

    bat_parts = []
    if pd.notna(row["battery_hrs"]):
        bat_parts.append(f"{row['battery_hrs']:.1f} hrs")
    if pd.notna(row["battery_wh"]):
        bat_parts.append(f"{row['battery_wh']:.0f} Wh")
    bat_verified = bool(bat_parts)
    bat_txt = " / ".join(bat_parts) if bat_parts else "Est. proxy"

    chips = [
        ("CPU", row["CPU"], False),
        ("GPU", gpu_txt, False),
        ("RAM", f"{int(row['RAM'])}GB", False),
        ("SSD", f"{int(row['Storage'])}GB {row['Storage type']}", False),
        ("DISPLAY", f"{scr_txt}{disp_extra}", False),
        ("WEIGHT", wt_txt, pd.notna(row["weight_lbs"])),
        ("BATTERY", bat_txt, bat_verified),
    ]
    parts = [
        f'<span class="rz-chip{" verified" if v else ""}"><strong>{_esc(k)}</strong>{_esc(val)}</span>'
        for k, val, v in chips
    ]
    return f'<div class="rz-specs-grid">{"".join(parts)}</div>'


def _on_preset_change() -> None:
    preset = st.session_state.get("w_preset")
    if preset and preset != "Custom" and preset in BUDGET_PRESETS:
        st.session_state["w_budget"] = int(BUDGET_PRESETS[preset])


def main() -> None:
    st.set_page_config(
        page_title="WinLaptop Finder",
        page_icon="⚡",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)

    try:
        df_db = load_laptop_database()
    except Exception as e:
        st.error(str(e))
        return

    brand_counts = df_db[df_db["Brand"] != "Apple"]["Brand"].value_counts()
    available_brands = [b for b, cnt in brand_counts.items() if cnt >= 1]
    screen_keys = list(SCREEN_BRACKETS.keys())

    has_serp = bool(get_secret("SERPAPI_API_KEY"))
    has_gem = bool(get_secret("GEMINI_API_KEY"))
    init_defaults = {
        "w_kill": False,
        "w_verify_live": has_serp,
        "w_verify_reviews": has_serp,
        "w_top_k": 3,
        "w_use_gemini": has_gem,
        "w_include_refurb": False,
        "w_raw_msg": "",
        "w_preset": "Custom",
        "w_budget": 1100,
        "w_use_case": USE_CASES[0],
        "w_screen": screen_keys[0],
        "w_battery": BATTERY_PRIORITIES[0],
        "w_brands": [],
        "w_rank_by": "Highest Rated",
        "results": None,
        "show_more": False,
        "run_count": 0,
        "serp_offer_cache": {},
        "serp_review_cache": {},
    }
    for k, v in init_defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

    st.session_state["w_brands"] = [b for b in st.session_state["w_brands"] if b in available_brands]

    # --- SIDEBAR CONTROL DECK ---
    with st.sidebar:
        st.markdown('<div class="rz-sidebar-brand">CONTROL <span>//</span> DECK</div>', unsafe_allow_html=True)
        kill_switch = st.toggle("Kill Switch (Pause App)", key="w_kill")
        verify_live = st.toggle(
            "Live US Prices & Ratings (SerpApi)",
            key="w_verify_live",
            help="Strict allowlist: Walmart, Best Buy, Target, Amazon, Newegg, Micro Center, Costco, B&H, Staples & official brand stores. Blocks Rent-A-Center, 3rd-party sellers & weekly/lease pricing.",
        )
        verify_reviews = st.toggle("Verified Lab Reviews (SerpApi)", key="w_verify_reviews")
        live_k = st.radio(
            "Top Picks to Show & Check",
            options=[3, 5],
            horizontal=True,
            key="w_top_k",
            help="Choose how many top laptop cards to display, verify live via SerpApi, and summarize with Gemini.",
        )
        use_gemini = st.toggle("Gemini Explanations", key="w_use_gemini")
        include_refurb = st.checkbox("Include Refurbished Models", key="w_include_refurb")

        st.divider()
        st.markdown(
            f'<div class="rz-sidebar-card">'
            f'<strong>ACTIVE DATABASE</strong><br>'
            f'{len(df_db)} curated US models (<code>{_esc(CSV_PATH)}</code>)<br>'
            f'OS &bull; Weight &bull; Battery &bull; USD Verified'
            f'</div>',
            unsafe_allow_html=True,
        )

    # Compute exact Feasibility Guard minimum budgets dynamically from laptops.csv
    workload_mins = compute_workload_min_budgets(df_db, include_refurb=include_refurb)

    # --- HERO HEADER ---
    st.markdown(
        f'<div class="rz-hero">'
        f'<div class="rz-eyebrow">PRECISION HARDWARE RECOMMENDATION ENGINE</div>'
        f'<div class="rz-hero-title">WINLAPTOP <span>//</span> FINDER</div>'
        f'<p class="rz-hero-sub">Deterministic Windows &amp; hardware guards over {len(df_db)} curated US retail models, '
        f'live trusted-store verification via SerpApi, and grounded plain-English analysis.</p>'
        f'<div class="rz-pill-row">'
        f'<span class="rz-pill">WINDOWS-ONLY GUARD</span>'
        f'<span class="rz-pill">TRUSTED US RETAILERS</span>'
        f'<span class="rz-pill rz-pill-neutral">100% BRAND-NEUTRAL DEFAULT</span>'
        f'<span class="rz-pill rz-pill-neutral">ZERO HALLUCINATED SPECS</span>'
        f'</div>'
        f'</div>',
        unsafe_allow_html=True,
    )

    if kill_switch:
        st.error("Kill Switch is ON. Automated recommendations are paused — toggle it off in the sidebar to resume.")
        return

    # --- OPTIONAL GEMINI QUICK-FILL ---
    with st.expander("Paste a message from family or friends to auto-fill (Optional)"):
        msg = st.text_area(
            "Message",
            key="w_raw_msg",
            placeholder="e.g., Need a light 14-inch Windows laptop for college under $950 with strong battery life...",
            label_visibility="collapsed",
        )
        if st.button("Auto-Fill with Gemini", key="btn_autofill"):
            if not msg.strip():
                st.warning("Paste a message first.")
            else:
                try:
                    parsed = gemini_parse_message(msg, available_brands)
                    st.session_state["w_budget"] = int(parsed["max_budget"])
                    st.session_state["w_preset"] = "Custom"
                    st.session_state["w_use_case"] = parsed["use_case"]
                    st.session_state["w_screen"] = parsed["screen_bracket"]
                    st.session_state["w_battery"] = parsed["battery_priority"]
                    st.session_state["w_brands"] = parsed["preferred_brands"]
                    st.success("Fields updated below! Click Find Top Windows Laptops.")
                except Exception as e:
                    st.error(f"Could not parse message: {e}")

    # --- CONFIGURATION DECK ---
    with st.container(border=True):
        st.markdown('<div class="rz-sec-label">01 // CONFIGURE REQUIREMENTS</div>', unsafe_allow_html=True)
        c1, c2 = st.columns(2, gap="large")
        with c1:
            st.segmented_control(
                "Quick Budget Preset",
                options=list(BUDGET_PRESETS.keys()),
                key="w_preset",
                on_change=_on_preset_change,
            )
            max_budget = int(
                st.number_input("Max Budget ($ USD)", min_value=200, max_value=5000, step=50, key="w_budget")
            )
            screen_bracket = st.selectbox("Screen Size & Portability", options=screen_keys, key="w_screen")

        with c2:
            use_case = st.selectbox("Main Use Case", options=USE_CASES, key="w_use_case")
            fl = WORKLOAD_FLOORS[use_case]
            min_p = workload_mins[use_case]["min_price"]
            gpu_req = "Dedicated GPU required" if fl["dgpu"] else "Integrated or dedicated GPU"
            st.markdown(
                f'<div class="rz-floor-note">Hard floor: <span>&ge;{fl["min_ram"]}GB RAM</span> &bull; '
                f'<span>&ge;{fl["min_ssd"]}GB SSD</span> &bull; {gpu_req} &bull; '
                f'Starts at <span>${min_p:,.0f}</span> in <code>{_esc(CSV_PATH)}</code></div>',
                unsafe_allow_html=True,
            )
            battery_priority = st.selectbox("Battery Life Priority", options=BATTERY_PRIORITIES, key="w_battery")

        preferred_brands = st.multiselect(
            "Preferred Brands (Optional Hard Filter — leave blank for 100% brand-neutral)",
            options=available_brands,
            key="w_brands",
        )

        search_clicked = st.button(
            f"FIND TOP {live_k} WINDOWS LAPTOPS",
            type="primary",
            width="stretch",
            key="btn_search",
        )

    # --- EXECUTE PIPELINE ---
    if search_clicked:
        st.session_state["show_more"] = False
        err, warnings = validate_inputs(
            max_budget, use_case, screen_bracket, battery_priority, workload_mins, st.session_state["w_raw_msg"]
        )
        if err:
            st.error(err)
            st.session_state["results"] = None
        else:
            with st.spinner("Filtering curated US laptops and scoring matches..."):
                df_ranked, dropped, weights = filter_and_prescore_db(
                    df_db, max_budget, use_case, screen_bracket, battery_priority,
                    preferred_brands, include_refurb=include_refurb,
                )

                df_top = df_ranked.head(live_k).copy().reset_index(drop=True)
                df_rest = df_ranked.iloc[live_k:].copy().reset_index(drop=True)

                if not df_top.empty and (verify_live or verify_reviews) and get_secret("SERPAPI_API_KEY"):
                    with st.spinner(f"Verifying live US prices, ratings, and lab reviews for Top {len(df_top)} picks (in parallel)..."):
                        df_top = enrich_shortlist(
                            df_top,
                            max_budget,
                            weights,
                            fetch_live_offers=verify_live,
                            fetch_lab_reviews=verify_reviews,
                            offer_cache=st.session_state["serp_offer_cache"],
                            review_cache=st.session_state["serp_review_cache"],
                        )

                insights = {}
                if not df_top.empty and use_gemini and get_secret("GEMINI_API_KEY"):
                    with st.spinner(f"Writing grounded Top {len(df_top)} summaries with Gemini..."):
                        try:
                            insights = gemini_explain_top_picks(df_top.to_dict("records"), use_case, max_budget)
                        except Exception:
                            insights = {}

                st.session_state["run_count"] += 1
                st.session_state["results"] = {
                    "df_top": df_top,
                    "df_rest": df_rest,
                    "dropped": dropped,
                    "weights": weights,
                    "insights": insights,
                    "warnings": warnings,
                    "total_db": len(df_db),
                    "total_qualified": len(df_ranked),
                    "top_k": int(live_k),
                    "use_case": use_case,
                    "budget": int(max_budget),
                    "screen": screen_bracket,
                    "battery": battery_priority,
                    "brands": list(preferred_brands),
                    "include_refurb": bool(include_refurb),
                    "verify_live": bool(verify_live),
                    "verify_reviews": bool(verify_reviews),
                    "use_gemini": bool(use_gemini),
                    "run_id": st.session_state["run_count"],
                    "timestamp": datetime.now().strftime("%I:%M:%S %p"),
                }
                st.toast(f"Run #{st.session_state['run_count']} complete — showing {len(df_top)} of {len(df_ranked)} matching laptops.")

    # --- DISPLAY RESULTS ---
    res = st.session_state.get("results")
    if res:
        filters_changed = (
            res.get("top_k") != int(live_k)
            or res.get("budget") != int(max_budget)
            or res.get("use_case") != use_case
            or res.get("screen") != screen_bracket
            or res.get("battery") != battery_priority
            or res.get("brands") != list(preferred_brands)
            or res.get("include_refurb") != bool(include_refurb)
            or res.get("verify_live") != bool(verify_live)
            or res.get("verify_reviews") != bool(verify_reviews)
            or res.get("use_gemini") != bool(use_gemini)
        )
        if filters_changed:
            st.info(
                f"Settings changed (Top {live_k}, ≤ ${max_budget:,}, {use_case}) — "
                f"click **FIND TOP {live_k} WINDOWS LAPTOPS** above to refresh."
            )

        st.markdown('<div style="height:0.6rem;"></div>', unsafe_allow_html=True)
        for w_msg in res["warnings"]:
            st.warning(w_msg)

        df_top: pd.DataFrame = res["df_top"]
        df_rest: pd.DataFrame = res["df_rest"]
        if df_top.empty:
            st.warning("No laptops in `laptops.csv` passed every filter. Try raising the budget, selecting 'Any Size', or clearing the brand filter.")
            with st.expander("Why laptops were filtered out"):
                st.write(res["dropped"])
            return

        st.markdown('<div class="rz-sec-label">02 // VERIFIED SHORTLIST</div>', unsafe_allow_html=True)

        h1, h2 = st.columns([2.4, 1.3])
        with h1:
            brand_txt = ", ".join(res["brands"]) if res["brands"] else "100% Brand-Neutral"
            if len(df_top) < res["top_k"]:
                hdr_title = f"ALL {len(df_top)} MATCHING PICKS (REQUESTED TOP {res['top_k']}) — {res['use_case']}"
            else:
                hdr_title = f"TOP {len(df_top)} PICKS — {res['use_case']} (&le; ${res['budget']:,})"
            st.markdown(
                f'<div class="rz-res-title">{hdr_title}</div>'
                f'<div class="rz-res-meta">{res["total_qualified"]:,} qualified from {res["total_db"]:,} US models &bull; '
                f'{_esc(brand_txt)} &bull; Run #{res["run_id"]} ({_esc(res["timestamp"])})</div>',
                unsafe_allow_html=True,
            )
        with h2:
            rank_by = st.radio("Sort Shortlist By", ["Highest Rated", "Best Value"], horizontal=True, key="w_rank_by")

        sort_col = "overall_score" if rank_by == "Highest Rated" else "value_score"
        df_top_sorted = df_top.sort_values(
            by=[sort_col, "Final Price", "Laptop"], ascending=[False, True, True], kind="mergesort"
        ).reset_index(drop=True)
        df_rest_sorted = df_rest.sort_values(
            by=[sort_col, "Final Price", "Laptop"], ascending=[False, True, True], kind="mergesort"
        ).reset_index(drop=True)
        w = res["weights"]

        for idx, row in df_top_sorted.iterrows():
            with st.container(border=True):
                col_img, col_info, col_scores = st.columns([1.05, 3.25, 1.75], gap="medium")

                # Column 1: Product Image Stage
                with col_img:
                    if row["live_thumb"]:
                        st.markdown(
                            f'<div class="rz-img-stage"><img src="{_esc(row["live_thumb"])}" alt="{_esc(row["Model"])}"></div>',
                            unsafe_allow_html=True,
                        )
                    else:
                        st.markdown(
                            f'<div class="rz-img-placeholder">'
                            f'<div class="ph-brand">{_esc(row["Brand"])}</div>'
                            f'<div class="ph-model">{_esc(row["Model"])}</div>'
                            f'</div>',
                            unsafe_allow_html=True,
                        )

                # Column 2: Specs, Price, Gemini Insights & Links
                with col_info:
                    badge_cls = "rz-rank-badge top1" if idx == 0 else "rz-rank-badge"
                    badge_txt = f"RANK #{idx + 1:02d} — TOP PICK" if idx == 0 else f"RANK #{idx + 1:02d}"
                    os_tag = row["OS"] if row.get("OS") else "Windows 11"
                    st.markdown(
                        f'<div class="rz-rank-row">'
                        f'<span class="{badge_cls}">{badge_txt}</span>'
                        f'<span class="rz-brand-tag">{_esc(row["Brand"])} &bull; {_esc(os_tag)}</span>'
                        f'</div>'
                        f'<div class="rz-card-title">{_esc(_display_name(row["Brand"], row["Model"]))}</div>'
                        f'<div class="rz-card-sub">{_esc(row["Laptop"])}</div>',
                        unsafe_allow_html=True,
                    )

                    # Price & Live Rating Bar
                    if pd.notna(row["live_price"]):
                        if pd.notna(row["live_rating"]) and pd.notna(row["live_reviews"]):
                            rating_html = f'<span class="rz-rating"><span>&#9733;</span> {row["live_rating"]:.1f} ({int(row["live_reviews"]):,} reviews)</span>'
                        else:
                            rating_html = '<span class="rz-price-meta">No live star rating</span>'
                        st.markdown(
                            f'<div class="rz-price-bar">'
                            f'<span class="rz-price-main">${row["live_price"]:,.2f}</span>'
                            f'<span class="rz-store-pill">{_esc(row["live_store"])}</span>'
                            f'<span class="rz-price-meta">DB ref: ${row["Final Price"]:,.0f}</span>'
                            f'{rating_html}'
                            f'</div>',
                            unsafe_allow_html=True,
                        )
                    else:
                        store_pill = f'<span class="rz-store-pill">{_esc(row["DB_Store"])}</span>' if row.get("DB_Store") else ""
                        st.markdown(
                            f'<div class="rz-price-bar">'
                            f'<span class="rz-price-main">${row["Final Price"]:,.2f}</span>'
                            f'{store_pill}'
                            f'<span class="rz-price-meta">US Reference Price &bull; No live offer at trusted stores right now</span>'
                            f'</div>',
                            unsafe_allow_html=True,
                        )

                    # Structured Spec Chips
                    st.markdown(_render_spec_chips(row), unsafe_allow_html=True)

                    # Grounded Gemini Insights
                    note = res["insights"].get(row["Laptop"])
                    if note:
                        st.markdown(
                            f'<div class="rz-callout-fit"><strong>WHY THIS FITS</strong>{_esc(note["why_fits"])}</div>'
                            f'<div class="rz-callout-warn"><strong>WATCH OUT FOR</strong>{_esc(note["watch_out"])}</div>',
                            unsafe_allow_html=True,
                        )

                    # Action Links
                    has_live_link, has_review_link = bool(row["live_link"]), bool(row["review_url"])
                    if has_live_link and has_review_link:
                        b1, b2 = st.columns(2)
                        b1.link_button(f"View Offer ({row['live_store']}) ↗", row["live_link"], type="primary", width="stretch")
                        b2.link_button(f"Read {row['review_source']} Review ↗", row["review_url"], width="stretch")
                    elif has_live_link:
                        st.link_button(f"View Offer ({row['live_store']}) ↗", row["live_link"], type="primary")
                        st.markdown('<div class="rz-subtle-note">No verified LaptopMedia/Notebookcheck lab review found for this exact model.</div>', unsafe_allow_html=True)
                    elif has_review_link:
                        st.link_button(f"Read {row['review_source']} Review ↗", row["review_url"])
                    else:
                        st.markdown('<div class="rz-subtle-note">No verified LaptopMedia/Notebookcheck lab review found for this exact model.</div>', unsafe_allow_html=True)

                # Column 3: Telemetry Score Panel
                with col_scores:
                    st.markdown(_render_telemetry_panel(row, w), unsafe_allow_html=True)

        # --- SHOW MORE TABLE ---
        if not df_rest_sorted.empty:
            if not st.session_state["show_more"]:
                if st.button(f"SHOW MORE ({len(df_rest_sorted)} MORE QUALIFIED LAPTOPS)", width="stretch", key="btn_show_more"):
                    st.session_state["show_more"] = True
                    st.rerun()
            else:
                st.markdown('<div class="rz-sec-label">03 // ADDITIONAL QUALIFIED US MODELS</div>', unsafe_allow_html=True)
                cols = ["Brand", "Model", "CPU", "GPU", "RAM", "Storage", "Screen", "weight_lbs", "battery_hrs", "battery_wh", "Final Price", "DB_Store", "overall_score", "value_score"]
                st.dataframe(
                    df_rest_sorted.head(50)[cols],
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Final Price": st.column_config.NumberColumn("US Price", format="$%.2f"),
                        "weight_lbs": st.column_config.NumberColumn("Weight (lbs)", format="%.2f"),
                        "battery_hrs": st.column_config.NumberColumn("Battery (hrs)", format="%.1f"),
                        "battery_wh": st.column_config.NumberColumn("Battery (Wh)", format="%.0f"),
                        "DB_Store": st.column_config.TextColumn("Store"),
                        "overall_score": st.column_config.NumberColumn("Overall", format="%.1f"),
                        "value_score": st.column_config.NumberColumn("Value", format="%.1f"),
                    },
                )

        # --- COPYABLE SUMMARY & AUDIT EXPANDERS ---
        with st.expander("Copyable Summary for Family / Friends"):
            lines = [f"Top {len(df_top_sorted)} Windows laptop picks for {res['use_case']} under ${res['budget']:,} ({rank_by}):\n"]
            for i, (_, r) in enumerate(df_top_sorted.iterrows(), start=1):
                gpu_s = r["GPU"] if r["GPU"] else "Integrated"
                store_s = r["live_store"] if pd.notna(r["live_price"]) else (r.get("DB_Store") or "US Retail")
                price_s = f"${r['live_price']:,.2f} at {store_s}" if pd.notna(r["live_price"]) else f"${r['Final Price']:,.2f} ({store_s})"
                bat_s = f"{r['battery_hrs']:.1f}h" if pd.notna(r["battery_hrs"]) else (f"{r['battery_wh']:.0f}Wh" if pd.notna(r["battery_wh"]) else "battery N/A")
                wt_s = f"{r['weight_lbs']:.2f} lbs" if pd.notna(r["weight_lbs"]) else "weight N/A"
                lines.append(
                    f"{i}. {_display_name(r['Brand'], r['Model'])} — {price_s} "
                    f"({r['CPU']}, {gpu_s}, {int(r['RAM'])}GB RAM, {int(r['Storage'])}GB SSD, {r['Screen']}\", {wt_s}, {bat_s})"
                )
                if r["live_link"]:
                    lines.append(f"   Store: {r['live_link']}")
                if r["review_url"]:
                    lines.append(f"   Review ({r['review_source']}): {r['review_url']}")
            st.code("\n".join(lines), language="text")

        with st.expander("Guard Filter Counts & Dynamic Weights Audit"):
            st.write("**Dynamic weights:**", res["weights"])
            st.write("**Data-driven Feasibility Floors (from `laptops.csv`):**", {k: f"${v['min_price']:,.0f} ({v['cheapest_model']})" for k, v in workload_mins.items()})
            st.write("**Filtered out by Python guards:**", res["dropped"] or "None")


if __name__ == "__main__":
    main()
