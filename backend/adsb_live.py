"""
Community Live ADS-B Aircraft Tracker (adsb.fi OpenData API)

Fetches live airborne aircraft within 150 nm of KPUW (46.7438, -117.1096)
from the free community adsb.fi network with a 60-second TTL cache.
Provides real-time inbound approach distance, altitude, speed, ETA,
and hold/diversion detection without requiring a local antenna.
"""

import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
import requests

logger = logging.getLogger(__name__)

KPUW_LAT = 46.7438
KPUW_LON = -117.1096


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_nm = 3440.065
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * r_nm * math.asin(math.sqrt(a))


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    y = math.sin(dlam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _compass_dir(deg: Optional[float]) -> Optional[str]:
    if deg is None:
        return None
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    idx = int((deg + 11.25) // 22.5) % 16
    return dirs[idx]


class LiveADSBTracker:
    CACHE_TTL_SECONDS = 60

    def __init__(self, usage_callback=None):
        self.url = f"https://opendata.adsb.fi/api/v2/lat/{KPUW_LAT}/lon/{KPUW_LON}/dist/150"
        self.usage_callback = usage_callback
        self._lock = threading.Lock()
        self._cached_aircraft: List[Dict] = []
        self._last_fetched: Optional[datetime] = None

    def fetch_nearby_aircraft(self) -> List[Dict]:
        now = datetime.now(timezone.utc)
        with self._lock:
            if (
                self._last_fetched
                and (now - self._last_fetched).total_seconds() < self.CACHE_TTL_SECONDS
            ):
                return self._cached_aircraft

        try:
            if self.usage_callback:
                self.usage_callback("adsb_fi", 1)
            resp = requests.get(
                self.url,
                timeout=5,
                headers={"User-Agent": "WillIFlyPUW/2.0"},
            )
            resp.raise_for_status()
            data = resp.json()
            aircraft = data.get("aircraft") or data.get("ac") or []
            with self._lock:
                self._cached_aircraft = aircraft
                self._last_fetched = datetime.now(timezone.utc)
            return aircraft
        except Exception as e:
            logger.debug(f"adsb.fi fetch failed (non-fatal): {e}")
            with self._lock:
                return self._cached_aircraft

    def _callsign_candidates(self, flight_number: str) -> set:
        clean = (flight_number or "").replace(" ", "").upper()
        if not clean:
            return set()
        candidates = {clean}
        if clean.startswith("AS"):
            num = clean[2:]
            candidates.add(f"ASA{num}")
            candidates.add(f"QXE{num}")
        elif clean.startswith("DL"):
            candidates.add(f"DAL{clean[2:]}")
        elif clean.startswith("UA"):
            candidates.add(f"UAL{clean[2:]}")
        return candidates

    def match_active_flights(self, flights: List[Dict]) -> List[Dict]:
        """
        Match live airborne aircraft within 150nm of KPUW against scheduled flights
        within [-1h, +3h] of now. Never raises; returns [] if none or offline.
        """
        if not flights:
            return []

        now = datetime.now(timezone.utc)
        nearby = self.fetch_nearby_aircraft()
        if not nearby:
            return []

        # Index live aircraft by cleaned callsign and registration
        by_callsign = {}
        by_reg = {}
        for ac in nearby:
            cs = (ac.get("flight") or "").strip().upper()
            reg = (ac.get("r") or "").strip().upper()
            if cs:
                by_callsign[cs] = ac
            if reg:
                by_reg[reg] = ac

        matches = []
        seen_ids = set()

        for f in flights:
            fid = f.get("id")
            if not fid or fid in seen_ids:
                continue

            sched_dt = f.get("scheduled_time")
            if isinstance(sched_dt, str):
                try:
                    sched_dt = datetime.fromisoformat(sched_dt.replace("Z", "+00:00"))
                except ValueError:
                    continue
            if not sched_dt:
                continue
            if sched_dt.tzinfo is None:
                sched_dt = sched_dt.replace(tzinfo=timezone.utc)

            # Only match flights within active window (-60m to +180m)
            delta_mins = (sched_dt - now).total_seconds() / 60.0
            if delta_mins < -60 or delta_mins > 180:
                continue

            matched_ac = None
            for cand in self._callsign_candidates(f.get("number", "")):
                if cand in by_callsign:
                    matched_ac = by_callsign[cand]
                    break
            if not matched_ac:
                reg = (f.get("aircraft_reg") or "").strip().upper()
                if reg and reg != "UNKNOWN" and reg in by_reg:
                    matched_ac = by_reg[reg]

            if not matched_ac:
                continue

            seen_ids.add(fid)
            lat = matched_ac.get("lat")
            lon = matched_ac.get("lon")
            dst = matched_ac.get("dst")
            dir_from_puw = matched_ac.get("dir")
            if dst is None and lat is not None and lon is not None:
                dst = _haversine_nm(KPUW_LAT, KPUW_LON, lat, lon)
            if dir_from_puw is None and lat is not None and lon is not None:
                dir_from_puw = _bearing_deg(KPUW_LAT, KPUW_LON, lat, lon)

            alt_raw = matched_ac.get("alt_baro")
            alt_ft = int(alt_raw) if isinstance(alt_raw, (int, float)) else None
            gs = matched_ac.get("gs")
            vrate = matched_ac.get("baro_rate") or 0
            track = matched_ac.get("track")

            # Determine flight phase
            if alt_raw == "ground" or (alt_ft is not None and alt_ft < 2800 and (gs or 0) < 60):
                phase = "On Ground at PUW"
            elif vrate < -350:
                phase = "Descending"
            elif vrate > 350:
                phase = "Climbing"
            else:
                phase = "Cruising"

            # Compute ETA and check for hold / diversion on arrivals
            eta_minutes = None
            alert = None
            ftype = f.get("type")
            if ftype == "arrival" and dst is not None and lat is not None and lon is not None:
                bearing_to_puw = _bearing_deg(lat, lon, KPUW_LAT, KPUW_LON)
                if track is not None and (gs or 0) > 100:
                    angle_diff = abs(track - bearing_to_puw)
                    if angle_diff > 180:
                        angle_diff = 360 - angle_diff
                    if angle_diff < 75:
                        eta_minutes = max(1, round((dst / gs) * 60))
                    elif dst < 45 and (alt_ft is None or alt_ft < 14000) and angle_diff > 105:
                        alert = "Possible hold or diversion — heading away from PUW"

            origin = (f.get("origin") or "").replace("K", "") if len(f.get("origin") or "") == 4 else f.get("origin")
            dest = (f.get("destination") or "").replace("K", "") if len(f.get("destination") or "") == 4 else f.get("destination")

            matches.append({
                "flight_id": fid,
                "flight_number": f.get("number"),
                "callsign": (matched_ac.get("flight") or "").strip(),
                "reg": matched_ac.get("r"),
                "aircraft_type": matched_ac.get("t") or f.get("aircraft_model"),
                "flight_type": ftype,
                "route": f"{origin} → {dest}",
                "distance_nm": round(dst, 1) if dst is not None else None,
                "compass_dir": _compass_dir(dir_from_puw),
                "altitude_ft": alt_ft,
                "ground_speed_kt": round(gs) if gs is not None else None,
                "vertical_rate_fpm": int(vrate) if vrate else 0,
                "phase": phase,
                "eta_minutes": eta_minutes,
                "alert": alert,
            })

        return matches
