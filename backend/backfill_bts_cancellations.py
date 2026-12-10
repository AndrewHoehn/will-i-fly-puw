"""
Idempotent BTS Flight-Level Cancellation & IEM Historical METAR Backfill Tool.

Reads Bureau of Transportation Statistics (BTS) On-Time Performance .zip/.csv
files from a local folder (default: `BoT Statistics/`), filters for PUW
(Pullman-Moscow Regional) flights, and:
  1. Updates matching rows in `historical_flights` with authoritative
     `is_cancelled`, `cancellation_code` (A/B/C/D), `raw_status`, and
     `status_source = 'bts'`.
  2. Optionally inserts missing historical PUW flights (`--import-new`) and/or
     enriches missing weather fields (`--with-iem-weather` / `--backfill-iem-weather`)
     using free historical observed METARs from Iowa Environmental Mesonet (IEM).
  3. Optionally refreshes model calibration & learned weights (`--retrain`).

IMPORTANT: BTS TranStats publishes two On-Time tables:
  - Reporting Carrier (`T_ONTIME_REPORTING`): mainline carriers only; EXCLUDES
    Horizon Air (`QX`), which operates all commercial PUW flights.
  - Marketing Carrier (`T_ONTIME_MARKETING`): includes Alaska (`AS`) marketed /
    Horizon Air (`QX`) operated flights at PUW.

Safe to run repeatedly (idempotent) and pure stdlib + requests (no pandas).
"""

import argparse
import bisect
import csv
import glob
import io
import logging
import os
import re
import sqlite3
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from dateutil import tz

# Support running both as `python3 backend/backfill_bts_cancellations.py`
# and as `python3 -m backend.backfill_bts_cancellations`
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_SCRIPT_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from backend.history_db import HistoryDatabase  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("bts_backfill")

IEM_ASOS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
TRANSTATS_MKT_URL = "https://www.transtats.bts.gov/DL_SelectFields.aspx?gnoyr_VQ=FGK"

DOT_AIRPORT_ID_MAP = {
    "14307": "PUW",
    "14747": "SEA",
    "10713": "BOI",
    "11884": "GEG",
    "13121": "LWS",
}

AIRPORT_TZ_MAP = {
    "PUW": "America/Los_Angeles",
    "SEA": "America/Los_Angeles",
    "GEG": "America/Los_Angeles",
    "LWS": "America/Los_Angeles",
    "PDX": "America/Los_Angeles",
    "SFO": "America/Los_Angeles",
    "LAX": "America/Los_Angeles",
    "BOI": "America/Boise",
    "SLC": "America/Denver",
    "DEN": "America/Denver",
    "PHX": "America/Phoenix",
    "ORD": "America/Chicago",
    "DFW": "America/Chicago",
    "MSP": "America/Chicago",
    "ATL": "America/New_York",
    "JFK": "America/New_York",
}

WX_TOKEN_MAP = [
    ("FZFG", "Freezing Fog"),
    ("FZRA", "Freezing Rain"),
    ("FZDZ", "Freezing Drizzle"),
    ("TSRA", "Thunderstorm"),
    ("SN", "Snow"),
    ("BLSN", "Blowing Snow"),
    ("FG", "Fog"),
    ("BR", "Mist"),
    ("HZ", "Haze"),
    ("RA", "Rain"),
    ("DZ", "Drizzle"),
    ("SH", "Showers"),
    ("GR", "Hail"),
    ("GS", "Small Hail"),
    ("PL", "Ice Pellets"),
    ("UP", "Unknown Precip"),
]


def default_db_path() -> str:
    if os.path.exists("/data"):
        return "/data/history.db"
    return os.path.join(_SCRIPT_DIR, "history.db")


def default_input_dir() -> str:
    return os.path.join(_REPO_ROOT, "BoT Statistics")


def to_icao(code: Optional[str]) -> Optional[str]:
    if not code:
        return None
    clean = code.strip().upper()
    if len(clean) == 4:
        return clean
    if len(clean) == 3 and clean.isalpha():
        return "K" + clean
    return clean


def to_iata(code: Optional[str]) -> Optional[str]:
    if not code:
        return None
    clean = code.strip().upper()
    if len(clean) == 4 and clean.startswith("K"):
        return clean[1:]
    return clean


def parse_fl_date(val: Optional[str]) -> Optional[str]:
    """Normalize BTS FL_DATE ('1/15/2026 12:00:00 AM', '01/15/2026', '2026-01-15') -> 'YYYY-MM-DD'."""
    if not val:
        return None
    token = val.strip().split()[0]
    if re.match(r"^\d{4}-\d{2}-\d{2}$", token):
        return token
    if "/" in token:
        parts = token.split("/")
        if len(parts) == 3:
            try:
                month, day, year = int(parts[0]), int(parts[1]), int(parts[2])
                return f"{year:04d}-{month:02d}-{day:02d}"
            except ValueError:
                return None
    for fmt in ("%Y-%m-%d", "%m-%d-%Y", "%Y%m%d"):
        try:
            return datetime.strptime(token, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_hhmm_to_utc(flight_date: str, crs_dep_time: Optional[str], origin_iata: str) -> Tuple[Optional[str], Optional[int]]:
    """
    Convert BTS CRS_DEP_TIME (local HHMM at origin) into UTC ISO string.
    Returns (utc_iso_str, hhmm_int).
    """
    if not crs_dep_time:
        return None, None
    digits = re.sub(r"\D", "", crs_dep_time.strip())
    if not digits:
        return None, None
    # Handle floats read as '730.0' cleanly if any
    if "." in crs_dep_time:
        digits = crs_dep_time.strip().split(".")[0]
        digits = re.sub(r"\D", "", digits)
    if not digits:
        return None, None
    hhmm_int = int(digits)
    day_offset = 0
    if hhmm_int == 2400:
        hour, minute = 0, 0
        day_offset = 1
    else:
        hour = hhmm_int // 100
        minute = hhmm_int % 100
        if hour > 23 or minute > 59:
            return None, hhmm_int

    tz_name = AIRPORT_TZ_MAP.get(origin_iata, "America/Los_Angeles")
    local_tz = tz.gettz(tz_name) or tz.gettz("America/Los_Angeles")
    try:
        base_date = datetime.strptime(flight_date, "%Y-%m-%d").date() + timedelta(days=day_offset)
        local_dt = datetime(base_date.year, base_date.month, base_date.day, hour, minute, tzinfo=local_tz)
        utc_dt = local_dt.astimezone(timezone.utc)
        return utc_dt.isoformat(), hhmm_int
    except Exception:
        return None, hhmm_int


def _clean_fl_num(raw_num: Optional[str]) -> Optional[str]:
    if raw_num is None:
        return None
    s = raw_num.strip()
    if not s:
        return None
    if "." in s:
        s = s.split(".")[0]
    digits = re.sub(r"\D", "", s)
    if digits:
        return str(int(digits))
    return s.upper()


def parse_bts_row(row: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """
    Parse one BTS CSV row from either T_ONTIME_MARKETING or T_ONTIME_REPORTING.
    Returns None if not a PUW flight or missing required date/route fields.
    """
    orig = (row.get("ORIGIN") or "").strip().upper()
    if not orig:
        orig_id = (row.get("ORIGIN_AIRPORT_ID") or "").strip()
        orig = DOT_AIRPORT_ID_MAP.get(orig_id, "")

    dest = (row.get("DEST") or "").strip().upper()
    if not dest:
        dest_id = (row.get("DEST_AIRPORT_ID") or "").strip()
        dest = DOT_AIRPORT_ID_MAP.get(dest_id, "")

    if orig != "PUW" and dest != "PUW":
        return None

    flight_date = parse_fl_date(row.get("FL_DATE"))
    if not flight_date:
        return None

    mkt_carrier = (
        row.get("MKT_UNIQUE_CARRIER")
        or row.get("MKT_CARRIER")
        or ""
    ).strip().upper()
    mkt_num = _clean_fl_num(row.get("MKT_CARRIER_FL_NUM"))

    op_carrier = (
        row.get("OP_UNIQUE_CARRIER")
        or row.get("OP_CARRIER")
        or row.get("CARRIER")
        or ""
    ).strip().upper()
    op_num = _clean_fl_num(row.get("OP_CARRIER_FL_NUM") or row.get("FL_NUM"))

    primary_carrier = mkt_carrier or op_carrier
    primary_num = mkt_num or op_num
    if not primary_carrier or not primary_num:
        return None

    flight_number = f"{primary_carrier} {primary_num}"

    # Build equivalent flight_number match candidates (e.g. Horizon QX <-> Alaska AS)
    candidates = [flight_number]
    if op_carrier and op_num:
        op_fn = f"{op_carrier} {op_num}"
        if op_fn not in candidates:
            candidates.append(op_fn)
    if primary_carrier == "QX":
        as_fn = f"AS {primary_num}"
        if as_fn not in candidates:
            candidates.append(as_fn)
    elif primary_carrier == "AS" and op_num:
        qx_fn = f"QX {op_num}"
        if qx_fn not in candidates:
            candidates.append(qx_fn)

    try:
        is_cancelled = float(row.get("CANCELLED") or 0) >= 1.0
    except ValueError:
        is_cancelled = False

    try:
        is_diverted = float(row.get("DIVERTED") or 0) >= 1.0
    except ValueError:
        is_diverted = False

    canc_code = (row.get("CANCELLATION_CODE") or "").strip().upper() or None
    if not is_cancelled:
        canc_code = None

    if is_cancelled:
        raw_status = "Cancelled"
    elif is_diverted:
        raw_status = "Diverted"
    else:
        raw_status = "Completed"

    scheduled_utc_iso, crs_dep_hhmm = parse_hhmm_to_utc(flight_date, row.get("CRS_DEP_TIME"), orig)

    return {
        "flight_date": flight_date,
        "flight_number": flight_number,
        "flight_number_candidates": candidates,
        "numeric_fl_num": primary_num,
        "origin_iata": orig,
        "dest_iata": dest,
        "origin_icao": to_icao(orig),
        "dest_icao": to_icao(dest),
        "crs_dep_hhmm": crs_dep_hhmm,
        "scheduled_time": scheduled_utc_iso,
        "is_cancelled": 1 if is_cancelled else 0,
        "cancellation_code": canc_code,
        "is_diverted": 1 if is_diverted else 0,
        "raw_status": raw_status,
    }


def _discover_bts_files(input_path: str) -> List[str]:
    if os.path.isfile(input_path):
        return [input_path]
    if not os.path.isdir(input_path):
        return []
    files: List[str] = []
    for ext in ("*.zip", "*.csv"):
        files.extend(glob.glob(os.path.join(input_path, ext)))
    return sorted(files)


def _iter_csv_dicts_from_file(path: str):
    """Yield (source_label, fieldnames, row_dict) from a .zip or .csv file."""
    lower = path.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(path, "r") as zf:
            csv_names = [
                n for n in zf.namelist()
                if n.lower().endswith(".csv")
                and os.path.basename(n).lower() not in ("term.csv", "documentation.csv", "readme.csv")
            ]
            for name in sorted(csv_names):
                with zf.open(name) as raw_f:
                    wrapper = io.TextIOWrapper(raw_f, encoding="utf-8-sig", errors="replace")
                    reader = csv.DictReader(wrapper)
                    yield f"{os.path.basename(path)}:{name}", reader.fieldnames or [], reader
    elif lower.endswith(".csv"):
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.DictReader(f)
            yield os.path.basename(path), reader.fieldnames or [], reader


def load_bts_puw_records(input_path: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Scan all .zip / .csv BTS files under `input_path`, deduplicate PUW flights,
    and collect file diagnostics.
    """
    files = _discover_bts_files(input_path)
    stats = {
        "files_scanned": 0,
        "total_rows_scanned": 0,
        "puw_rows_raw": 0,
        "puw_rows_dedup": 0,
        "has_marketing_cols": False,
        "carriers_seen": set(),
    }
    dedup_map: Dict[Tuple[str, str, str, str, str], Dict[str, Any]] = {}

    for path in files:
        stats["files_scanned"] += 1
        try:
            for source_label, fieldnames, reader in _iter_csv_dicts_from_file(path):
                upper_fields = {f.upper() for f in fieldnames}
                if "MKT_UNIQUE_CARRIER" in upper_fields or "MKT_CARRIER_FL_NUM" in upper_fields:
                    stats["has_marketing_cols"] = True
                if "ORIGIN" not in upper_fields and "ORIGIN_AIRPORT_ID" not in upper_fields:
                    logger.debug(f"Skipping non-flight CSV {source_label}")
                    continue

                for row in reader:
                    stats["total_rows_scanned"] += 1
                    carrier = (row.get("MKT_UNIQUE_CARRIER") or row.get("OP_UNIQUE_CARRIER") or "").strip().upper()
                    if carrier:
                        stats["carriers_seen"].add(carrier)

                    parsed = parse_bts_row(row)
                    if not parsed:
                        continue
                    stats["puw_rows_raw"] += 1

                    key = (
                        parsed["flight_date"],
                        parsed["flight_number"],
                        parsed["origin_icao"] or "",
                        parsed["dest_icao"] or "",
                        str(parsed["crs_dep_hhmm"] if parsed["crs_dep_hhmm"] is not None else ""),
                    )
                    # Prefer cancelled=1 if duplicate rows appear
                    existing = dedup_map.get(key)
                    if existing is None or (parsed["is_cancelled"] == 1 and existing["is_cancelled"] == 0):
                        dedup_map[key] = parsed
        except Exception as e:
            logger.error(f"Error reading BTS file {path}: {e}")

    records = sorted(
        dedup_map.values(),
        key=lambda r: (r["flight_date"], r["crs_dep_hhmm"] or 0, r["flight_number"]),
    )
    stats["puw_rows_dedup"] = len(records)
    return records, stats


# ---------------------------------------------------------------------------
# Iowa Environmental Mesonet (IEM) Free Historical METAR Client
# ---------------------------------------------------------------------------

def _parse_float(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    s = val.strip()
    if not s or s in ("M", "None", "null"):
        return None
    if s == "T":
        return 0.005
    try:
        return float(s)
    except ValueError:
        return None


def _decode_wxcodes(wxcodes: Optional[str]) -> Optional[str]:
    if not wxcodes:
        return None
    s = wxcodes.strip()
    if not s or s == "M":
        return None
    upper = s.upper()
    labels: List[str] = []
    for token, label in WX_TOKEN_MAP:
        if token in upper and label not in labels:
            labels.append(label)
    if labels:
        return ", ".join(labels)
    return s


def _compute_flight_category(ceiling_ft: Optional[float], vis_mi: Optional[float]) -> Optional[str]:
    if ceiling_ft is None and vis_mi is None:
        return None
    if (ceiling_ft is not None and ceiling_ft < 500) or (vis_mi is not None and vis_mi < 1.0):
        return "LIFR"
    if (ceiling_ft is not None and ceiling_ft < 1000) or (vis_mi is not None and vis_mi < 3.0):
        return "IFR"
    if (ceiling_ft is not None and ceiling_ft <= 3000) or (vis_mi is not None and vis_mi <= 5.0):
        return "MVFR"
    return "VFR"


def fetch_iem_metars_multi(
    stations: List[str],
    start_date_str: str,
    end_date_str: str,
    chunk_days: int = 120,
) -> Dict[str, Tuple[List[int], List[Dict[str, Any]]]]:
    """
    Fetch historical observed METARs from IEM ASOS for multiple stations in single requests
    between start_date_str and end_date_str ('YYYY-MM-DD', inclusive +/- 1 day buffer).
    Handles IEM HTTP 429/503 with exponential backoff.
    Returns dict of station_iata -> (sorted_epoch_seconds_list, metar_dicts_list).
    """
    clean_stations = sorted({s.strip().upper() for s in stations if s and s.strip()})
    if not clean_stations:
        return {}

    start_dt = datetime.strptime(start_date_str, "%Y-%m-%d") - timedelta(days=1)
    end_dt = datetime.strptime(end_date_str, "%Y-%m-%d") + timedelta(days=2)

    obs_by_station: Dict[str, Dict[int, Dict[str, Any]]] = {st: {} for st in clean_stations}
    cursor_dt = start_dt
    while cursor_dt < end_dt:
        chunk_end = min(cursor_dt + timedelta(days=chunk_days), end_dt)
        params: List[Tuple[str, str]] = [("station", st) for st in clean_stations]
        params.extend([
            ("data", "tmpf"),
            ("data", "dwpf"),
            ("data", "drct"),
            ("data", "sknt"),
            ("data", "gust"),
            ("data", "vsby"),
            ("data", "skyc1"),
            ("data", "skyc2"),
            ("data", "skyc3"),
            ("data", "skyc4"),
            ("data", "skyl1"),
            ("data", "skyl2"),
            ("data", "skyl3"),
            ("data", "skyl4"),
            ("data", "wxcodes"),
            ("data", "p01i"),
            ("year1", str(cursor_dt.year)),
            ("month1", str(cursor_dt.month)),
            ("day1", str(cursor_dt.day)),
            ("year2", str(chunk_end.year)),
            ("month2", str(chunk_end.month)),
            ("day2", str(chunk_end.day)),
            ("tz", "Etc/UTC"),
            ("format", "onlycomma"),
            ("latlon", "no"),
            ("elev", "no"),
            ("missing", "M"),
            ("trace", "T"),
            ("direct", "no"),
            ("report_type", "3"),
        ])

        resp = None
        for attempt, delay in enumerate((0.0, 2.0, 5.0)):
            if delay > 0:
                time.sleep(delay)
            try:
                r = requests.get(IEM_ASOS_URL, params=params, timeout=30)
                if r.status_code == 200:
                    resp = r
                    break
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    logger.warning(f"IEM HTTP {r.status_code} on {clean_stations}; retrying...")
                    continue
                logger.warning(f"IEM returned HTTP {r.status_code} for {clean_stations} {cursor_dt.date()}..{chunk_end.date()}")
                break
            except Exception as e:
                if attempt < 2:
                    continue
                logger.warning(f"IEM request failed for {clean_stations} {cursor_dt.date()}: {e}")

        if resp is not None and resp.text:
            lines = [ln for ln in resp.text.splitlines() if ln and not ln.startswith("#")]
            reader = csv.DictReader(lines)
            for row in reader:
                st_code = (row.get("station") or "").strip().upper()
                if st_code not in obs_by_station:
                    continue
                valid_str = (row.get("valid") or "").strip()
                if not valid_str:
                    continue
                try:
                    dt = datetime.strptime(valid_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue

                ceiling_ft: Optional[float] = None
                for idx in range(1, 5):
                    cov = (row.get(f"skyc{idx}") or "").strip().upper()
                    lvl = _parse_float(row.get(f"skyl{idx}"))
                    if cov in ("BKN", "OVC", "VV") and lvl is not None:
                        if ceiling_ft is None or lvl < ceiling_ft:
                            ceiling_ft = lvl

                vis_mi = _parse_float(row.get("vsby"))
                obs_by_station[st_code][int(dt.timestamp())] = {
                    "visibility_miles": vis_mi,
                    "wind_speed_knots": _parse_float(row.get("sknt")),
                    "wind_direction": _parse_float(row.get("drct")),
                    "wind_gust_knots": _parse_float(row.get("gust")),
                    "temperature_f": _parse_float(row.get("tmpf")),
                    "precipitation_in": _parse_float(row.get("p01i")),
                    "ceiling_ft": ceiling_ft,
                    "flight_category": _compute_flight_category(ceiling_ft, vis_mi),
                    "conditions": _decode_wxcodes(row.get("wxcodes")),
                }

        cursor_dt = chunk_end
        if cursor_dt < end_dt:
            time.sleep(0.5)

    result: Dict[str, Tuple[List[int], List[Dict[str, Any]]]] = {}
    for st, by_ts in obs_by_station.items():
        sorted_ts = sorted(by_ts.keys())
        result[st] = (sorted_ts, [by_ts[t] for t in sorted_ts])
    return result


def fetch_iem_metars(station_iata: str, start_date_str: str, end_date_str: str, chunk_days: int = 120) -> Tuple[List[int], List[Dict[str, Any]]]:
    """Single-station wrapper around fetch_iem_metars_multi."""
    res = fetch_iem_metars_multi([station_iata], start_date_str, end_date_str, chunk_days=chunk_days)
    return res.get(station_iata.strip().upper(), ([], []))


def find_nearest_metar(
    metar_index: Optional[Tuple[List[int], List[Dict[str, Any]]]],
    target_iso: Optional[str],
    max_delta_minutes: int = 90,
) -> Optional[Dict[str, Any]]:
    if not metar_index or not target_iso:
        return None
    timestamps, records = metar_index
    if not timestamps:
        return None
    try:
        dt = datetime.fromisoformat(target_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None

    target_ts = int(dt.timestamp())
    pos = bisect.bisect_left(timestamps, target_ts)
    best_idx = None
    best_diff = max_delta_minutes * 60 + 1

    for cand in (pos - 1, pos):
        if 0 <= cand < len(timestamps):
            diff = abs(timestamps[cand] - target_ts)
            if diff < best_diff:
                best_diff = diff
                best_idx = cand

    return records[best_idx] if best_idx is not None else None


# ---------------------------------------------------------------------------
# Database Matching, Updates & IEM Weather Backfill
# ---------------------------------------------------------------------------

def _fetch_existing_rows_for_date(conn: sqlite3.Connection, date_str: str) -> List[Dict[str, Any]]:
    cur = conn.execute(
        """
        SELECT id, flight_id, flight_number, flight_date, scheduled_time,
               origin_airport, dest_airport, is_cancelled, cancellation_code,
               status_source, raw_status,
               puw_visibility_miles, puw_ceiling_ft, puw_flight_category
        FROM historical_flights
        WHERE substr(flight_date, 1, 10) = ?
        """,
        (date_str,),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _normalize_fn(fn: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (fn or "").strip().upper())


def _match_existing_row(
    rec: Dict[str, Any],
    rows_on_date: List[Dict[str, Any]],
    rows_next_day: List[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    Match a parsed BTS flight against `historical_flights`.
    Returns (matched_row_dict, used_utc_next_day_alignment).
    """
    candidates = {_normalize_fn(c) for c in rec["flight_number_candidates"]}
    orig_icao = rec["origin_icao"]
    dest_icao = rec["dest_icao"]

    # 1. Exact date + exact route + flight number candidate
    for row in rows_on_date:
        if _normalize_fn(row["flight_number"]) in candidates:
            if row["origin_airport"] == orig_icao and row["dest_airport"] == dest_icao:
                return row, False

    # 2. Exact date + legacy row (NULL origin/dest) + unique flight number candidate
    legacy_matches = [
        row for row in rows_on_date
        if _normalize_fn(row["flight_number"]) in candidates
        and not row["origin_airport"]
        and not row["dest_airport"]
    ]
    if len(legacy_matches) == 1:
        return legacy_matches[0], False

    # 3. Late-evening PT flight whose UTC flight_date rolled to BTS FL_DATE + 1
    if rec["crs_dep_hhmm"] is not None and rec["crs_dep_hhmm"] >= 1600:
        for row in rows_next_day:
            if _normalize_fn(row["flight_number"]) in candidates:
                if row["origin_airport"] == orig_icao and row["dest_airport"] == dest_icao:
                    return row, True

    return None, False


def _load_iem_indices_for_stations(
    stations: List[str],
    min_date: str,
    max_date: str,
) -> Dict[str, Tuple[List[int], List[Dict[str, Any]]]]:
    clean = sorted({s.strip().upper() for s in stations if s and s.strip()})
    logger.info(f"Fetching IEM historical METARs for {clean} ({min_date} .. {max_date})...")
    indices = fetch_iem_metars_multi(clean, min_date, max_date)
    for st in clean:
        logger.info(f"  Loaded {len(indices.get(st, ([], []))[0])} METAR observations for {st}")
    return indices


def run_backfill(
    input_path: str,
    db_path: str,
    update_existing: bool = True,
    import_new: bool = False,
    with_iem_weather: bool = False,
    backfill_iem_weather: bool = False,
    retrain: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    # Initialize HistoryDatabase to ensure latest schema migrations (including cancellation_code)
    hdb = HistoryDatabase(db_path=db_path)

    records, scan_stats = load_bts_puw_records(input_path)

    summary = {
        "db_path": db_path,
        "input_path": input_path,
        "dry_run": dry_run,
        "files_scanned": scan_stats["files_scanned"],
        "total_rows_scanned": scan_stats["total_rows_scanned"],
        "puw_rows_found": scan_stats["puw_rows_dedup"],
        "puw_cancelled_found": sum(r["is_cancelled"] for r in records),
        "matched_existing": 0,
        "updated_existing": 0,
        "already_current": 0,
        "utc_shifted_matches": 0,
        "cancelled_updated": 0,
        "inserted_new": 0,
        "weather_backfilled": 0,
    }

    if scan_stats["total_rows_scanned"] > 0 and scan_stats["puw_rows_dedup"] == 0 and not scan_stats["has_marketing_cols"]:
        logger.warning(
            "Scanned %d rows across %d BTS file(s) and found 0 PUW flights.\n"
            "  The files appear to be BTS Reporting Carrier (T_ONTIME_REPORTING) covering mainline carriers (%s),\n"
            "  which excludes Horizon Air (QX), the operator for all commercial PUW flights.\n"
            "  Download 'Marketing Carrier On-Time Performance (Beginning January 2018)' from:\n"
            "    %s\n"
            "  Required columns: FL_DATE, MKT_UNIQUE_CARRIER, MKT_CARRIER_FL_NUM, OP_UNIQUE_CARRIER,\n"
            "    OP_CARRIER_FL_NUM, ORIGIN, DEST, CRS_DEP_TIME, CANCELLED, CANCELLATION_CODE, DIVERTED",
            scan_stats["total_rows_scanned"],
            scan_stats["files_scanned"],
            ",".join(sorted(scan_stats["carriers_seen"])),
            TRANSTATS_MKT_URL,
        )

    iem_indices: Dict[str, Tuple[List[int], List[Dict[str, Any]]]] = {}
    if records and import_new and with_iem_weather:
        min_d = records[0]["flight_date"]
        max_d = records[-1]["flight_date"]
        needed_stations = {"PUW"}
        for r in records:
            needed_stations.add(r["origin_iata"])
            needed_stations.add(r["dest_iata"])
        # Filter to valid 3-letter US station codes we care about
        needed_list = [s for s in needed_stations if s in ("PUW", "SEA", "BOI", "GEG", "LWS")]
        iem_indices = _load_iem_indices_for_stations(needed_list, min_d, max_d)

    conn = hdb._get_conn()
    try:
        date_cache: Dict[str, List[Dict[str, Any]]] = {}

        def get_rows_cached(d_str: str) -> List[Dict[str, Any]]:
            if d_str not in date_cache:
                date_cache[d_str] = _fetch_existing_rows_for_date(conn, d_str)
            return date_cache[d_str]

        for rec in records:
            fdate = rec["flight_date"]
            next_date = (datetime.strptime(fdate, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            matched_row, used_utc_shift = _match_existing_row(
                rec,
                get_rows_cached(fdate),
                get_rows_cached(next_date),
            )

            if matched_row:
                summary["matched_existing"] += 1
                if used_utc_shift:
                    summary["utc_shifted_matches"] += 1

                if not update_existing:
                    continue

                updates: List[str] = []
                params: List[Any] = []

                if matched_row["is_cancelled"] != rec["is_cancelled"]:
                    updates.append("is_cancelled = ?")
                    params.append(rec["is_cancelled"])
                if matched_row["cancellation_code"] != rec["cancellation_code"]:
                    updates.append("cancellation_code = ?")
                    params.append(rec["cancellation_code"])
                if matched_row["status_source"] != "bts":
                    updates.append("status_source = ?")
                    params.append("bts")
                if matched_row["raw_status"] != rec["raw_status"]:
                    updates.append("raw_status = ?")
                    params.append(rec["raw_status"])
                if not matched_row["origin_airport"] and rec["origin_icao"]:
                    updates.append("origin_airport = ?")
                    params.append(rec["origin_icao"])
                if not matched_row["dest_airport"] and rec["dest_icao"]:
                    updates.append("dest_airport = ?")
                    params.append(rec["dest_icao"])
                if not matched_row["scheduled_time"] and rec["scheduled_time"]:
                    updates.append("scheduled_time = ?")
                    params.append(rec["scheduled_time"])

                if updates:
                    summary["updated_existing"] += 1
                    if rec["is_cancelled"] == 1:
                        summary["cancelled_updated"] += 1
                    if not dry_run:
                        params.append(matched_row["id"])
                        conn.execute(
                            f"UPDATE historical_flights SET {', '.join(updates)} WHERE id = ?",
                            params,
                        )
                else:
                    summary["already_current"] += 1

            elif import_new:
                summary["inserted_new"] += 1
                if dry_run:
                    continue

                puw_obs: Dict[str, Any] = {}
                origin_obs: Dict[str, Any] = {}
                dest_obs: Dict[str, Any] = {}

                if with_iem_weather and rec["scheduled_time"]:
                    puw_obs = find_nearest_metar(iem_indices.get("PUW"), rec["scheduled_time"]) or {}
                    origin_obs = find_nearest_metar(iem_indices.get(rec["origin_iata"]), rec["scheduled_time"]) or {}
                    dest_obs = find_nearest_metar(iem_indices.get(rec["dest_iata"]), rec["scheduled_time"]) or {}

                # Build deterministic flight_id matching flight_data conventions
                if rec["scheduled_time"]:
                    dt_utc = datetime.fromisoformat(rec["scheduled_time"].replace("Z", "+00:00"))
                    fid = f"{rec['flight_number']}_{dt_utc.strftime('%Y-%m-%d %H:%MZ')}_{rec['origin_icao']}_{rec['dest_icao']}"
                else:
                    fid = f"bts_{fdate}_{rec['flight_number'].replace(' ', '')}_{rec['origin_icao']}_{rec['dest_icao']}"

                conn.execute(
                    """
                    INSERT INTO historical_flights (
                        flight_id, scheduled_time,
                        flight_number, flight_date, is_cancelled, cancellation_code,
                        raw_status, status_source,
                        visibility_miles, wind_speed_knots, temp_f,
                        puw_visibility_miles, puw_wind_speed_knots, puw_wind_direction,
                        puw_temp_f, puw_ceiling_ft, puw_flight_category,
                        puw_wind_gust_knots, puw_precipitation_in, puw_conditions,
                        origin_airport,
                        origin_visibility_miles, origin_wind_speed_knots, origin_wind_direction,
                        origin_temp_f, origin_ceiling_ft, origin_wind_gust_knots,
                        origin_precipitation_in, origin_conditions,
                        dest_airport,
                        dest_visibility_miles, dest_wind_speed_knots, dest_wind_direction,
                        dest_temp_f, dest_ceiling_ft, dest_wind_gust_knots,
                        dest_precipitation_in, dest_conditions
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fid,
                        rec["scheduled_time"],
                        rec["flight_number"],
                        fdate,
                        rec["is_cancelled"],
                        rec["cancellation_code"],
                        rec["raw_status"],
                        "bts",
                        puw_obs.get("visibility_miles"),
                        puw_obs.get("wind_speed_knots"),
                        puw_obs.get("temperature_f"),
                        puw_obs.get("visibility_miles"),
                        puw_obs.get("wind_speed_knots"),
                        puw_obs.get("wind_direction"),
                        puw_obs.get("temperature_f"),
                        puw_obs.get("ceiling_ft"),
                        puw_obs.get("flight_category"),
                        puw_obs.get("wind_gust_knots"),
                        puw_obs.get("precipitation_in"),
                        puw_obs.get("conditions"),
                        rec["origin_icao"],
                        origin_obs.get("visibility_miles"),
                        origin_obs.get("wind_speed_knots"),
                        origin_obs.get("wind_direction"),
                        origin_obs.get("temperature_f"),
                        origin_obs.get("ceiling_ft"),
                        origin_obs.get("wind_gust_knots"),
                        origin_obs.get("precipitation_in"),
                        origin_obs.get("conditions"),
                        rec["dest_icao"],
                        dest_obs.get("visibility_miles"),
                        dest_obs.get("wind_speed_knots"),
                        dest_obs.get("wind_direction"),
                        dest_obs.get("temperature_f"),
                        dest_obs.get("ceiling_ft"),
                        dest_obs.get("wind_gust_knots"),
                        dest_obs.get("precipitation_in"),
                        dest_obs.get("conditions"),
                    ),
                )

        # Optional: Backfill missing PUW ceiling / flight_category / visibility on existing rows via IEM
        if backfill_iem_weather:
            missing_rows = conn.execute(
                """
                SELECT id, flight_date, scheduled_time,
                       puw_visibility_miles, puw_wind_speed_knots, puw_wind_direction,
                       puw_temp_f, puw_ceiling_ft, puw_flight_category,
                       puw_wind_gust_knots, puw_precipitation_in, puw_conditions
                FROM historical_flights
                WHERE (puw_ceiling_ft IS NULL OR puw_flight_category IS NULL OR puw_visibility_miles IS NULL)
                  AND flight_date IS NOT NULL
                """
            ).fetchall()
            if missing_rows:
                dates = sorted({r[1][:10] for r in missing_rows if r[1]})
                puw_idx = iem_indices.get("PUW")
                if not puw_idx and dates:
                    puw_idx = _load_iem_indices_for_stations(["PUW"], dates[0], dates[-1]).get("PUW")

                for row in missing_rows:
                    (
                        rid, rdate, rsched, r_vis, r_wind, r_wdir,
                        r_temp, r_ceil, r_cat, r_gust, r_precip, r_cond,
                    ) = row
                    # Match scheduled_time accurately (+/- 90m); only fall back to midday UTC if visibility is completely absent
                    target_ts = rsched
                    if not target_ts and r_vis is None and rdate:
                        target_ts = f"{rdate[:10]}T18:00:00+00:00"
                    if not target_ts:
                        continue

                    obs = find_nearest_metar(puw_idx, target_ts)
                    if not obs:
                        continue

                    updates = []
                    params = []
                    if r_vis is None and obs.get("visibility_miles") is not None:
                        updates.extend(["puw_visibility_miles = ?", "visibility_miles = COALESCE(visibility_miles, ?)"])
                        params.extend([obs["visibility_miles"], obs["visibility_miles"]])
                    if r_wind is None and obs.get("wind_speed_knots") is not None:
                        updates.extend(["puw_wind_speed_knots = ?", "wind_speed_knots = COALESCE(wind_speed_knots, ?)"])
                        params.extend([obs["wind_speed_knots"], obs["wind_speed_knots"]])
                    if r_wdir is None and obs.get("wind_direction") is not None:
                        updates.append("puw_wind_direction = ?")
                        params.append(obs["wind_direction"])
                    if r_temp is None and obs.get("temperature_f") is not None:
                        updates.extend(["puw_temp_f = ?", "temp_f = COALESCE(temp_f, ?)"])
                        params.extend([obs["temperature_f"], obs["temperature_f"]])
                    if r_ceil is None and obs.get("ceiling_ft") is not None:
                        updates.append("puw_ceiling_ft = ?")
                        params.append(obs["ceiling_ft"])
                    if r_cat is None and obs.get("flight_category") is not None:
                        updates.append("puw_flight_category = ?")
                        params.append(obs["flight_category"])
                    if r_gust is None and obs.get("wind_gust_knots") is not None:
                        updates.append("puw_wind_gust_knots = ?")
                        params.append(obs["wind_gust_knots"])
                    if r_precip is None and obs.get("precipitation_in") is not None:
                        updates.append("puw_precipitation_in = ?")
                        params.append(obs["precipitation_in"])
                    if r_cond is None and obs.get("conditions") is not None:
                        updates.append("puw_conditions = ?")
                        params.append(obs["conditions"])

                    if updates:
                        summary["weather_backfilled"] += 1
                        if not dry_run:
                            params.append(rid)
                            conn.execute(
                                f"UPDATE historical_flights SET {', '.join(updates)} WHERE id = ?",
                                params,
                            )

        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    if retrain and not dry_run:
        from backend.prediction_engine import PredictionEngine
        pe = PredictionEngine()
        pe.history_db = hdb
        cal = pe.refresh_calibration()
        res = pe.update_weights_from_feature_importance(min_samples=50)
        summary["calibration_factor"] = round(cal, 3)
        summary["weights_update_status"] = res.get("status")
        logger.info(f"Retrained model on {db_path}: cal={cal:.3f}, weights={res.get('status')}")

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Idempotent BTS flight-level cancellation & IEM METAR backfill for KPUW Tracker."
    )
    parser.add_argument(
        "--input",
        default=default_input_dir(),
        help="Path to BTS .zip/.csv file or directory (default: BoT Statistics/)",
    )
    parser.add_argument(
        "--db-path",
        default=default_db_path(),
        help="SQLite DB path (default: /data/history.db on Fly or backend/history.db locally)",
    )
    parser.add_argument(
        "--update-existing",
        dest="update_existing",
        action="store_true",
        default=True,
        help="Update cancellation status & codes on matching existing rows (default: True)",
    )
    parser.add_argument(
        "--no-update-existing",
        dest="update_existing",
        action="store_false",
        help="Do not update existing rows",
    )
    parser.add_argument(
        "--import-new",
        action="store_true",
        default=False,
        help="Insert BTS PUW flights not yet present in historical_flights",
    )
    parser.add_argument(
        "--with-iem-weather",
        action="store_true",
        default=False,
        help="When inserting new flights, enrich weather using free IEM historical METARs",
    )
    parser.add_argument(
        "--backfill-iem-weather",
        action="store_true",
        default=False,
        help="Backfill missing puw_ceiling_ft / puw_flight_category / visibility on existing rows via IEM",
    )
    parser.add_argument(
        "--retrain",
        action="store_true",
        default=False,
        help="Refresh prediction calibration & learned weights after backfilling",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Scan, match, and print summary without modifying the database",
    )

    args = parser.parse_args()
    summary = run_backfill(
        input_path=args.input,
        db_path=args.db_path,
        update_existing=args.update_existing,
        import_new=args.import_new,
        with_iem_weather=args.with_iem_weather,
        backfill_iem_weather=args.backfill_iem_weather,
        retrain=args.retrain,
        dry_run=args.dry_run,
    )

    print("\n=== BTS Backfill Summary ===")
    for k, v in summary.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
