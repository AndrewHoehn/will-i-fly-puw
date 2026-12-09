#!/usr/bin/env python3
"""
Standalone ADS-B collector push script for Will I Fly PUW.

Polls a local dump1090 / readsb / tar1090 aircraft.json endpoint (or reads from disk)
and pushes Alaska/Horizon (ASA/QXE) aircraft sightings near KPUW (46.7438, -117.1096)
to /api/adsb/sightings for zero-cost ground-truth flight verification.

Environment variables:
  AIRCRAFT_JSON_URL  (default: http://localhost/tar1090/data/aircraft.json)
  PUW_TRACKER_URL    (default: https://williflypuw.com/api/adsb/sightings)
  ADSB_INGEST_TOKEN  (required: must match ADSB_INGEST_TOKEN on the server)
  POLL_SECONDS       (default: 60)
  RADIUS_NM          (default: 35)
"""

import json
import math
import os
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

KPUW_LAT = 46.7438
KPUW_LON = -117.1096


def haversine_nm(lat1, lon1, lat2, lon2):
    r_nm = 3440.065
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * r_nm * math.asin(math.sqrt(a))


def load_aircraft(source_url):
    if source_url.startswith("http://") or source_url.startswith("https://"):
        with urllib.request.urlopen(source_url, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    with open(source_url, "r", encoding="utf-8") as f:
        return json.load(f)


def collect_puw_sightings(data, radius_nm):
    now_iso = datetime.now(timezone.utc).isoformat()
    sightings = []
    for ac in data.get("aircraft", []):
        ident = (ac.get("flight") or "").strip().upper()
        if not ident:
            continue
        # Focus on Alaska/Horizon flights or aircraft near KPUW
        lat = ac.get("lat")
        lon = ac.get("lon")
        if lat is None or lon is None:
            continue
        dist = haversine_nm(KPUW_LAT, KPUW_LON, lat, lon)
        if dist > radius_nm:
            continue
        if not (ident.startswith("ASA") or ident.startswith("QXE") or ident.startswith("AS")):
            continue

        alt = ac.get("alt_baro")
        alt_val = float(alt) if isinstance(alt, (int, float)) else None
        event_type = "ground_or_pattern" if (alt_val is not None and alt_val < 5000) else "enroute_near_puw"

        sightings.append({
            "flight_ident": ident,
            "hex": ac.get("hex"),
            "reg": ac.get("r"),
            "seen_at": now_iso,
            "lat": lat,
            "lon": lon,
            "alt_baro": alt_val,
            "ground_speed": ac.get("gs"),
            "event_type": event_type,
        })
    return sightings


def push_sightings(target_url, token, sightings):
    payload = json.dumps({"sightings": sightings}).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "X-ADSB-Token": token,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    source_url = os.getenv("AIRCRAFT_JSON_URL", "http://localhost/tar1090/data/aircraft.json")
    target_url = os.getenv("PUW_TRACKER_URL", "https://williflypuw.com/api/adsb/sightings")
    token = os.getenv("ADSB_INGEST_TOKEN", "")
    poll_seconds = int(os.getenv("POLL_SECONDS", "60"))
    radius_nm = float(os.getenv("RADIUS_NM", "35"))

    if not token:
        raise SystemExit("Error: ADSB_INGEST_TOKEN environment variable is required.")

    print(f"Polling {source_url} -> {target_url} every {poll_seconds}s (radius={radius_nm} nm)")
    while True:
        try:
            data = load_aircraft(source_url)
            sightings = collect_puw_sightings(data, radius_nm)
            if sightings:
                res = push_sightings(target_url, token, sightings)
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Pushed {len(sightings)} sightings -> {res}")
        except urllib.error.HTTPError as e:
            print(f"HTTP error {e.code}: {e.read().decode('utf-8', errors='replace')}")
        except Exception as e:
            print(f"Collector error: {e}")
        time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
