import requests
from datetime import datetime, timedelta, timezone
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

# Handle both relative and absolute imports
try:
    from .metar_data import METARDataSource
except ImportError:
    from metar_data import METARDataSource

logger = logging.getLogger(__name__)

class WeatherData:
    WEATHER_CACHE_TTL_SECONDS = 900  # 15 minutes

    # Airport configurations with coordinates
    AIRPORTS = {
        "KPUW": {"lat": 46.7438, "lon": -117.1096, "name": "Pullman-Moscow"},
        "KSEA": {"lat": 47.4502, "lon": -122.3088, "name": "Seattle-Tacoma"},
        "KBOI": {"lat": 43.5644, "lon": -116.2228, "name": "Boise"},
        "KGEG": {"lat": 47.6199, "lon": -117.5338, "name": "Spokane Intl", "drive_minutes": 90, "distance_miles": 75},
        "KLWS": {"lat": 46.3745, "lon": -117.0154, "name": "Lewiston", "drive_minutes": 40, "distance_miles": 32},
    }
    ALTERNATE_AIRPORTS = ("KGEG", "KLWS")

    def __init__(self, usage_callback=None):
        # Legacy single-location support (for KPUW)
        self.lat = self.AIRPORTS["KPUW"]["lat"]
        self.lon = self.AIRPORTS["KPUW"]["lon"]

        self.history_url = "https://archive-api.open-meteo.com/v1/archive"
        self.forecast_url = "https://api.open-meteo.com/v1/forecast"
        self.last_weather_fetch = None
        self.weather_cache = {}  # Cache by airport code
        self.aviation_briefing = {}  # Latest METAR/TAF briefing by airport code
        self.alternate_airports = {}  # GEG/LWS backup comparison
        self.puw_trend = None
        self.pirep_summary = None
        self.usage_callback = usage_callback
        self._cache_lock = threading.Lock()

        # METAR/TAF data source for current & aviation forecast conditions
        self.metar_source = METARDataSource(usage_callback=usage_callback)

    def get_weather_for_airport(self, airport_code, past_days=7, forecast_days=3, metar_weather=None, taf_data=None, overlay_live=False):
        """
        Fetch weather for a single airport from Open-Meteo, optionally overlaying
        pre-fetched METAR/TAF data.
        """
        if airport_code not in self.AIRPORTS:
            logger.warning(f"Unknown airport code: {airport_code}")
            return {}

        airport = self.AIRPORTS[airport_code]
        weather_map = {}

        try:
            params = {
                "latitude": airport["lat"],
                "longitude": airport["lon"],
                # Request comprehensive weather data
                "hourly": "visibility,wind_speed_10m,wind_direction_10m,wind_gusts_10m,weather_code,temperature_2m,precipitation,snowfall,snow_depth,cloud_cover,relative_humidity_2m,surface_pressure",
                "wind_speed_unit": "kn",
                "temperature_unit": "fahrenheit",
                "precipitation_unit": "inch",
                "timezone": "UTC",
                "past_days": past_days,
                "forecast_days": forecast_days
            }

            if self.usage_callback:
                self.usage_callback("open_meteo", 1)
            response = requests.get(self.forecast_url, params=params, timeout=20)
            response.raise_for_status()
            data = response.json()

            if 'hourly' in data:
                hourly = data['hourly']
                times = hourly['time']
                vis = hourly.get('visibility', [])
                wind = hourly.get('wind_speed_10m', [])
                wind_dir = hourly.get('wind_direction_10m', [])
                wind_gust = hourly.get('wind_gusts_10m', [])
                temp = hourly.get('temperature_2m', [])
                codes = hourly.get('weather_code', [])
                precip = hourly.get('precipitation', [])
                snowfall = hourly.get('snowfall', [])
                snow_depth = hourly.get('snow_depth', [])
                cloud_cover = hourly.get('cloud_cover', [])
                humidity = hourly.get('relative_humidity_2m', [])
                pressure = hourly.get('surface_pressure', [])

                logger.info(f"Fetched {len(times)} hours of weather for {airport_code}")

                for i, t_str in enumerate(times):
                    dt = datetime.fromisoformat(t_str).replace(tzinfo=timezone.utc)
                    # Convert visibility to miles
                    # IMPORTANT: When precipitation_unit='inch', Open-Meteo returns visibility in FEET, not meters!
                    vis_miles = (vis[i] / 5280) if (i < len(vis) and vis[i] is not None) else None

                    weather_map[dt] = {
                        "visibility_miles": vis_miles,
                        "wind_speed_knots": wind[i] if i < len(wind) else None,
                        "wind_direction": wind_dir[i] if i < len(wind_dir) else None,
                        "temperature_f": temp[i] if i < len(temp) else None,
                        "weather_code": codes[i] if i < len(codes) else None,
                        "wind_gust_knots": wind_gust[i] if i < len(wind_gust) else None,
                        "precipitation_in": precip[i] if i < len(precip) else None,
                        "snow_depth_in": (snow_depth[i] / 2.54) if (i < len(snow_depth) and snow_depth[i] is not None) else None,
                        "cloud_cover_pct": cloud_cover[i] if i < len(cloud_cover) else None,
                        "humidity_pct": humidity[i] if i < len(humidity) else None,
                        "pressure_mb": pressure[i] if i < len(pressure) else None,
                        "conditions": self._get_conditions_from_code(codes[i] if i < len(codes) else None),
                        "source": "OpenMeteo"
                    }

            logger.info(f"Fetched comprehensive weather for {airport_code} ({airport['name']}): {len(weather_map)} hours")

        except requests.exceptions.RequestException as e:
            logger.error(f"Network error fetching weather for {airport_code}: {e}")
        except Exception as e:
            logger.error(f"Error fetching weather for {airport_code}: {e}", exc_info=True)

        # Overlay TAF on future hours first, then METAR on current hour
        if overlay_live:
            if metar_weather is None:
                metar_weather = self.metar_source.get_current_metar([airport_code]).get(airport_code)
            if taf_data is None:
                taf_data = self.metar_source.get_current_taf([airport_code]).get(airport_code)

        if taf_data:
            weather_map = self._overlay_taf_data(airport_code, weather_map, taf_data)
        if metar_weather:
            weather_map = self._overlay_metar_data(airport_code, weather_map, metar_weather=metar_weather)

        if not weather_map:
            logger.warning(f"No weather data available for {airport_code} after all fetch attempts")

        return weather_map

    def _overlay_taf_data(self, airport_code, open_meteo_weather, taf_data):
        """
        Overlay official NWS Terminal Aerodrome Forecast (TAF) onto future Open-Meteo hours.
        Retains Open-Meteo temp, precip, snow_depth, humidity, and pressure while replacing
        aviation-critical ceiling, flight category, wind/gusts, wind shear, and restricted visibility.
        """
        if not open_meteo_weather or not taf_data or not taf_data.get('periods'):
            return open_meteo_weather

        now_utc = datetime.now(timezone.utc)
        periods = taf_data['periods']
        # Primary periods (BASE, FM, BECMG) and PROB/TEMPO overlays
        primary_periods = [p for p in periods if p.get('change_type') not in ('PROB', 'TEMPO')]
        hazard_periods = [p for p in periods if p.get('change_type') in ('PROB', 'TEMPO')]

        overlaid_count = 0
        for dt, base_data in list(open_meteo_weather.items()):
            if dt <= now_utc - timedelta(minutes=30):
                continue  # Don't overwrite historical hours with TAF

            # Find matching primary TAF period
            matched = None
            for p in primary_periods:
                if p['time_from'] <= dt < p['time_to']:
                    matched = p
            if not matched:
                continue

            updated = base_data.copy()
            if matched.get('ceiling_ft') is not None:
                updated['ceiling_ft'] = matched['ceiling_ft']
            if matched.get('flight_category'):
                updated['flight_category'] = matched['flight_category']
            if matched.get('wind_speed_knots') is not None:
                updated['wind_speed_knots'] = matched['wind_speed_knots']
            if matched.get('wind_direction') is not None:
                updated['wind_direction'] = matched['wind_direction']
            if matched.get('wind_gust_knots') is not None:
                updated['wind_gust_knots'] = matched['wind_gust_knots']
            if matched.get('wind_shear_kts') is not None:
                updated['wind_shear_kts'] = matched['wind_shear_kts']
            if matched.get('conditions'):
                updated['conditions'] = matched['conditions']

            # Use TAF visibility when TAF reports restricted visibility (< 6 SM, e.g. fog/mist/snow)
            # because NWS TAF forecasters capture local Palouse fog much better than grid models
            taf_vis = matched.get('visibility_miles')
            if taf_vis is not None and taf_vis < 6.0:
                updated['visibility_miles'] = taf_vis

            # Check if a PROB30/TEMPO period lowers visibility or ceiling further in this hour
            for hp in hazard_periods:
                if hp['time_from'] <= dt < hp['time_to']:
                    hp_vis = hp.get('visibility_miles')
                    hp_ceil = hp.get('ceiling_ft')
                    if hp_vis is not None and (updated.get('visibility_miles') is None or hp_vis < updated['visibility_miles']):
                        if hp_vis < 3.0:
                            updated['visibility_miles'] = hp_vis
                    if hp_ceil is not None and (updated.get('ceiling_ft') is None or hp_ceil < updated['ceiling_ft']):
                        updated['ceiling_ft'] = hp_ceil
                        updated['flight_category'] = self.metar_source._derive_flight_category(
                            updated.get('ceiling_ft'), updated.get('visibility_miles')
                        )

            updated['source'] = 'TAF+OpenMeteo'
            open_meteo_weather[dt] = updated
            overlaid_count += 1

        if overlaid_count:
            logger.info(f"Overlaid TAF forecast onto {overlaid_count} future hours for {airport_code}")
        return open_meteo_weather

    def _overlay_metar_data(self, airport_code, open_meteo_weather, metar_weather=None):
        """
        Overlay METAR observations on top of Open-Meteo/TAF data for current conditions.
        """
        if not open_meteo_weather:
            return open_meteo_weather

        try:
            if metar_weather is None:
                metar_data = self.metar_source.get_current_metar([airport_code])
                metar_weather = metar_data.get(airport_code)

            if not metar_weather:
                logger.debug(f"No METAR data available for {airport_code}, using Open-Meteo/TAF only")
                return open_meteo_weather

            obs_time = metar_weather.get('observation_time')
            if not self.metar_source.is_metar_recent(obs_time):
                logger.warning(f"METAR for {airport_code} is stale, using Open-Meteo only")
                return open_meteo_weather

            obs_dt = datetime.fromisoformat(obs_time.replace('Z', '+00:00'))
            closest_hour = min(open_meteo_weather.keys(), key=lambda dt: abs((dt - obs_dt).total_seconds()))

            if closest_hour in open_meteo_weather:
                current_data = open_meteo_weather[closest_hour].copy()
                if metar_weather.get('visibility_miles') is not None:
                    current_data['visibility_miles'] = metar_weather['visibility_miles']
                if metar_weather.get('wind_speed_knots') is not None:
                    current_data['wind_speed_knots'] = metar_weather['wind_speed_knots']
                if metar_weather.get('wind_direction') is not None:
                    current_data['wind_direction'] = metar_weather['wind_direction']
                if metar_weather.get('wind_gust_knots') is not None:
                    current_data['wind_gust_knots'] = metar_weather['wind_gust_knots']
                if metar_weather.get('temperature_f') is not None:
                    current_data['temperature_f'] = metar_weather['temperature_f']
                if metar_weather.get('conditions'):
                    current_data['conditions'] = metar_weather['conditions']
                if metar_weather.get('ceiling_ft') is not None:
                    current_data['ceiling_ft'] = metar_weather['ceiling_ft']
                if metar_weather.get('flight_category'):
                    current_data['flight_category'] = metar_weather['flight_category']
                if metar_weather.get('temp_dewpoint_spread_f') is not None:
                    current_data['temp_dewpoint_spread_f'] = metar_weather['temp_dewpoint_spread_f']
                if metar_weather.get('humidity_pct') is not None:
                    current_data['humidity_pct'] = metar_weather['humidity_pct']
                if metar_weather.get('pressure_mb') is not None:
                    current_data['pressure_mb'] = metar_weather['pressure_mb']
                current_data['source'] = 'METAR'

                open_meteo_weather[closest_hour] = current_data
                logger.info(
                    f"Overlaid METAR for {airport_code} at {closest_hour}: "
                    f"{current_data.get('flight_category')} vis={current_data.get('visibility_miles')}mi, ceil={current_data.get('ceiling_ft')}ft"
                )

        except Exception as e:
            logger.error(f"Error overlaying METAR data for {airport_code}: {e}")

        return open_meteo_weather

    def get_weather_for_multiple_airports(self, airport_codes, past_days=7, forecast_days=3, force_refresh=False):
        """
        Fetch weather for multiple airports in parallel with 15-minute TTL cache
        and batched NOAA METAR + TAF calls (2 NOAA requests total instead of 6+).
        """
        now_utc = datetime.now(timezone.utc)
        with self._cache_lock:
            if (
                not force_refresh
                and self.last_weather_fetch
                and (now_utc - self.last_weather_fetch).total_seconds() < self.WEATHER_CACHE_TTL_SECONDS
                and all(code in self.weather_cache for code in airport_codes)
            ):
                logger.debug("Serving multi-airport weather from 15-minute cache")
                return self.weather_cache

        # Batch fetch METAR and TAF (include GEG & LWS in same NOAA call -> 0 extra calls)
        # plus 3h PUW trend & nearby PIREPs in parallel with Open-Meteo
        metar_by_airport = {}
        taf_by_airport = {}
        weather_by_airport = {}
        puw_trend = None
        pirep_summary = None
        noaa_codes = list(set(airport_codes) | set(self.ALTERNATE_AIRPORTS))

        with ThreadPoolExecutor(max_workers=len(airport_codes) + 4) as executor:
            metar_future = executor.submit(self.metar_source.get_current_metar, noaa_codes)
            taf_future = executor.submit(self.metar_source.get_current_taf, noaa_codes)
            trend_future = executor.submit(self.metar_source.get_metar_trend, "KPUW", 3)
            pirep_future = executor.submit(self.metar_source.get_nearby_pireps, "KPUW", 100)
            om_futures = {
                executor.submit(self.get_weather_for_airport, code, past_days, forecast_days, None, None, False): code
                for code in airport_codes
            }

            try:
                metar_by_airport = metar_future.result() or {}
            except Exception as e:
                logger.error(f"Batched METAR fetch failed: {e}")

            try:
                taf_by_airport = taf_future.result() or {}
            except Exception as e:
                logger.error(f"Batched TAF fetch failed: {e}")

            try:
                puw_trend = trend_future.result()
            except Exception as e:
                logger.error(f"PUW trend fetch failed: {e}")

            try:
                pirep_summary = pirep_future.result()
            except Exception as e:
                logger.error(f"PIREP fetch failed: {e}")

            for future in as_completed(om_futures):
                airport_code = om_futures[future]
                try:
                    weather_map = future.result()
                    taf_data = taf_by_airport.get(airport_code)
                    metar_data = metar_by_airport.get(airport_code)
                    if taf_data:
                        weather_map = self._overlay_taf_data(airport_code, weather_map, taf_data)
                    if metar_data:
                        weather_map = self._overlay_metar_data(airport_code, weather_map, metar_weather=metar_data)
                    weather_by_airport[airport_code] = weather_map
                except Exception as e:
                    logger.error(f"Failed to fetch weather for {airport_code}: {e}")
                    weather_by_airport[airport_code] = {}

        # Update aviation briefing summary for frontend
        briefing = {}
        for code in airport_codes:
            m = metar_by_airport.get(code)
            t = taf_by_airport.get(code)
            if m or t:
                briefing[code] = {
                    "airport_name": self.AIRPORTS.get(code, {}).get("name", code),
                    "flight_category": m.get("flight_category") if m else None,
                    "visibility_miles": m.get("visibility_miles") if m else None,
                    "ceiling_ft": m.get("ceiling_ft") if m else None,
                    "wind_speed_knots": m.get("wind_speed_knots") if m else None,
                    "wind_gust_knots": m.get("wind_gust_knots") if m else None,
                    "wind_direction": m.get("wind_direction") if m else None,
                    "temperature_f": m.get("temperature_f") if m else None,
                    "conditions": m.get("conditions") if m else None,
                    "observation_time": m.get("observation_time") if m else None,
                    "raw_metar": m.get("raw_metar") if m else None,
                    "raw_taf": t.get("raw_taf") if t else None,
                }

        # Build alternate airports comparison (KGEG & KLWS)
        cat_rank = {"LIFR": 0, "IFR": 1, "MVFR": 2, "VFR": 3}
        puw_metar = metar_by_airport.get("KPUW") or {}
        puw_cat_rank = cat_rank.get((puw_metar.get("flight_category") or "").upper(), 2)
        alternates = {}
        for alt_code in self.ALTERNATE_AIRPORTS:
            m = metar_by_airport.get(alt_code)
            t = taf_by_airport.get(alt_code)
            meta = self.AIRPORTS.get(alt_code, {})
            if not (m or t):
                continue
            alt_cat = (m.get("flight_category") if m else None) or "UNKNOWN"
            alt_rank = cat_rank.get(alt_cat.upper(), 2)
            if alt_cat.upper() == "VFR" and puw_cat_rank < 3:
                comp = "Clear VFR — stronger backup option"
            elif alt_rank > puw_cat_rank:
                comp = "Better conditions than PUW"
            elif alt_rank < puw_cat_rank:
                comp = "Worse than PUW right now"
            else:
                comp = "Similar category to PUW"

            alternates[alt_code] = {
                "airport_name": meta.get("name", alt_code),
                "drive_minutes": meta.get("drive_minutes"),
                "distance_miles": meta.get("distance_miles"),
                "flight_category": m.get("flight_category") if m else None,
                "visibility_miles": m.get("visibility_miles") if m else None,
                "ceiling_ft": m.get("ceiling_ft") if m else None,
                "wind_speed_knots": m.get("wind_speed_knots") if m else None,
                "wind_gust_knots": m.get("wind_gust_knots") if m else None,
                "temperature_f": m.get("temperature_f") if m else None,
                "conditions": m.get("conditions") if m else None,
                "comparison_note": comp,
                "raw_metar": m.get("raw_metar") if m else None,
                "raw_taf": t.get("raw_taf") if t else None,
            }

        with self._cache_lock:
            self.weather_cache = weather_by_airport
            self.aviation_briefing = briefing
            self.alternate_airports = alternates
            self.puw_trend = puw_trend
            self.pirep_summary = pirep_summary
            self.last_weather_fetch = datetime.now(timezone.utc)

        return weather_by_airport

    def get_aviation_briefing(self):
        return self.aviation_briefing

    def get_alternate_airports(self):
        return self.alternate_airports

    def get_puw_trend(self):
        return self.puw_trend

    def get_pirep_summary(self):
        return self.pirep_summary

    def get_hourly_timeline(self, future_flights=None, hours=24):
        """
        Build a clean 24-hour PUW hourly aviation forecast strip (in America/Los_Angeles time)
        with upcoming flights pinned onto their corresponding hour buckets.
        """
        from dateutil import tz as dateutil_tz
        puw_map = self.weather_cache.get("KPUW", {})
        if not puw_map:
            return []

        puw_tz = dateutil_tz.gettz("America/Los_Angeles")
        now_utc = datetime.now(timezone.utc)
        start_hour_utc = now_utc.replace(minute=0, second=0, microsecond=0)

        # Map future flights to their rounded UTC hour
        flights_by_hour = {}
        for f in (future_flights or []):
            sched_str = f.scheduled_time if hasattr(f, "scheduled_time") else f.get("scheduled_time")
            if not sched_str:
                continue
            try:
                dt = datetime.fromisoformat(str(sched_str).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt_utc = dt.astimezone(timezone.utc)
                rounded = dt_utc.replace(minute=0, second=0, microsecond=0)
                if dt_utc.minute >= 30:
                    rounded = rounded + timedelta(hours=1)
                num = f.number if hasattr(f, "number") else f.get("number")
                ftype = f.type if hasattr(f, "type") else f.get("type")
                origin = f.origin if hasattr(f, "origin") else f.get("origin")
                dest = f.destination if hasattr(f, "destination") else f.get("destination")
                local_t = f.local_time_str if hasattr(f, "local_time_str") else f.get("local_time_str")
                rscore = f.risk_score if hasattr(f, "risk_score") else f.get("risk_score")
                flights_by_hour.setdefault(rounded, []).append({
                    "number": num,
                    "type": ftype,
                    "route": f"{origin}→{dest}".replace("K", ""),
                    "local_time": local_t,
                    "risk_score": round(rscore.get("score", 0)) if isinstance(rscore, dict) else None,
                })
            except Exception:
                continue

        timeline = []
        for h in range(hours):
            slot_utc = start_hour_utc + timedelta(hours=h)
            w = puw_map.get(slot_utc)
            if not w:
                continue
            slot_local = slot_utc.astimezone(puw_tz)
            ceil = w.get("ceiling_ft")
            vis = w.get("visibility_miles")
            flt_cat = w.get("flight_category") or self.metar_source._derive_flight_category(ceil, vis)
            # Keep every 2nd hour OR current hour OR any hour that has a flight scheduled
            pinned = flights_by_hour.get(slot_utc, [])
            if h == 0 or h % 2 == 0 or pinned:
                timeline.append({
                    "time_iso": slot_utc.isoformat(),
                    "hour_label": slot_local.strftime("%-I %p").replace("12 AM", "12a").replace("12 PM", "12p"),
                    "day_label": slot_local.strftime("%a"),
                    "temperature_f": round(w["temperature_f"]) if w.get("temperature_f") is not None else None,
                    "visibility_miles": round(vis, 1) if vis is not None else None,
                    "ceiling_ft": ceil,
                    "flight_category": flt_cat,
                    "wind_speed_knots": round(w["wind_speed_knots"]) if w.get("wind_speed_knots") is not None else None,
                    "wind_gust_knots": round(w["wind_gust_knots"]) if w.get("wind_gust_knots") is not None else None,
                    "conditions": w.get("conditions") or "",
                    "source": w.get("source") or "OpenMeteo",
                    "flights": pinned,
                })
        return timeline

    def get_weather_for_flights(self, flights):
        """
        Enriches flight data with weather from all relevant airports (PUW, origin, destination).
        Uses Open-Meteo Forecast API with past_days=7 to cover recent history and future.

        BACKWARD COMPATIBLE: Returns PUW weather in old format for legacy code.
        New format includes origin and destination weather.

        Returns:
            dict: {
                datetime: {
                    "visibility_miles": ...,  # PUW weather (backward compatible)
                    "wind_speed_knots": ...,
                    ...
                    "airports": {
                        "KPUW": {...},
                        "KSEA": {...},
                        "KBOI": {...}
                    }
                }
            }
        """
        if not flights:
            return {}

        # Determine which airports we need
        airport_codes = {"KPUW"}  # Always include PUW
        for flight in flights:
            if flight.get('origin'):
                origin_code = flight['origin']
                if origin_code in self.AIRPORTS:
                    airport_codes.add(origin_code)
            if flight.get('destination'):
                dest_code = flight['destination']
                if dest_code in self.AIRPORTS:
                    airport_codes.add(dest_code)

        # Fetch weather for all airports in parallel
        logger.info(f"Fetching weather for airports: {airport_codes}")
        weather_by_airport = self.get_weather_for_multiple_airports(list(airport_codes))

        # Build unified weather map with backward compatibility
        unified_weather = {}
        puw_weather = weather_by_airport.get("KPUW", {})

        # For each timestamp in PUW weather, create unified record
        for dt, puw_data in puw_weather.items():
            unified_weather[dt] = {
                # Backward compatible: PUW weather at top level
                "visibility_miles": puw_data.get("visibility_miles"),
                "wind_speed_knots": puw_data.get("wind_speed_knots"),
                "wind_gust_knots": puw_data.get("wind_gust_knots"),
                "wind_direction": puw_data.get("wind_direction"),
                "temperature_f": puw_data.get("temperature_f"),
                "weather_code": puw_data.get("weather_code"),
                "ceiling_ft": puw_data.get("ceiling_ft"),
                "flight_category": puw_data.get("flight_category"),
                "conditions": puw_data.get("conditions"),
                "source": puw_data.get("source"),

                # New: Multi-airport weather
                "airports": {
                    "KPUW": puw_data
                }
            }

        # Add other airports' weather to the same timestamps
        for airport_code, weather_map in weather_by_airport.items():
            if airport_code == "KPUW":
                continue

            for dt, weather_data in weather_map.items():
                if dt in unified_weather:
                    unified_weather[dt]["airports"][airport_code] = weather_data
                else:
                    # Create new entry if timestamp doesn't exist
                    unified_weather[dt] = {
                        "visibility_miles": None,
                        "wind_speed_knots": None,
                        "wind_direction": None,
                        "temperature_f": None,
                        "weather_code": None,
                        "airports": {
                            airport_code: weather_data
                        }
                    }

        return unified_weather

    def get_historical_weather_for_date(self, airport_code, date):
        """
        Fetch historical weather for a specific airport and date.
        Uses Open-Meteo Archive API which has data back to 1940.

        Args:
            airport_code: ICAO code
            date: datetime object or ISO date string

        Returns:
            dict: {datetime: weather_data} for that day (24 hours)
        """
        if airport_code not in self.AIRPORTS:
            logger.warning(f"Unknown airport code: {airport_code}")
            return {}

        if isinstance(date, str):
            date = datetime.fromisoformat(date)

        airport = self.AIRPORTS[airport_code]
        weather_map = {}

        try:
            # Format date as YYYY-MM-DD
            date_str = date.strftime("%Y-%m-%d")

            params = {
                "latitude": airport["lat"],
                "longitude": airport["lon"],
                "start_date": date_str,
                "end_date": date_str,
                "hourly": "visibility,wind_speed_10m,wind_direction_10m,weather_code,temperature_2m",
                "wind_speed_unit": "kn",
                "temperature_unit": "fahrenheit",
                "timezone": "UTC"
            }

            response = requests.get(self.history_url, params=params, timeout=20)
            response.raise_for_status()
            data = response.json()

            if 'hourly' in data:
                hourly = data['hourly']
                times = hourly['time']
                vis = hourly['visibility']
                wind = hourly['wind_speed_10m']
                wind_dir = hourly['wind_direction_10m']
                temp = hourly['temperature_2m']
                codes = hourly['weather_code']

                for i, t_str in enumerate(times):
                    dt = datetime.fromisoformat(t_str).replace(tzinfo=timezone.utc)
                    vis_miles = vis[i] * 0.000621371 if vis[i] is not None else None

                    weather_map[dt] = {
                        "visibility_miles": vis_miles,
                        "wind_speed_knots": wind[i],
                        "wind_direction": wind_dir[i],
                        "temperature_f": temp[i],
                        "weather_code": codes[i]
                    }

        except Exception as e:
            logger.error(f"Error fetching historical weather for {airport_code} on {date_str}: {e}")

        return weather_map

    def get_last_weather_sync(self):
        """
        Returns the timestamp of the last weather fetch.
        """
        return self.last_weather_fetch

    def get_taf(self):
        """
        Fetches TAF from NOAA for KPUW.
        """
        try:
            url = "https://tgftp.nws.noaa.gov/data/forecasts/taf/stations/KPUW.TXT"
            response = requests.get(url, timeout=10)
            if response.status_code == 200:
                return response.text
        except Exception as e:
            logger.error(f"Error fetching TAF: {e}")
        return "TAF Unavailable"

    def _get_conditions_from_code(self, code):
        """
        Convert WMO weather code to human-readable conditions text.

        Args:
            code: WMO weather code (0-99)

        Returns:
            str: Human-readable weather conditions
        """
        if code is None:
            return ""

        # WMO code mappings
        conditions_map = {
            0: "Clear sky",
            1: "Mainly clear",
            2: "Partly cloudy",
            3: "Overcast",
            45: "Fog",
            48: "Depositing rime fog",
            51: "Light drizzle",
            53: "Moderate drizzle",
            55: "Dense drizzle",
            61: "Light rain",
            63: "Moderate rain",
            65: "Heavy rain",
            66: "Light freezing rain",
            67: "Heavy freezing rain",
            71: "Light snow",
            73: "Moderate snow",
            75: "Heavy snow",
            77: "Snow grains",
            80: "Light rain showers",
            81: "Moderate rain showers",
            82: "Violent rain showers",
            85: "Light snow showers",
            86: "Heavy snow showers",
            95: "Thunderstorm",
            96: "Thunderstorm with light hail",
            99: "Thunderstorm with heavy hail"
        }

        return conditions_map.get(code, f"Code {code}")

    def check_conditions(self, weather):
        """
        Returns flags for bad weather.
        Works with both old and new weather format.
        """
        flags = []
        if not weather:
            return flags

        vis = weather.get('visibility_miles')
        wind = weather.get('wind_speed_knots')
        gust = weather.get('wind_gust_knots')
        ceiling = weather.get('ceiling_ft')

        if vis is not None and vis < 1.0:
            flags.append("Low Visibility (< 1 mi)")
        if ceiling is not None and ceiling < 500:
            flags.append(f"LIFR Ceiling ({ceiling} ft)")
        if (wind is not None and wind > 30.0) or (gust is not None and gust > 35.0):
            flags.append("High Wind (> 30 kn)")

        return flags

if __name__ == "__main__":
    wd = WeatherData()

    # Test multi-airport weather fetch
    print("Testing multi-airport weather fetch...")
    weather = wd.get_weather_for_multiple_airports(["KPUW", "KSEA", "KBOI"])

    for airport, data in weather.items():
        print(f"\n{airport}: {len(data)} hours of data")
        if data:
            sample_time = list(data.keys())[0]
            print(f"Sample ({sample_time}): {data[sample_time]}")

    # Test legacy compatibility
    print("\n\nTesting legacy get_weather_for_flights...")
    now = datetime.now(timezone.utc)
    flights = [
        {'scheduled_time': now, 'origin': 'KSEA', 'destination': 'KPUW'},
        {'scheduled_time': now + timedelta(hours=1), 'origin': 'KPUW', 'destination': 'KBOI'}
    ]
    unified = wd.get_weather_for_flights(flights)

    if unified:
        sample_time = list(unified.keys())[0]
        print(f"Sample unified weather: {unified[sample_time]}")
