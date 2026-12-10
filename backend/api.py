from fastapi import FastAPI, HTTPException, Header, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
import hmac
import logging
import os
import threading
from datetime import datetime, timezone, timedelta
from dateutil import tz

# Import our existing logic
# Note: We assume these files are in the same directory as api.py
from .flight_data import FlightData
from .weather_data import WeatherData
from .faa_data import FAAStatusAPI
from .prediction_engine import PredictionEngine, RiskScore
from .adsb_live import LiveADSBTracker

# Configure Logging
log_handlers = [logging.StreamHandler()]
if os.path.exists("/data"):
    log_handlers.append(logging.FileHandler("/data/app.log"))

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=log_handlers
)
logger = logging.getLogger("kpuw_api")

from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from apscheduler.schedulers.background import BackgroundScheduler
import os

# ... (Imports)

app = FastAPI(title="KPUW Flight Tracker API")



# CORS - Allow frontend to access (Keep for dev, but less needed for static serving)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], 
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize Data Managers (wire API usage tracking into SQLite metadata)
fd = FlightData()
wd = WeatherData(usage_callback=fd.history_db.increment_api_usage)
faa = FAAStatusAPI(usage_callback=fd.history_db.increment_api_usage)
pe = PredictionEngine()
adsb_live = LiveADSBTracker(usage_callback=fd.history_db.increment_api_usage)

DASHBOARD_CACHE_TTL_SECONDS = 900  # 15 minutes

# Event-Driven + TTL Cache for Dashboard Data
dashboard_cache = {
    "data": None,
    "valid": False,
    "computed_at": None
}

monthly_stats_cache = {
    "data": None,
    "valid": False
}

bts_stats_cache = {
    "data": None,
    "valid": False
}

def invalidate_dashboard_cache():
    """Invalidate dashboard cache when flight data changes"""
    dashboard_cache["valid"] = False
    dashboard_cache["computed_at"] = None
    monthly_stats_cache["valid"] = False
    logger.info("Dashboard cache invalidated")

def sync_and_invalidate(full_sync=False, force=False, is_startup=False):
    """Wrapper for smart_sync that invalidates cache only when a sync actually ran."""
    result = fd.smart_sync(full_sync=full_sync, force=force, is_startup=is_startup)
    if result == "Sync Complete":
        invalidate_dashboard_cache()
    return result

def daily_maintenance():
    """Daily maintenance: DB backup + refresh calibration & feature-importance weights."""
    if os.getenv("BACKUP_ENABLED", "true").lower() == "true":
        try:
            from .backup_manager import scheduled_backup
            scheduled_backup()
        except Exception as e:
            logger.error(f"Scheduled backup failed: {e}")

    try:
        pe.refresh_calibration()
        res = pe.update_weights_from_feature_importance(min_samples=50)
        logger.info(f"Daily self-improvement check: {res.get('status')}, cal={pe.calibration_factor}")
        fd.history_db.set_metadata("last_maintenance", datetime.now(timezone.utc).isoformat())
        invalidate_dashboard_cache()
    except Exception as e:
        logger.error(f"Daily calibration/weight update failed: {e}")

# Scheduler Setup
scheduler = BackgroundScheduler()

# Quick Sync every 60 minutes (Active Window: -4h to +8h, skips PUW quiet hours 00:30-04:15 PT)
scheduler.add_job(lambda: sync_and_invalidate(full_sync=False), 'interval', minutes=60)

# Full Sync every 12 hours (Deep Refresh: -12h to +36h + max 1 gap fill)
scheduler.add_job(lambda: sync_and_invalidate(full_sync=True), 'interval', hours=12)

# Daily Backup + Self-Improvement (Calibration & Learned Weights)
backup_interval = int(os.getenv("BACKUP_INTERVAL_HOURS", "24"))
scheduler.add_job(daily_maintenance, 'interval', hours=backup_interval)

scheduler.start()

@app.on_event("startup")
def startup_event():
    """
    Run on application startup.
    Performs cooldown-aware initial sync in background thread to avoid cold-start API storms
    and keep health checks non-blocking.
    """
    logger.info("Application startup: Starting background sync check...")

    def background_initial_sync():
        try:
            logger.info("Background startup sync check starting...")
            result = sync_and_invalidate(full_sync=False, is_startup=True)
            logger.info(f"Background startup sync result: {result}")

            maint_interval = int(os.getenv("BACKUP_INTERVAL_HOURS", "24"))
            last_maint_dt = fd._parse_iso_dt(fd.history_db.get_metadata("last_maintenance"))
            if last_maint_dt is None or (datetime.now(timezone.utc) - last_maint_dt) >= timedelta(hours=maint_interval):
                logger.info("Startup triggering overdue daily_maintenance...")
                daily_maintenance()
        except Exception as e:
            logger.error(f"Failed to perform initial sync on startup: {e}", exc_info=True)

    sync_thread = threading.Thread(target=background_initial_sync, daemon=True)
    sync_thread.start()
    logger.info("Application startup complete - sync check running in background")

# --- Models ---
class Flight(BaseModel):
    id: str
    number: str
    airline: str
    origin: str
    destination: str
    status: str
    scheduled_time: str # ISO string
    actual_time: Optional[str] = None
    type: str # 'arrival' or 'departure'
    aircraft_reg: Optional[str] = None
    aircraft_model: Optional[str] = None
    local_time_str: Optional[str] = None # Helper for frontend
    
class WeatherInfo(BaseModel):
    visibility_miles: Optional[float] = None
    wind_speed_knots: Optional[float] = None
    temperature_f: Optional[float] = None
    is_adverse: bool = False
    description: str = ""

class FlightResponse(Flight):
    weather: Optional[WeatherInfo] = None
    inbound_alert: Optional[str] = None
    risk_score: Optional[dict] = None # {score, factors, level}
    prediction_grade: Optional[str] = None # "Nailed It", "Miss", "Smooth", "False Alarm"
    multi_airport_weather: Optional[dict] = None # {KPUW: {...}, KSEA: {...}, KBOI: {...}}

class Stats(BaseModel):
    reliability_today: dict # { "cancelled": int, "total": int }
    reliability_yesterday: dict # { "cancelled": int, "total": int }
    reliability_7_days: dict # { "rate": float, "cancelled": int, "total": int }
    reliability_30_days: dict # { "rate": float, "cancelled": int, "total": int }
    weather_risk_future: dict # { "at_risk": int, "total": int }

class DataFreshness(BaseModel):
    last_flight_sync: str # ISO timestamp
    last_weather_sync: str # ISO timestamp or "Just now"
    flight_data_age_minutes: int
    weather_data_age_minutes: int
    is_stale: bool # True if data is > 60 minutes old

class DashboardData(BaseModel):
    historical: List[FlightResponse]
    future: List[FlightResponse]
    last_updated: str
    faa_status: dict
    stats: Stats
    weather_forecast: List[dict] # Simple daily forecast
    data_freshness: DataFreshness
    history_range: Optional[dict] = None # {start_date, end_date, total_flights, days_covered}
    aviation_briefing: Optional[dict] = None # Current METAR/TAF briefing by airport
    alternate_airports: Optional[dict] = None # KGEG & KLWS backup comparison
    puw_trend: Optional[dict] = None # 3h METAR trend + active PUW runway
    pirep_summary: Optional[dict] = None # Nearby NOAA PIREPs
    hourly_timeline: Optional[List[dict]] = None # Next 24h PUW aviation strip
    live_aircraft: Optional[List[dict]] = None # Live airborne PUW flights (adsb.fi)

# --- Helpers ---
def process_flights():
    """
    Fetches flights from DB, adds weather, and processes them for the frontend.
    """
    flights = fd.get_flights(days_back=7, hours_forward=48)
    weather_map = wd.get_weather_for_flights(flights)
    puw_trend = wd.get_puw_trend()
    pirep_summary = wd.get_pirep_summary()
    
    # Timezone setup
    to_zone = tz.gettz('America/Los_Angeles')
    from_zone = tz.tzutc()
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(to_zone)
    yesterday_local = now_local - timedelta(days=1)
    
    # Inbound Linking Map
    aircraft_map = {}
    for f in flights:
        reg = f.get('aircraft_reg')
        if reg and reg != 'Unknown':
            if reg not in aircraft_map:
                aircraft_map[reg] = []
            aircraft_map[reg].append(f)
    for reg in aircraft_map:
        aircraft_map[reg].sort(key=lambda x: x['scheduled_time']) # Assumes datetime obj in dict

    processed_historical = []
    processed_future = []
    
    tomorrow_end = (now_local + timedelta(days=1)).replace(hour=23, minute=59, second=59) + timedelta(hours=1)

    # Stats Counters
    today_cancelled = 0
    today_total = 0
    yesterday_cancelled = 0
    yesterday_total = 0
    future_risk = 0
    future_total = 0

    # Load Historical Predictions
    hist_preds = fd.get_historical_predictions()

    for f in flights:
        # Time conversion
        sched_dt = f['scheduled_time']
        if sched_dt.tzinfo is None:
            sched_dt = sched_dt.replace(tzinfo=from_zone)
        local_dt = sched_dt.astimezone(to_zone)
        
        # Format for JSON
        f_out = f.copy()
        f_out['scheduled_time'] = sched_dt.isoformat()
        # 12-hour format (e.g. "02:30 PM")
        f_out['local_time_str'] = local_dt.strftime("%I:%M %p")
        if f.get('actual_time'):
             f_out['actual_time'] = f['actual_time'].replace(tzinfo=from_zone).isoformat()
        
        # Weather
        # Lookup logic (naive/aware handling)
        lookup_time = sched_dt.replace(minute=0, second=0, microsecond=0)
        if sched_dt.minute >= 30:
            lookup_time = lookup_time + timedelta(hours=1)

        # Try multiple lookup strategies for robustness
        w_cond = weather_map.get(lookup_time.replace(tzinfo=None)) or weather_map.get(lookup_time)

        # Fallback: If exact time not found, look for nearest weather within ±3 hours
        if not w_cond:
            best_match = None
            min_diff = None
            for wt, weather_data in weather_map.items():
                # Ensure both times are timezone-aware for comparison
                if wt.tzinfo is None:
                    wt = wt.replace(tzinfo=timezone.utc)
                lt = lookup_time if lookup_time.tzinfo else lookup_time.replace(tzinfo=timezone.utc)

                diff = abs((wt - lt).total_seconds())
                if diff <= 10800:  # Within 3 hours
                    if min_diff is None or diff < min_diff:
                        min_diff = diff
                        best_match = weather_data

            if best_match:
                w_cond = best_match
                logger.debug(f"Used fallback weather lookup for {f.get('number')} (±{min_diff/3600:.1f}h)")
        w_info = None
        is_adverse_weather = False
        if w_cond:
            flags = wd.check_conditions(w_cond)
            is_adverse_weather = len(flags) > 0
            desc = []
            if w_cond.get('temperature_f') is not None:
                desc.append(f"{w_cond['temperature_f']:.0f}°F")
            if w_cond.get('visibility_miles') is not None:
                desc.append(f"Vis: {w_cond['visibility_miles']:.1f}mi")
            if w_cond.get('wind_speed_knots') is not None:
                desc.append(f"Wind: {w_cond['wind_speed_knots']:.0f}kn")
            
            w_info = WeatherInfo(
                visibility_miles=w_cond.get('visibility_miles'),
                wind_speed_knots=w_cond.get('wind_speed_knots'),
                temperature_f=w_cond.get('temperature_f'),
                is_adverse=is_adverse_weather,
                description=", ".join(desc)
            )
        
        # Inbound Alert & Risk Propagation (Future departures)
        inbound_msg = None
        inbound_risk = None
        if local_dt > now_local and f['type'] == 'departure':
            inbound_flight = None
            reg = f.get('aircraft_reg')
            if reg and reg != 'Unknown' and f.get('id'):
                plane_flights = aircraft_map.get(reg, [])
                try:
                    idx = next(i for i, x in enumerate(plane_flights) if x.get('id') == f['id'])
                    if idx > 0:
                        inbound_flight = plane_flights[idx - 1]
                except StopIteration:
                    pass

            # Fallback: infer turn-around arrival at KPUW (same airline arriving 20-120 min prior)
            if not inbound_flight and sched_dt:
                airline_name = (f.get('airline') or '').lower()
                turn_candidates = []
                for cand in flights:
                    if cand.get('type') != 'arrival':
                        continue
                    c_sched = cand.get('scheduled_time')
                    if not c_sched:
                        continue
                    if c_sched.tzinfo is None:
                        c_sched = c_sched.replace(tzinfo=from_zone)
                    diff_mins = (sched_dt - c_sched).total_seconds() / 60.0
                    if 20 <= diff_mins <= 120:
                        if not airline_name or airline_name == 'unknown' or (cand.get('airline') or '').lower() == airline_name:
                            turn_candidates.append((diff_mins, cand))
                if turn_candidates:
                    turn_candidates.sort(key=lambda item: item[0])
                    inbound_flight = turn_candidates[0][1]

            if inbound_flight:
                in_stat = (inbound_flight.get('status') or '').lower()
                if in_stat in ['cancelled', 'canceled']:
                    inbound_msg = f"Inbound {inbound_flight['number']} Cancelled"
                elif in_stat in ['delayed', 'diverted']:
                    inbound_msg = f"Inbound {inbound_flight['number']} {inbound_flight['status']}"
                elif in_stat not in ['active', 'landed', 'arrived', 'scheduled', 'expected', 'unknown']:
                    inbound_msg = f"Inbound {inbound_flight['number']}: {inbound_flight['status']}"

        # Construct Response Object
        status_raw = f.get('status', 'Unknown')
        status_display = status_raw
        
        # Normalize status for display and logic
        if local_dt > now_local:
            # FUTURE FLIGHTS
            if status_raw.lower() == 'unknown':
                status_display = 'Scheduled'
        else:
            # PAST FLIGHTS
            if status_raw.lower() in ['expected', 'scheduled', 'unknown', 'active']:
                if f['type'] == 'arrival':
                    status_display = 'Landed'
                else:
                    status_display = 'Departed'
            elif status_raw.lower() in ['canceleduncertain', 'cancelleduncertain']:
                status_display = 'Unconfirmed'
        
        effective_status = status_display.lower()
        f_out['status'] = status_display 

        # Prediction Engine
        risk_obj = None
        prediction_grade = None # For Scorecard
        multi_airport_weather = None

        # Helper to ensure numeric values
        def ensure_numeric_weather(weather_dict):
            if not weather_dict:
                return {}
            w = weather_dict.copy()
            numeric_fields = ['visibility_miles', 'wind_speed_knots', 'wind_direction', 'temperature_f',
                            'wind_gust_knots', 'wind_shear_kts', 'precipitation_in', 'snow_depth_in',
                            'cloud_cover_pct', 'ceiling_ft', 'pressure_mb', 'humidity_pct',
                            'weather_code', 'temp_dewpoint_spread_f']
            for field in numeric_fields:
                if field in w and w[field] is not None:
                    try:
                        if isinstance(w[field], str):
                            w[field] = float(w[field])
                    except (ValueError, TypeError):
                        w[field] = None
            return w

        puw_weather = ensure_numeric_weather(w_cond) if w_cond else {}
        origin_weather = {}
        dest_weather = {}

        if w_cond and 'airports' in w_cond:
            airports_weather = w_cond['airports']
            puw_weather = ensure_numeric_weather(airports_weather.get('KPUW', w_cond))

            origin_code = f_out.get('origin')
            dest_code = f_out.get('destination')

            if origin_code and origin_code in airports_weather:
                origin_weather = ensure_numeric_weather(airports_weather[origin_code])

            if dest_code and dest_code in airports_weather:
                dest_weather = ensure_numeric_weather(airports_weather[dest_code])

        if local_dt > now_local:
            # Future: Calculate Fresh Risk with Multi-Airport Weather + Inbound + Trend + PIREPs
            risk_obj = pe.calculate_risk_multi_airport(
                f_out, puw_weather, origin_weather, dest_weather,
                inbound_alert=inbound_msg, inbound_risk_score=inbound_risk,
                puw_trend=puw_trend, pirep_summary=pirep_summary
            )

            # Log pre-flight prediction (stored with raw_predicted_risk for unbiased calibration)
            fd.history_db.log_prediction(f_out, w_cond, risk_obj, allow_overwrite=True)

            # Persist multi-airport weather to historical_flights now while fresh
            flight_date_str = f_out.get('scheduled_time')[:10] if f_out.get('scheduled_time') else None
            if flight_date_str and (puw_weather or origin_weather or dest_weather):
                def prepare_weather(weather_dict):
                    if not weather_dict:
                        return {}
                    w = weather_dict.copy()
                    if 'temperature_f' in w:
                        w['temp_f'] = w.pop('temperature_f')

                    numeric_fields = ['visibility_miles', 'wind_speed_knots', 'wind_direction', 'temp_f',
                                    'wind_gust_knots', 'precipitation_in', 'snow_depth_in',
                                    'cloud_cover_pct', 'ceiling_ft', 'pressure_mb', 'humidity_pct', 'weather_code']
                    for field in numeric_fields:
                        if field in w and w[field] is not None:
                            try:
                                w[field] = float(w[field]) if not isinstance(w[field], (int, float)) else w[field]
                            except (ValueError, TypeError):
                                w[field] = None
                    return w

                fd.history_db.add_flight_multi_weather({
                    'flight_id': f_out.get('id'),
                    'scheduled_time': f_out.get('scheduled_time'),
                    'flight_number': f_out.get('number'),
                    'flight_date': flight_date_str,
                    'is_cancelled': status_raw.lower() in ('cancelled', 'canceled'),
                    'raw_status': status_raw,
                    'status_source': 'aerodatabox',
                    'origin_airport': f_out.get('origin'),
                    'dest_airport': f_out.get('destination'),
                    'puw_weather': prepare_weather(puw_weather),
                    'origin_weather': prepare_weather(origin_weather),
                    'dest_weather': prepare_weather(dest_weather)
                })

            # Build enriched multi-airport weather dict for frontend
            def format_frontend_weather(w_dict, airport_name):
                return {
                    'visibility_miles': w_dict.get('visibility_miles'),
                    'wind_speed_knots': w_dict.get('wind_speed_knots'),
                    'wind_gust_knots': w_dict.get('wind_gust_knots'),
                    'wind_direction': w_dict.get('wind_direction'),
                    'temperature_f': w_dict.get('temperature_f'),
                    'weather_code': w_dict.get('weather_code'),
                    'ceiling_ft': w_dict.get('ceiling_ft'),
                    'flight_category': w_dict.get('flight_category'),
                    'precipitation_in': w_dict.get('precipitation_in'),
                    'snow_depth_in': w_dict.get('snow_depth_in'),
                    'conditions': w_dict.get('conditions'),
                    'source': w_dict.get('source'),
                    'airport_name': airport_name
                }

            multi_airport_weather = {}
            if puw_weather is not None:
                multi_airport_weather['KPUW'] = format_frontend_weather(puw_weather, 'Pullman-Moscow Regional')
            if origin_weather and f_out.get('origin'):
                origin_code = f_out['origin']
                airport_name = {'KSEA': 'Seattle-Tacoma', 'KBOI': 'Boise'}.get(origin_code, origin_code)
                multi_airport_weather[origin_code] = format_frontend_weather(origin_weather, airport_name)
            if dest_weather and f_out.get('destination'):
                dest_code = f_out['destination']
                airport_name = {'KSEA': 'Seattle-Tacoma', 'KBOI': 'Boise'}.get(dest_code, dest_code)
                multi_airport_weather[dest_code] = format_frontend_weather(dest_weather, airport_name)
        else:
            # Historical: Retrieve Logged Prediction
            flight_id = f.get('id')
            logged = hist_preds.get(flight_id) if flight_id else None
            if logged and logged.get('score') is not None:
                risk_obj = RiskScore(logged['score'], [], logged['level'], breakdown={}, detailed_factors=[])

                score = logged['score']
                is_cancelled = effective_status in ['cancelled', 'canceled']
                is_landed = effective_status in ['landed', 'arrived', 'departed']

                if is_cancelled:
                    if score >= 70: prediction_grade = "Nailed It"
                    elif score < 40: prediction_grade = "Miss"
                    else: prediction_grade = "Neutral"
                elif is_landed:
                    if score < 40: prediction_grade = "Smooth"
                    elif score >= 70: prediction_grade = "False Alarm"
                    else: prediction_grade = "Neutral"

            # Fetch multi-airport weather from historical database (match flight_id first)
            historical_weather = fd.history_db.get_flight_multi_airport_weather(
                f.get('number'),
                f.get('scheduled_time'),
                flight_id=f.get('id')
            )

            if historical_weather:
                multi_airport_weather = {}
                if 'KPUW' in historical_weather:
                    multi_airport_weather['KPUW'] = {
                        **historical_weather['KPUW'],
                        'airport_name': 'Pullman-Moscow Regional'
                    }
                origin_code = f.get('origin')
                if origin_code and origin_code in historical_weather:
                    airport_name = {'KSEA': 'Seattle-Tacoma', 'KBOI': 'Boise'}.get(origin_code, origin_code)
                    multi_airport_weather[origin_code] = {
                        **historical_weather[origin_code],
                        'airport_name': airport_name
                    }
                dest_code = f.get('destination')
                if dest_code and dest_code in historical_weather:
                    airport_name = {'KSEA': 'Seattle-Tacoma', 'KBOI': 'Boise'}.get(dest_code, dest_code)
                    multi_airport_weather[dest_code] = {
                        **historical_weather[dest_code],
                        'airport_name': airport_name
                    }

        resp_item = FlightResponse(
            **f_out,
            weather=w_info,
            inbound_alert=inbound_msg,
            risk_score=risk_obj.to_dict() if risk_obj else None,
            prediction_grade=prediction_grade,
            multi_airport_weather=multi_airport_weather
        )

        if local_dt <= now_local:
            processed_historical.append(resp_item)
            # Stats: Today's Reliability
            if local_dt.date() == now_local.date():
                today_total += 1
                if status_display.lower() in ['cancelled', 'canceled']:
                    today_cancelled += 1
            # Stats: Yesterday's Reliability
            elif local_dt.date() == yesterday_local.date():
                yesterday_total += 1
                if status_display.lower() in ['cancelled', 'canceled']:
                    yesterday_cancelled += 1

            # Update Historical Flight Outcome
            # NOTE: The prediction was already logged when this was a future flight
            # We only need to update the actual outcome (cancellation status) now

            # Update the is_cancelled status in historical_flights if the flight is now cancelled
            # This links our prediction (made when future) to the actual outcome
            if effective_status in ['cancelled', 'canceled']:
                fd.history_db.update_flight_cancellation_status(
                    f_out.get('number'),
                    f_out.get('scheduled_time')[:10],
                    True,
                    flight_id=f_out.get('id'),
                    raw_status=status_raw,
                    status_source='aerodatabox'
                )
                    
        elif local_dt <= tomorrow_end:
            processed_future.append(resp_item)
            # Stats: Future Risk
            future_total += 1
            if is_adverse_weather or inbound_msg or (risk_obj and risk_obj.score >= 40):
                future_risk += 1
            
    # Sort
    processed_historical.sort(key=lambda x: x.scheduled_time, reverse=True)
    processed_future.sort(key=lambda x: x.scheduled_time)

    # 7-Day and 30-Day Stats
    stats_7 = fd.history_db.get_recent_stats(7)
    stats_30 = fd.history_db.get_recent_stats(30)

    stats = Stats(
        reliability_today={"cancelled": today_cancelled, "total": today_total},
        reliability_yesterday={"cancelled": yesterday_cancelled, "total": yesterday_total},
        reliability_7_days=stats_7,
        reliability_30_days=stats_30,
        weather_risk_future={"at_risk": future_risk, "total": future_total}
    )
    
    # Simple Forecast (Next 3 Days)
    # We can extract this from weather_map or just use a few points
    # Let's just grab noon weather for next 3 days
    forecast = []
    for i in range(3):
        target = now_local + timedelta(days=i)
        target = target.replace(hour=12, minute=0, second=0, microsecond=0)
        # Convert to UTC for lookup
        target_utc = target.astimezone(timezone.utc).replace(tzinfo=None)
        
        # Find closest weather point
        w = weather_map.get(target_utc)
        if w:
            forecast.append({
                "day": target.strftime("%a"), # Mon, Tue
                "temp": w.get('temperature_f'),
                "desc": "Snow" if w.get('temperature_f') is not None and w.get('temperature_f') < 32 and w.get('precipitation_probability', 0) > 30 else "Cloudy" # Simple heuristic
            })
            
    return processed_historical, processed_future, stats, forecast

@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    """
    Lightweight health check endpoint for Fly.io, Docker HEALTHCHECK, and UptimeRobot (supports GET & HEAD).
    """
    try:
        checks = {}
        last_flight_sync = None
        try:
            with fd.history_db._get_conn() as conn:
                conn.execute("SELECT 1").fetchone()
                cnt = conn.execute("SELECT COUNT(*) FROM active_flights").fetchone()[0]
            checks["database"] = "ok"
            checks["flights"] = "ok" if cnt > 0 else "warning"
            last_dt = fd.db.get_last_updated()
            last_flight_sync = last_dt.isoformat() if last_dt else None
        except Exception as e:
            logger.error(f"Health check - database error: {e}")
            checks["database"] = "error"
            checks["flights"] = "error"

        if wd.last_weather_fetch:
            time_since_fetch = datetime.now(timezone.utc) - wd.last_weather_fetch
            checks["weather"] = "ok" if time_since_fetch < timedelta(hours=1) else "warning"
        else:
            checks["weather"] = "ok"  # Weather is fetched lazily on dashboard request

        has_errors = any(v == "error" for v in checks.values())
        status = "degraded" if has_errors else "healthy"

        response = {
            "status": status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "last_flight_sync": last_flight_sync,
            "checks": checks
        }

        if has_errors:
            raise HTTPException(status_code=503, detail=response)

        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Health check failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=503,
            detail={
                "status": "unhealthy",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "error": str(e)
            }
        )

def _build_freshness() -> DataFreshness:
    now = datetime.now(timezone.utc)
    last_flight_sync = fd.db.get_last_updated()
    if last_flight_sync:
        if last_flight_sync.tzinfo is None:
            last_flight_sync = last_flight_sync.replace(tzinfo=timezone.utc)
        flight_age_minutes = max(0, int((now - last_flight_sync).total_seconds() / 60))
        last_flight_sync_str = last_flight_sync.isoformat()
    else:
        flight_age_minutes = 9999
        last_flight_sync_str = "Never"

    last_weather_sync = wd.get_last_weather_sync()
    if last_weather_sync:
        if last_weather_sync.tzinfo is None:
            last_weather_sync = last_weather_sync.replace(tzinfo=timezone.utc)
        weather_age_minutes = max(0, int((now - last_weather_sync).total_seconds() / 60))
        last_weather_sync_str = last_weather_sync.isoformat()
    else:
        weather_age_minutes = 9999
        last_weather_sync_str = "Never"

    is_stale = flight_age_minutes > 90 or weather_age_minutes > 60
    return DataFreshness(
        last_flight_sync=last_flight_sync_str,
        last_weather_sync=last_weather_sync_str,
        flight_data_age_minutes=flight_age_minutes,
        weather_data_age_minutes=weather_age_minutes,
        is_stale=is_stale
    )

@app.get("/api/dashboard", response_model=DashboardData)
async def get_dashboard_data(response: Response):
    response.headers["Cache-Control"] = "public, max-age=60, s-maxage=300"
    now = datetime.now(timezone.utc)
    computed_at = dashboard_cache.get("computed_at")
    cache_fresh = bool(
        dashboard_cache["valid"]
        and dashboard_cache["data"]
        and computed_at
        and (now - computed_at).total_seconds() < DASHBOARD_CACHE_TTL_SECONDS
    )

    if cache_fresh:
        logger.debug("Serving dashboard from cache (recomputing freshness & live radar)")
        cached = dashboard_cache["data"]
        cached.data_freshness = _build_freshness()
        try:
            active_window_flights = fd.get_flights(days_back=1, hours_forward=6)
            cached.live_aircraft = adsb_live.match_active_flights(active_window_flights)
        except Exception:
            pass
        return cached

    logger.info("Computing fresh dashboard data")

    try:
        hist, fut, stats, forecast = process_flights()

        # FAA Status (15-min cached single XML fetch)
        sea = faa.get_airport_status("SEA")
        boi = faa.get_airport_status("BOI")

        freshness = _build_freshness()
        last_updated_dt = fd.db.get_last_updated()
        last_updated_iso = last_updated_dt.isoformat() if last_updated_dt else None
        history_range = fd.history_db.get_history_range()

        briefing = wd.get_aviation_briefing() or {}
        puw_brief = briefing.get("KPUW") or {}
        active_runway = pe.determine_active_runway(
            puw_brief.get("wind_gust_knots") if puw_brief.get("wind_gust_knots") is not None else puw_brief.get("wind_speed_knots"),
            puw_brief.get("wind_direction"),
            "KPUW"
        )
        puw_trend = wd.get_puw_trend()
        if puw_trend is not None:
            puw_trend = {**puw_trend, "active_runway": active_runway}
        elif active_runway:
            puw_trend = {"active_runway": active_runway}

        active_window_flights = fd.get_flights(days_back=1, hours_forward=6)
        live_aircraft = adsb_live.match_active_flights(active_window_flights)
        hourly_timeline = wd.get_hourly_timeline(fut, hours=24)

        dashboard_data = DashboardData(
            historical=hist,
            future=fut,
            last_updated=last_updated_iso or "Never",
            faa_status={"SEA": sea, "BOI": boi},
            stats=stats,
            weather_forecast=forecast,
            data_freshness=freshness,
            history_range=history_range,
            aviation_briefing=briefing,
            alternate_airports=wd.get_alternate_airports(),
            puw_trend=puw_trend,
            pirep_summary=wd.get_pirep_summary(),
            hourly_timeline=hourly_timeline,
            live_aircraft=live_aircraft
        )

        dashboard_cache["data"] = dashboard_data
        dashboard_cache["valid"] = True
        dashboard_cache["computed_at"] = datetime.now(timezone.utc)
        logger.info("Dashboard data cached")

        return dashboard_data
    except Exception as e:
        logger.error(f"Error fetching dashboard data: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/refresh")
async def refresh_data():
    """Manual refresh endpoint - bypasses cooldown, forces full sync & invalidates cache"""
    try:
        sync_and_invalidate(full_sync=True, force=True)
        return {"message": "Data refreshed successfully and cache invalidated"}
    except Exception as e:
        logger.error(f"Error refreshing data: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/metrics/calibration")
async def get_calibration_metrics():
    """
    Returns prediction calibration and accuracy metrics.
    Compares predicted risk vs actual cancellation rates to assess model performance.

    This endpoint enables machine learning by showing:
    - How accurate our predictions are overall
    - Whether we're over-predicting or under-predicting
    - Which risk levels are well-calibrated
    - Calibration error (how far off our predictions are)
    """
    try:
        import sqlite3

        conn = sqlite3.connect(fd.history_db.db_path)

        # Overall metrics: Compare all predictions to actual outcomes
        cursor = conn.execute("""
            SELECT
                COUNT(*) as total,
                AVG(hl.predicted_risk) as avg_predicted,
                SUM(hf.is_cancelled) as actual_cancelled
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
        """)

        row = cursor.fetchone()
        total = row[0] or 0
        avg_predicted = row[1] or 0
        actual_cancelled = row[2] or 0
        actual_rate = (actual_cancelled / total * 100) if total > 0 else 0

        # Accuracy calculation (correct predictions)
        # A prediction is "correct" if:
        # - Predicted < 40% AND flight landed (true negative)
        # - Predicted >= 40% AND flight cancelled (true positive)
        cursor = conn.execute("""
            SELECT
                SUM(CASE
                    WHEN (hl.predicted_risk < 40 AND hf.is_cancelled = 0)
                      OR (hl.predicted_risk >= 40 AND hf.is_cancelled = 1)
                    THEN 1 ELSE 0
                END) as correct
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
        """)

        correct = cursor.fetchone()[0] or 0
        accuracy = (correct / total * 100) if total > 0 else 0

        # By risk bucket: Show calibration at different prediction levels
        cursor = conn.execute("""
            SELECT
                CASE
                    WHEN hl.predicted_risk < 10 THEN '0-10%'
                    WHEN hl.predicted_risk < 20 THEN '10-20%'
                    WHEN hl.predicted_risk < 30 THEN '20-30%'
                    WHEN hl.predicted_risk < 40 THEN '30-40%'
                    WHEN hl.predicted_risk < 50 THEN '40-50%'
                    WHEN hl.predicted_risk < 70 THEN '50-70%'
                    ELSE '70-100%'
                END as bucket,
                COUNT(*) as count,
                AVG(hl.predicted_risk) as avg_predicted,
                SUM(hf.is_cancelled) as cancelled
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
            GROUP BY bucket
            ORDER BY MIN(hl.predicted_risk)
        """)

        buckets = []
        for row in cursor.fetchall():
            bucket, count, avg_pred, cancelled = row
            cancelled = cancelled or 0
            actual_rate_bucket = (cancelled / count * 100) if count > 0 else 0
            calibration_error = abs(avg_pred - actual_rate_bucket)

            buckets.append({
                "bucket": bucket,
                "predictions": count,
                "avg_predicted": round(avg_pred, 1),
                "actual_cancelled": cancelled,
                "actual_rate": round(actual_rate_bucket, 1),
                "calibration_error": round(calibration_error, 1)
            })

        conn.close()

        return {
            "overall": {
                "total_predictions": total,
                "accuracy": round(accuracy, 1),
                "avg_predicted_risk": round(avg_predicted, 1),
                "actual_cancellations": actual_cancelled,
                "actual_rate": round(actual_rate, 1),
                "calibration_error": round(abs(avg_predicted - actual_rate), 1)
            },
            "by_risk_bucket": buckets,
            "interpretation": {
                "calibration_error": "Average difference between predicted risk and actual cancellation rate. Lower is better.",
                "accuracy": "Percentage of correct predictions (using 40% threshold). Higher is better.",
                "status": "well_calibrated" if abs(avg_predicted - actual_rate) < 5 else "needs_calibration"
            },
            "generated_at": datetime.now(timezone.utc).isoformat()
        }

    except Exception as e:
        logger.error(f"Error computing calibration metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/metrics/calibration/status")
async def get_calibration_status():
    """
    Returns current calibration factor and how it's computed.
    Shows the system's self-learning status.
    """
    try:
        try:
            from .prediction_engine import PredictionEngine
        except ImportError:
            from prediction_engine import PredictionEngine

        # Create engine to compute current calibration
        engine = PredictionEngine()
        current_factor = engine.calibration_factor

        # Get the data that informed this calibration
        conn = engine.history_db._get_conn()
        cursor = conn.cursor()

        cursor.execute("""
            SELECT
                COUNT(*) as total,
                AVG(hl.predicted_risk) as avg_predicted,
                SUM(CASE WHEN hf.is_cancelled = 1 THEN 1 ELSE 0 END) as actual_cancelled
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
            WHERE hl.predicted_risk IS NOT NULL
        """)

        row = cursor.fetchone()
        total, avg_predicted, actual_cancelled = row if row else (0, 0, 0)

        actual_rate = (actual_cancelled / total * 100) if total > 0 else 0
        ideal_factor = (actual_rate / avg_predicted) if avg_predicted and avg_predicted > 0 else 0

        conn.close()

        return {
            "calibration": {
                "current_factor": round(current_factor, 3),
                "status": "active" if total >= 30 else "learning",
                "data_points": total,
                "required_for_auto": 30
            },
            "performance": {
                "avg_predicted_risk": round(avg_predicted, 1) if avg_predicted else 0,
                "actual_cancellation_rate": round(actual_rate, 1),
                "actual_cancellations": actual_cancelled,
                "over_prediction_ratio": round(avg_predicted / actual_rate, 1) if actual_rate > 0 else None
            },
            "adjustment": {
                "ideal_factor": round(ideal_factor, 3) if ideal_factor > 0 else None,
                "current_factor": round(current_factor, 3),
                "conservative_margin": round((current_factor - ideal_factor) * 100, 1) if ideal_factor > 0 else None,
                "explanation": "Current factor includes safety margin to prevent under-prediction"
            },
            "effect": {
                "example_raw_score": 20,
                "example_calibrated_score": round(20 * current_factor, 1),
                "reduction_pct": round((1 - current_factor) * 100, 0)
            },
            "generated_at": datetime.now(timezone.utc).isoformat()
        }

    except Exception as e:
        logger.error(f"Error getting calibration status: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/metrics/feature-importance")
async def get_feature_importance():
    """
    Analyze which weather factors actually correlate with flight cancellations.

    Returns:
    - Cancellation rates for different weather conditions
    - Feature importance scores (lift above baseline)
    - Recommendations for weight adjustments
    """
    try:
        try:
            from .history_db import HistoryDatabase
        except ImportError:
            from history_db import HistoryDatabase

        history_db = HistoryDatabase()
        analysis = history_db.analyze_feature_importance()

        return {
            **analysis,
            "generated_at": datetime.now(timezone.utc).isoformat()
        }

    except Exception as e:
        logger.error(f"Error analyzing feature importance: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/metrics/performance")
async def get_performance_metrics():
    """
    Performance monitoring dashboard showing prediction accuracy over time.

    Returns:
    - Recent prediction accuracy (7/30 days)
    - Calibration factor evolution
    - False positive/negative rates
    - Accuracy by risk level
    """
    try:
        try:
            from .history_db import HistoryDatabase
            from .prediction_engine import PredictionEngine
        except ImportError:
            from history_db import HistoryDatabase
            from prediction_engine import PredictionEngine

        history_db = HistoryDatabase()
        engine = PredictionEngine()
        conn = history_db._get_conn()
        cursor = conn.cursor()

        # Overall performance
        cursor.execute("""
            SELECT
                COUNT(*) as total,
                AVG(hl.predicted_risk) as avg_predicted,
                SUM(CASE WHEN hf.is_cancelled = 1 THEN 1 ELSE 0 END) as actual_cancelled
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
            WHERE hl.predicted_risk IS NOT NULL
        """)

        overall = cursor.fetchone()
        total_preds = overall[0] or 0
        avg_pred = overall[1] or 0
        actual_canc = overall[2] or 0

        # Accuracy by threshold (40% cutoff)
        cursor.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE
                    WHEN (hl.predicted_risk >= 40 AND hf.is_cancelled = 1)
                        OR (hl.predicted_risk < 40 AND hf.is_cancelled = 0)
                    THEN 1 ELSE 0
                END) as correct,
                SUM(CASE WHEN hl.predicted_risk >= 40 AND hf.is_cancelled = 0 THEN 1 ELSE 0 END) as false_positives,
                SUM(CASE WHEN hl.predicted_risk < 40 AND hf.is_cancelled = 1 THEN 1 ELSE 0 END) as false_negatives
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
            WHERE hl.predicted_risk IS NOT NULL
        """)

        acc = cursor.fetchone()
        accuracy = (acc[1] / acc[0] * 100) if acc[0] > 0 else 0
        false_pos = acc[2] or 0
        false_neg = acc[3] or 0

        # Performance by risk level
        cursor.execute("""
            SELECT
                CASE
                    WHEN hl.predicted_risk < 10 THEN '0-10%'
                    WHEN hl.predicted_risk < 20 THEN '10-20%'
                    WHEN hl.predicted_risk < 40 THEN '20-40%'
                    WHEN hl.predicted_risk < 70 THEN '40-70%'
                    ELSE '70-100%'
                END as risk_bucket,
                COUNT(*) as predictions,
                AVG(hl.predicted_risk) as avg_risk,
                SUM(CASE WHEN hf.is_cancelled = 1 THEN 1 ELSE 0 END) as cancelled,
                ROUND(SUM(CASE WHEN hf.is_cancelled = 1 THEN 1 ELSE 0 END) * 100.0 / COUNT(*), 1) as actual_rate
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
            WHERE hl.predicted_risk IS NOT NULL
            GROUP BY risk_bucket
            ORDER BY avg_risk
        """)

        by_risk_level = []
        for row in cursor.fetchall():
            by_risk_level.append({
                "risk_bucket": row[0],
                "predictions": row[1],
                "avg_predicted": round(row[2], 1),
                "actual_cancelled": row[3],
                "actual_rate": row[4] or 0
            })

        # Recent performance (last 30 days)
        from datetime import timedelta
        cutoff_30 = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')

        cursor.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE
                    WHEN (hl.predicted_risk >= 40 AND hf.is_cancelled = 1)
                        OR (hl.predicted_risk < 40 AND hf.is_cancelled = 0)
                    THEN 1 ELSE 0
                END) as correct
            FROM history_log hl
            JOIN historical_flights hf
                ON hl.number = hf.flight_number
                AND substr(hl.scheduled_time, 1, 10) = hf.flight_date
            WHERE hl.predicted_risk IS NOT NULL
                AND substr(hf.flight_date, 1, 10) >= ?
        """, (cutoff_30,))

        recent = cursor.fetchone()
        recent_accuracy = (recent[1] / recent[0] * 100) if recent[0] > 0 else 0

        conn.close()

        return {
            "overall": {
                "total_predictions": total_preds,
                "accuracy": round(accuracy, 1),
                "avg_predicted_risk": round(avg_pred, 1),
                "actual_cancellations": actual_canc,
                "actual_rate": round((actual_canc / total_preds * 100), 1) if total_preds > 0 else 0
            },
            "recent_30_days": {
                "total_predictions": recent[0],
                "accuracy": round(recent_accuracy, 1)
            },
            "error_analysis": {
                "false_positives": false_pos,
                "false_negatives": false_neg,
                "false_positive_rate": round((false_pos / total_preds * 100), 1) if total_preds > 0 else 0,
                "false_negative_rate": round((false_neg / total_preds * 100), 1) if total_preds > 0 else 0
            },
            "by_risk_level": by_risk_level,
            "calibration": {
                "current_factor": round(engine.calibration_factor, 3),
                "status": "active" if total_preds >= 30 else "learning"
            },
            "generated_at": datetime.now(timezone.utc).isoformat()
        }

    except Exception as e:
        logger.error(f"Error getting performance metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/metrics/update-weights")
async def update_prediction_weights(min_samples: int = 50):
    """
    Update prediction scoring weights based on feature importance analysis.

    This endpoint triggers the self-learning weight adjustment system that:
    - Analyzes which weather factors correlate with actual cancellations
    - Adjusts scoring weights based on historical data
    - Saves learned weights for future predictions

    Args:
        min_samples: Minimum flights required before adjusting (default: 50)

    Returns:
        Status and details of weight adjustment
    """
    try:
        engine = PredictionEngine()
        result = engine.update_weights_from_feature_importance(min_samples=min_samples)

        return {
            **result,
            "generated_at": datetime.now(timezone.utc).isoformat()
        }

    except Exception as e:
        logger.error(f"Error updating weights: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/metrics/current-weights")
async def get_current_weights():
    """
    Get the current prediction scoring weights.

    Returns:
        Current weights with adjustment factors and training metadata
    """
    try:
        import json
        import os

        weights_path = "/data/learned_weights.json" if os.path.exists("/data") and os.path.exists("/data/learned_weights.json") else os.path.join(os.path.dirname(__file__), 'learned_weights.json')

        if os.path.exists(weights_path):
            with open(weights_path, 'r') as f:
                weights_config = json.load(f)
                return {
                    **weights_config,
                    "status": "loaded"
                }
        else:
            # Return default weights
            engine = PredictionEngine()
            return {
                "status": "default",
                "weights": engine._get_default_weights(),
                "message": "Using default weights (no learned weights file found)"
            }

    except Exception as e:
        logger.error(f"Error getting current weights: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/monthly-stats")
async def get_monthly_statistics(response: Response):
    """
    Returns monthly statistics from historical flight data.
    """
    response.headers["Cache-Control"] = "public, max-age=60, s-maxage=300"
    # Check cache first
    if monthly_stats_cache["valid"] and monthly_stats_cache["data"]:
        logger.debug("Serving monthly stats from cache")
        return monthly_stats_cache["data"]

    logger.info("Computing fresh monthly statistics")

    try:
        try:
            from .history_db import HistoryDatabase
        except ImportError:
            from history_db import HistoryDatabase

        history_db = HistoryDatabase()
        stats = history_db.get_monthly_statistics()

        result = {"monthly_stats": stats}

        # Cache the result
        monthly_stats_cache["data"] = result
        monthly_stats_cache["valid"] = True
        logger.info("Monthly stats cached")

        return result
    except Exception as e:
        logger.error(f"Error fetching monthly statistics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/bts-monthly-stats")
async def get_bts_monthly_statistics(response: Response):
    """
    Returns BTS (Bureau of Transportation Statistics) monthly statistics for KPUW.
    Includes delay cause breakdown and historical cancellation rates (2020-2025).
    BTS data is static, so cached indefinitely until server restart.
    """
    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=3600"
    # Check cache first - BTS data never changes, so cache forever
    if bts_stats_cache["valid"] and bts_stats_cache["data"]:
        logger.debug("Serving BTS stats from cache")
        return bts_stats_cache["data"]

    logger.info("Loading BTS statistics (first time)")

    try:
        try:
            from .ingest_bts_data import BTSDataIngester
        except ImportError:
            from ingest_bts_data import BTSDataIngester

        ingester = BTSDataIngester()
        stats = ingester.get_monthly_stats()
        overall_breakdown = ingester.get_delay_cause_breakdown()

        result = {
            "bts_stats": stats,
            "overall_delay_breakdown": overall_breakdown,
            "data_range": {
                "start": f"{stats[-1]['year']}-{stats[-1]['month']:02d}" if stats else None,
                "end": f"{stats[0]['year']}-{stats[0]['month']:02d}" if stats else None,
                "total_months": len(stats)
            }
        }

        # Cache the result (BTS data is static)
        bts_stats_cache["data"] = result
        bts_stats_cache["valid"] = True
        logger.info("BTS stats cached (static data)")

        return result
    except Exception as e:
        logger.error(f"Error fetching BTS statistics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/admin/stats")
async def get_admin_stats():
    """
    Admin endpoint - Returns comprehensive database statistics and health metrics.
    Easter egg endpoint for database inspection.
    """
    try:
        conn = fd.history_db._get_conn()
        cursor = conn.cursor()

        # Total flights
        cursor.execute("SELECT COUNT(*) FROM historical_flights")
        total_flights = cursor.fetchone()[0]

        # Flights with complete multi-airport weather
        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE puw_visibility_miles IS NOT NULL
            AND origin_visibility_miles IS NOT NULL
            AND dest_visibility_miles IS NOT NULL
        """)
        complete_weather = cursor.fetchone()[0]

        # Flights missing weather data
        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE puw_visibility_miles IS NULL
            OR origin_visibility_miles IS NULL
            OR dest_visibility_miles IS NULL
        """)
        missing_weather = cursor.fetchone()[0]

        # Cancelled vs completed flights
        cursor.execute("SELECT COUNT(*) FROM historical_flights WHERE is_cancelled = 1")
        cancelled = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM historical_flights WHERE is_cancelled = 0")
        completed = cursor.fetchone()[0]

        # Date range
        cursor.execute("SELECT MIN(flight_date), MAX(flight_date) FROM historical_flights")
        date_range = cursor.fetchone()

        # Weather condition breakdown (flights with multi-airport weather)
        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE puw_visibility_miles IS NOT NULL
            AND puw_visibility_miles < 1.0
        """)
        low_vis_puw = cursor.fetchone()[0]

        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE puw_visibility_miles IS NOT NULL
            AND puw_wind_speed_knots > 30
        """)
        high_wind_puw = cursor.fetchone()[0]

        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE puw_temp_f IS NOT NULL
            AND puw_temp_f < 32
        """)
        freezing_puw = cursor.fetchone()[0]

        # Origin airport weather breakdown
        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE origin_visibility_miles IS NOT NULL
            AND origin_visibility_miles < 1.0
        """)
        low_vis_origin = cursor.fetchone()[0]

        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE origin_wind_speed_knots IS NOT NULL
            AND origin_wind_speed_knots > 30
        """)
        high_wind_origin = cursor.fetchone()[0]

        # Destination airport weather breakdown
        cursor.execute("""
            SELECT COUNT(*) FROM historical_flights
            WHERE dest_visibility_miles IS NOT NULL
            AND dest_visibility_miles < 1.0
        """)
        low_vis_dest = cursor.fetchone()[0]

        # Flights by route
        cursor.execute("""
            SELECT origin_airport, dest_airport, COUNT(*) as count
            FROM historical_flights
            GROUP BY origin_airport, dest_airport
            ORDER BY count DESC
        """)
        routes = cursor.fetchall()

        conn.close()

        return {
            "database_stats": {
                "total_flights": total_flights,
                "complete_weather_data": complete_weather,
                "missing_weather_data": missing_weather,
                "completion_percentage": round((complete_weather / total_flights * 100) if total_flights > 0 else 0, 2),
                "cancelled_flights": cancelled,
                "completed_flights": completed,
                "cancellation_rate": round((cancelled / total_flights * 100) if total_flights > 0 else 0, 2),
                "date_range": {
                    "earliest": date_range[0] if date_range[0] else None,
                    "latest": date_range[1] if date_range[1] else None
                }
            },
            "weather_conditions": {
                "puw": {
                    "low_visibility": low_vis_puw,
                    "high_winds": high_wind_puw,
                    "freezing_temps": freezing_puw
                },
                "origin_airports": {
                    "low_visibility": low_vis_origin,
                    "high_winds": high_wind_origin
                },
                "destination_airports": {
                    "low_visibility": low_vis_dest
                }
            },
            "routes": [
                {
                    "origin": r[0],
                    "destination": r[1],
                    "flights": r[2]
                }
                for r in routes
            ],
            "api_usage": fd.history_db.get_api_usage(days=7),
            "sync_status": {
                "last_quick_sync": fd.history_db.get_metadata("last_quick_sync"),
                "last_full_sync": fd.history_db.get_metadata("last_full_sync"),
                "last_updated": fd.history_db.get_metadata("last_updated"),
                "last_maintenance": fd.history_db.get_metadata("last_maintenance"),
                "calibration_factor": round(pe.calibration_factor, 3)
            }
        }
    except Exception as e:
        logger.error(f"Error fetching admin stats: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/admin/database")
async def get_full_database(limit: int = 1000, offset: int = 0):
    """
    Admin endpoint - Returns paginated full database with all weather data.
    Shows multi-airport weather if backfilled.
    """
    try:
        conn = fd.history_db._get_conn()
        cursor = conn.cursor()

        # Get total count
        cursor.execute("SELECT COUNT(*) FROM historical_flights")
        total = cursor.fetchone()[0]

        # Get paginated data with ALL columns
        cursor.execute("""
            SELECT
                flight_number, flight_date, is_cancelled,
                origin_airport, dest_airport,
                puw_visibility_miles, puw_wind_speed_knots, puw_wind_direction,
                puw_temp_f, puw_weather_code,
                origin_visibility_miles, origin_wind_speed_knots, origin_wind_direction,
                origin_temp_f, origin_weather_code,
                dest_visibility_miles, dest_wind_speed_knots, dest_wind_direction,
                dest_temp_f, dest_weather_code
            FROM historical_flights
            ORDER BY flight_date DESC
            LIMIT ? OFFSET ?
        """, (limit, offset))

        rows = cursor.fetchall()
        conn.close()

        flights = []
        for row in rows:
            flight = {
                "flight_number": row[0],
                "flight_date": row[1],
                "is_cancelled": bool(row[2]),
                "origin_airport": row[3],
                "dest_airport": row[4],
                "multi_airport_weather": {
                    "KPUW": {
                        "visibility_miles": row[5],
                        "wind_speed_knots": row[6],
                        "wind_direction": row[7],
                        "temperature_f": row[8],
                        "weather_code": row[9]
                    } if row[5] is not None else None,
                    row[3]: {
                        "visibility_miles": row[10],
                        "wind_speed_knots": row[11],
                        "wind_direction": row[12],
                        "temperature_f": row[13],
                        "weather_code": row[14]
                    } if row[10] is not None and row[3] else None,
                    row[4]: {
                        "visibility_miles": row[15],
                        "wind_speed_knots": row[16],
                        "wind_direction": row[17],
                        "temperature_f": row[18],
                        "weather_code": row[19]
                    } if row[15] is not None and row[4] else None
                }
            }
            flights.append(flight)

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "flights": flights
        }
    except Exception as e:
        logger.error(f"Error fetching full database: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

class AdsbSighting(BaseModel):
    flight_ident: str
    hex: Optional[str] = None
    reg: Optional[str] = None
    seen_at: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt_baro: Optional[float] = None
    ground_speed: Optional[float] = None
    event_type: Optional[str] = "observed"

class AdsbIngestPayload(BaseModel):
    sightings: List[AdsbSighting]

@app.post("/api/adsb/sightings")
async def ingest_adsb_sightings(
    payload: AdsbIngestPayload,
    x_adsb_token: Optional[str] = Header(default=None)
):
    """
    Authenticated endpoint for a local ADS-B collector (e.g. Raspberry Pi running readsb/tar1090)
    to push observed aircraft sightings near PUW, providing zero-cost ground-truth verification.
    """
    expected_token = os.getenv("ADSB_INGEST_TOKEN")
    if not expected_token:
        raise HTTPException(status_code=503, detail="ADSB_INGEST_TOKEN is not configured on server")
    if not x_adsb_token or not hmac.compare_digest(x_adsb_token, expected_token):
        raise HTTPException(status_code=401, detail="Invalid ADS-B ingest token")

    items = [s.dict() for s in payload.sightings]
    inserted = fd.history_db.record_adsb_sightings(items)
    fd.history_db.increment_api_usage("adsb", 1)

    # Immediately confirm matching active flights whose status is unconfirmed/scheduled in the past
    now = datetime.now(timezone.utc)
    confirmed = 0
    for f in fd.db.get_all_flights():
        sched_dt = fd._parse_iso_dt(f.get('scheduled_time_str'))
        if not sched_dt or sched_dt > now + timedelta(minutes=30):
            continue
        status_lower = (f.get('status') or '').lower()
        if status_lower in ('unknown', 'expected', 'scheduled', 'canceleduncertain', 'cancelleduncertain'):
            match = fd.history_db.find_adsb_match(f.get('number'), f.get('aircraft_reg'), sched_dt)
            if match:
                inferred = 'Landed' if f.get('type') == 'arrival' else 'Departed'
                f['status'] = inferred
                fd.db.upsert_flights([f])
                fd.history_db.upsert_historical_flight_outcome(
                    f, is_cancelled=False, raw_status=inferred, status_source='adsb'
                )
                confirmed += 1

    if confirmed > 0:
        invalidate_dashboard_cache()

    return {"inserted": inserted, "flights_confirmed": confirmed}

# Mount Static Files (Frontend)
# Must be after API routes to avoid conflict
frontend_dist = os.path.join(os.path.dirname(__file__), "../frontend/dist")
if os.path.exists(frontend_dist):
    app.mount("/assets", StaticFiles(directory=os.path.join(frontend_dist, "assets")), name="assets")

NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}

@app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
async def serve_spa(full_path: str):
    # API routes are already handled above.
    if full_path.startswith("api"):
        raise HTTPException(status_code=404, detail="API endpoint not found")

    cleaned_path = full_path.lstrip("/")

    # Try to serve static files first (favicon, sitemap, robots.txt, manifest, etc.)
    static_file_path = os.path.join(frontend_dist, cleaned_path)
    if cleaned_path and os.path.isfile(static_file_path):
        if cleaned_path == "index.html":
            return FileResponse(static_file_path, headers=NO_CACHE_HEADERS)
        return FileResponse(static_file_path)

    # Otherwise serve index.html for SPA routing (never cache so hashed assets stay aligned after deploy)
    index_path = os.path.join(frontend_dist, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path, headers=NO_CACHE_HEADERS)
    return {"message": "Frontend not built. Run 'npm run build' in frontend/"}
