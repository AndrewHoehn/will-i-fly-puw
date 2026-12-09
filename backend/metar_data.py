"""
METAR Aviation Weather Data

Fetches real-time METAR observations from NOAA Aviation Weather API.
This provides actual observed weather conditions at airports, which is more
accurate than model-based forecasts for current conditions.

METAR data includes:
- Actual visibility (statute miles)
- Wind speed and gusts (knots)
- Wind direction (degrees)
- Temperature and dewpoint (Celsius)
- Altimeter setting (millibars)
- Weather phenomena (rain, fog, etc.)

Source: https://aviationweather.gov/data/api/
"""

import requests
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


class METARDataSource:
    """Fetch METAR and TAF observations from NOAA Aviation Weather"""

    def __init__(self, usage_callback=None):
        self.base_url = "https://aviationweather.gov/api/data/metar"
        self.taf_url = "https://aviationweather.gov/api/data/taf"
        self.pirep_url = "https://aviationweather.gov/api/data/pirep"
        self.usage_callback = usage_callback

        # Airport ICAO codes (METAR/TAF uses ICAO)
        self.AIRPORTS = {
            'KPUW': {'name': 'Pullman-Moscow', 'lat': 46.7439, 'lon': -117.1095},
            'KSEA': {'name': 'Seattle-Tacoma', 'lat': 47.4502, 'lon': -122.3088},
            'KBOI': {'name': 'Boise', 'lat': 43.5644, 'lon': -116.2228},
            'KGEG': {'name': 'Spokane Intl', 'lat': 47.6199, 'lon': -117.5338},
            'KLWS': {'name': 'Lewiston', 'lat': 46.3745, 'lon': -117.0154},
        }

    def _celsius_to_fahrenheit(self, celsius: Optional[float]) -> Optional[float]:
        """Convert Celsius to Fahrenheit"""
        return (celsius * 9/5) + 32 if celsius is not None else None

    def _parse_visibility(self, raw_vis) -> Optional[float]:
        """Parse NOAA visibility field (handles float, int, '10+', '6+', '1/2', '1 1/2')."""
        if raw_vis is None:
            return None
        if isinstance(raw_vis, (int, float)):
            return float(raw_vis)
        s = str(raw_vis).strip().rstrip('+')
        if not s:
            return None
        try:
            if ' ' in s and '/' in s:
                whole, frac = s.split(' ', 1)
                num, den = frac.split('/', 1)
                return float(whole) + float(num) / float(den)
            if '/' in s:
                num, den = s.split('/', 1)
                return float(num) / float(den)
            return float(s)
        except (ValueError, ZeroDivisionError):
            return None

    def _extract_ceiling_ft(self, clouds: Optional[list]) -> Optional[int]:
        """Extract lowest ceiling (BKN, OVC, or VV) in feet AGL from NOAA clouds list."""
        if not clouds:
            return None
        ceilings = []
        for layer in clouds:
            if not isinstance(layer, dict):
                continue
            cover = (layer.get('cover') or '').upper()
            base = layer.get('base')
            if cover in ('BKN', 'OVC', 'VV') and base is not None:
                try:
                    ceilings.append(int(base))
                except (ValueError, TypeError):
                    continue
        return min(ceilings) if ceilings else None

    def _derive_flight_category(self, ceiling_ft: Optional[int], vis_miles: Optional[float]) -> Optional[str]:
        """Derive FAA flight category (LIFR, IFR, MVFR, VFR) from ceiling and visibility."""
        if ceiling_ft is None and vis_miles is None:
            return None
        if (ceiling_ft is not None and ceiling_ft < 500) or (vis_miles is not None and vis_miles < 1.0):
            return 'LIFR'
        if (ceiling_ft is not None and ceiling_ft < 1000) or (vis_miles is not None and vis_miles < 3.0):
            return 'IFR'
        if (ceiling_ft is not None and ceiling_ft <= 3000) or (vis_miles is not None and vis_miles <= 5.0):
            return 'MVFR'
        return 'VFR'

    def _request_json_with_retry(self, url: str, params: dict, provider_name: str, timeout: int = 10):
        """Fetch JSON with 1 short retry on transient 5xx/timeout errors (e.g. NOAA Azure 502)."""
        for attempt in range(2):
            try:
                if self.usage_callback:
                    self.usage_callback(provider_name, 1)
                response = requests.get(url, params=params, timeout=timeout)
                if response.status_code >= 500 and attempt == 0:
                    time.sleep(0.5)
                    continue
                response.raise_for_status()
                return response.json()
            except requests.exceptions.RequestException as e:
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                raise e
        return None

    def _parse_weather_conditions(self, wx_string: Optional[str]) -> str:
        """
        Parse METAR weather phenomena into readable conditions

        Common codes:
        - RA: Rain
        - SN: Snow
        - FG: Fog
        - BR: Mist
        - TS: Thunderstorm
        - DZ: Drizzle
        - FZ: Freezing
        - -: Light
        - +: Heavy
        """
        if not wx_string:
            return ''

        # Common weather phenomena mappings
        conditions = []
        wx_upper = wx_string.upper()

        # Intensity
        intensity = ''
        if wx_upper.startswith('-'):
            intensity = 'Light '
        elif wx_upper.startswith('+'):
            intensity = 'Heavy '

        # Phenomena
        if 'TS' in wx_upper:
            conditions.append('Thunderstorm')
        if 'FG' in wx_upper:
            conditions.append('Fog')
        if 'BR' in wx_upper:
            conditions.append('Mist')
        if 'RA' in wx_upper:
            conditions.append(f'{intensity}Rain'.strip())
        if 'SN' in wx_upper:
            conditions.append(f'{intensity}Snow'.strip())
        if 'DZ' in wx_upper:
            conditions.append(f'{intensity}Drizzle'.strip())
        if 'FZ' in wx_upper and 'RA' in wx_upper:
            conditions.append('Freezing Rain')
        elif 'FZ' in wx_upper:
            conditions.append('Freezing')
        if 'IC' in wx_upper:
            conditions.append('Ice')

        return ', '.join(conditions) if conditions else wx_string

    def get_current_metar(self, airport_codes: list) -> Dict[str, Optional[Dict]]:
        """
        Fetch current METAR for one or more airports

        Args:
            airport_codes: List of ICAO codes (e.g., ['KPUW', 'KSEA'])

        Returns:
            Dict mapping airport code to weather data dict, or None if unavailable
        """
        if not airport_codes:
            return {}

        results = {}

        try:
            ids = ','.join(airport_codes)
            params = {
                'ids': ids,
                'format': 'json'
            }

            data = self._request_json_with_retry(self.base_url, params, "noaa_metar", timeout=10) or []

            # Parse each METAR
            for metar in data:
                icao = metar.get('icaoId')
                if not icao:
                    continue

                vis_miles = self._parse_visibility(metar.get('visib'))
                ceiling_ft = self._extract_ceiling_ft(metar.get('clouds'))
                flt_cat = metar.get('fltCat') or self._derive_flight_category(ceiling_ft, vis_miles)
                temp_f = self._celsius_to_fahrenheit(metar.get('temp'))
                dewp_f = self._celsius_to_fahrenheit(metar.get('dewp'))
                spread_f = (temp_f - dewp_f) if (temp_f is not None and dewp_f is not None) else None

                weather = {
                    'visibility_miles': vis_miles,
                    'wind_speed_knots': metar.get('wspd'),
                    'wind_direction': metar.get('wdir'),
                    'temperature_f': temp_f,
                    'dewpoint_f': dewp_f,
                    'temp_dewpoint_spread_f': round(spread_f, 1) if spread_f is not None else None,
                    'weather_code': 0,
                    'wind_gust_knots': metar.get('wgst'),
                    'precipitation_in': metar.get('precip') if metar.get('precip') else 0,
                    'snow_depth_in': None,
                    'cloud_cover_pct': None,
                    'ceiling_ft': ceiling_ft,
                    'flight_category': flt_cat,
                    'pressure_mb': metar.get('altim'),
                    'humidity_pct': self._calculate_humidity(
                        metar.get('temp'),
                        metar.get('dewp')
                    ),
                    'conditions': self._parse_weather_conditions(metar.get('wxString')),
                    'observation_time': metar.get('reportTime'),
                    'raw_metar': metar.get('rawOb'),
                    'source': 'METAR'
                }

                results[icao] = weather
                logger.info(
                    f"Retrieved METAR for {icao}: {flt_cat or '?'} vis={vis_miles}mi, "
                    f"ceil={ceiling_ft}ft, wind={weather['wind_speed_knots']}kn, gusts={weather['wind_gust_knots']}kn"
                )

            # Fill in None for requested airports with no data
            for code in airport_codes:
                if code not in results:
                    results[code] = None
                    logger.warning(f"No METAR data available for {code}")

            return results

        except requests.exceptions.RequestException as e:
            logger.error(f"Error fetching METAR data: {e}")
            return {code: None for code in airport_codes}
        except Exception as e:
            logger.error(f"Unexpected error parsing METAR: {e}")
            return {code: None for code in airport_codes}

    def get_current_taf(self, airport_codes: List[str]) -> Dict[str, Optional[Dict]]:
        """
        Fetch current Terminal Aerodrome Forecasts (TAF) for one or more airports in one call.
        Returns {icao: {'raw_taf': str, 'issue_time': str, 'periods': [...]}}.
        """
        if not airport_codes:
            return {}

        results: Dict[str, Optional[Dict]] = {}
        try:
            params = {
                'ids': ','.join(airport_codes),
                'format': 'json'
            }
            data = self._request_json_with_retry(self.taf_url, params, "noaa_taf", timeout=10) or []

            for taf in data:
                icao = taf.get('icaoId')
                if not icao:
                    continue

                periods = []
                for fcst in taf.get('fcsts', []):
                    t_from = fcst.get('timeFrom')
                    t_to = fcst.get('timeTo')
                    if t_from is None or t_to is None:
                        continue
                    # Skip PROB/TEMPO-only overlays without wind/vis/clouds unless needed;
                    # keep primary forecasts (fcstChange in None/'FM'/'BECMG') and severe PROB/TEMPO visibility drops
                    vis_miles = self._parse_visibility(fcst.get('visib'))
                    ceiling_ft = self._extract_ceiling_ft(fcst.get('clouds'))
                    flt_cat = self._derive_flight_category(ceiling_ft, vis_miles)
                    periods.append({
                        'time_from': datetime.fromtimestamp(t_from, tz=timezone.utc),
                        'time_to': datetime.fromtimestamp(t_to, tz=timezone.utc),
                        'change_type': fcst.get('fcstChange') or 'BASE',
                        'probability': fcst.get('probability'),
                        'visibility_miles': vis_miles,
                        'wind_speed_knots': fcst.get('wspd'),
                        'wind_direction': fcst.get('wdir'),
                        'wind_gust_knots': fcst.get('wgst'),
                        'wind_shear_kts': fcst.get('wshearSpd'),
                        'ceiling_ft': ceiling_ft,
                        'flight_category': flt_cat,
                        'wx_string': fcst.get('wxString'),
                        'conditions': self._parse_weather_conditions(fcst.get('wxString'))
                    })

                results[icao] = {
                    'raw_taf': taf.get('rawTAF'),
                    'issue_time': taf.get('issueTime'),
                    'periods': periods
                }
                logger.info(f"Retrieved TAF for {icao}: {len(periods)} forecast periods")

            for code in airport_codes:
                if code not in results:
                    results[code] = None
            return results
        except requests.exceptions.RequestException as e:
            logger.error(f"Error fetching TAF data: {e}")
            return {code: None for code in airport_codes}
        except Exception as e:
            logger.error(f"Unexpected error parsing TAF: {e}")
            return {code: None for code in airport_codes}

    def _calculate_humidity(self, temp_c: Optional[float], dewpoint_c: Optional[float]) -> Optional[float]:
        """
        Calculate relative humidity from temperature and dewpoint

        Using Magnus-Tetens approximation:
        RH = 100 * exp((17.625 * Td)/(243.04 + Td)) / exp((17.625 * T)/(243.04 + T))
        """
        if temp_c is None or dewpoint_c is None:
            return None

        try:
            import math

            # Magnus-Tetens constants
            a = 17.625
            b = 243.04

            # Calculate vapor pressures
            dewpoint_vp = math.exp((a * dewpoint_c) / (b + dewpoint_c))
            temp_vp = math.exp((a * temp_c) / (b + temp_c))

            # Relative humidity
            rh = 100 * (dewpoint_vp / temp_vp)

            # Clamp to valid range
            return max(0, min(100, rh))
        except Exception as e:
            logger.warning(f"Error calculating humidity: {e}")
            return None

    def is_metar_recent(self, observation_time: Optional[str], max_age_minutes: int = 90) -> bool:
        """
        Check if METAR observation is recent enough to use

        Args:
            observation_time: ISO 8601 timestamp from METAR
            max_age_minutes: Maximum age in minutes (default 90 = 1.5 hours)

        Returns:
            True if observation is recent enough
        """
        if not observation_time:
            return False

        try:
            obs_time = datetime.fromisoformat(observation_time.replace('Z', '+00:00'))
            now = datetime.now(timezone.utc)
            age = (now - obs_time).total_seconds() / 60

            return age <= max_age_minutes
        except Exception as e:
            logger.warning(f"Error checking METAR age: {e}")
            return False

    def get_metar_trend(self, airport_code: str = 'KPUW', hours: int = 3) -> Optional[Dict]:
        """
        Fetch the last N hours of METAR observations for an airport and compute
        visibility, ceiling, and dewpoint-spread trends (for Palouse fog detection).
        """
        try:
            params = {
                'ids': airport_code,
                'format': 'json',
                'hours': hours
            }
            data = self._request_json_with_retry(self.base_url, params, "noaa_metar", timeout=8) or []
            if not data:
                return None

            # Sort chronologically oldest -> newest
            def _obs_key(item):
                if item.get('obsTime') is not None:
                    return float(item['obsTime'])
                rt = item.get('reportTime') or ''
                return rt

            obs_list = sorted(data, key=_obs_key)
            earliest = obs_list[0]
            latest = obs_list[-1]

            e_vis = self._parse_visibility(earliest.get('visib'))
            l_vis = self._parse_visibility(latest.get('visib'))
            vis_delta = round(l_vis - e_vis, 1) if (l_vis is not None and e_vis is not None) else 0.0

            if vis_delta <= -1.5:
                vis_trend = 'deteriorating'
            elif vis_delta >= 1.5:
                vis_trend = 'improving'
            else:
                vis_trend = 'stable'

            e_ceil = self._extract_ceiling_ft(earliest.get('clouds'))
            l_ceil = self._extract_ceiling_ft(latest.get('clouds'))
            ceil_delta = int(l_ceil - e_ceil) if (l_ceil is not None and e_ceil is not None) else 0
            if ceil_delta <= -500:
                ceil_trend = 'lowering'
            elif ceil_delta >= 500:
                ceil_trend = 'lifting'
            else:
                ceil_trend = 'stable'

            e_temp_f = self._celsius_to_fahrenheit(earliest.get('temp'))
            e_dewp_f = self._celsius_to_fahrenheit(earliest.get('dewp'))
            l_temp_f = self._celsius_to_fahrenheit(latest.get('temp'))
            l_dewp_f = self._celsius_to_fahrenheit(latest.get('dewp'))
            e_spread = (e_temp_f - e_dewp_f) if (e_temp_f is not None and e_dewp_f is not None) else None
            l_spread = (l_temp_f - l_dewp_f) if (l_temp_f is not None and l_dewp_f is not None) else None
            spread_delta = round(l_spread - e_spread, 1) if (l_spread is not None and e_spread is not None) else 0.0

            l_wind = latest.get('wspd')
            fog_risk = bool(
                l_spread is not None
                and l_spread <= 3.5
                and (l_wind is None or l_wind <= 8)
                and (vis_delta <= -1.0 or (l_vis is not None and l_vis < 5.0) or spread_delta <= -1.0)
            )

            parts = []
            if vis_trend == 'deteriorating':
                parts.append(f"Visibility dropping ({e_vis}→{l_vis} mi)")
            elif vis_trend == 'improving':
                parts.append(f"Visibility improving ({e_vis}→{l_vis} mi)")
            if ceil_trend == 'lowering':
                parts.append(f"Ceiling lowering ({e_ceil}→{l_ceil} ft)")
            elif ceil_trend == 'lifting':
                parts.append(f"Ceiling lifting ({e_ceil}→{l_ceil} ft)")
            if fog_risk:
                parts.append(f"Fog risk (spread {l_spread:.1f}°F)")

            if not parts:
                summary = "Conditions steady over last 3h"
            else:
                summary = " · ".join(parts)

            return {
                'airport': airport_code,
                'observations_count': len(obs_list),
                'latest_vis': l_vis,
                'vis_delta_mi': vis_delta,
                'visibility_trend': vis_trend,
                'latest_ceiling_ft': l_ceil,
                'ceiling_delta_ft': ceil_delta,
                'ceiling_trend': ceil_trend,
                'latest_spread_f': round(l_spread, 1) if l_spread is not None else None,
                'spread_delta_f': spread_delta,
                'fog_risk': fog_risk,
                'latest_wind_kt': l_wind,
                'latest_temp_f': round(l_temp_f, 1) if l_temp_f is not None else None,
                'summary': summary,
                'latest_obs_time': latest.get('reportTime'),
            }
        except Exception as e:
            logger.warning(f"Error fetching METAR trend for {airport_code}: {e}")
            return None

    def get_nearby_pireps(self, airport_code: str = 'KPUW', distance_nm: int = 100) -> Dict:
        """
        Fetch recent pilot reports (PIREPs) within distance_nm of KPUW (last 3 hours).
        Extracts icing, turbulence, and runway braking action hazards.
        """
        empty = {
            'count': 0,
            'hazards': [],
            'max_icing': 'none',
            'max_turbulence': 'none',
            'poor_braking': False,
            'summary': 'No recent hazard PIREPs near PUW'
        }
        try:
            params = {
                'id': airport_code,
                'distance': distance_nm,
                'format': 'json'
            }
            data = self._request_json_with_retry(self.pirep_url, params, "noaa_pirep", timeout=8) or []
            if not isinstance(data, list):
                return empty

            now_ts = datetime.now(timezone.utc).timestamp()
            severity_rank = {'none': 0, 'light': 1, 'moderate': 2, 'severe': 3}
            max_icing = 'none'
            max_turb = 'none'
            poor_braking = False
            hazards = []
            recent_count = 0

            def _classify_intensity(val: Optional[str]) -> str:
                if not val:
                    return 'none'
                u = val.upper()
                if 'SEV' in u or 'EXTM' in u:
                    return 'severe'
                if 'MOD' in u:
                    return 'moderate'
                if 'LGT' in u or 'TRACE' in u:
                    return 'light'
                return 'none'

            for p in data:
                obs_ts = p.get('obsTime')
                if obs_ts is not None and (now_ts - float(obs_ts)) > 10800:
                    continue
                recent_count += 1

                flt_lvl = p.get('fltLvl')
                alt_ft = int(flt_lvl * 100) if flt_lvl is not None else None
                icg = _classify_intensity(p.get('icgInt1'))
                tb = _classify_intensity(p.get('tbInt1'))
                brk = (p.get('brkAction') or '').strip().upper()

                # Icing up to FL180 impacts PUW departures/arrivals
                if (flt_lvl is None or flt_lvl <= 180) and severity_rank[icg] > severity_rank[max_icing]:
                    max_icing = icg
                # Low-level turbulence <= 12,000 ft impacts approaches/departures
                if (flt_lvl is None or flt_lvl <= 120) and severity_rank[tb] > severity_rank[max_turb]:
                    max_turb = tb
                if brk and any(w in brk for w in ('POOR', 'NIL')):
                    poor_braking = True

                is_notable = (
                    icg in ('moderate', 'severe')
                    or tb in ('moderate', 'severe')
                    or (brk and any(w in brk for w in ('POOR', 'NIL', 'MED')))
                )
                if is_notable:
                    hazards.append({
                        'aircraft': p.get('acType') or 'Unknown',
                        'altitude_ft': alt_ft,
                        'icing': f"{p.get('icgInt1', '')} {p.get('icgType1', '')}".strip() or None,
                        'turbulence': f"{p.get('tbInt1', '')} {p.get('tbType1', '')}".strip() or None,
                        'braking_action': brk or None,
                        'raw': p.get('rawOb'),
                        'obs_time': p.get('receiptTime'),
                    })

            summary_parts = []
            if max_icing in ('moderate', 'severe'):
                summary_parts.append(f"{max_icing.title()} icing reported")
            if max_turb in ('moderate', 'severe'):
                summary_parts.append(f"{max_turb.title()} low-level turbulence")
            if poor_braking:
                summary_parts.append("Poor/Nil braking action")
            summary = " · ".join(summary_parts) if summary_parts else (
                f"{recent_count} recent PIREP(s), no severe hazards" if recent_count else "No recent hazard PIREPs near PUW"
            )

            return {
                'count': recent_count,
                'hazards': hazards[:5],
                'max_icing': max_icing,
                'max_turbulence': max_turb,
                'poor_braking': poor_braking,
                'summary': summary
            }
        except Exception as e:
            logger.warning(f"Error fetching PIREPs near {airport_code}: {e}")
            return empty


if __name__ == "__main__":
    # Test the METAR data source
    logging.basicConfig(level=logging.INFO)

    metar = METARDataSource()

    # Test fetching current METAR
    print("Fetching current METAR for PUW, SEA, BOI...")
    data = metar.get_current_metar(['KPUW', 'KSEA', 'KBOI'])

    for airport, weather in data.items():
        if weather:
            print(f"\n{airport}:")
            print(f"  Visibility: {weather['visibility_miles']} mi")
            print(f"  Wind: {weather['wind_speed_knots']} kn, gusts {weather['wind_gust_knots']} kn")
            print(f"  Temperature: {weather['temperature_f']:.1f}°F")
            print(f"  Conditions: {weather['conditions']}")
            print(f"  Raw METAR: {weather['raw_metar']}")

            if metar.is_metar_recent(weather['observation_time']):
                print("  ✓ Observation is recent")
            else:
                print("  ⚠ Observation is stale")
        else:
            print(f"\n{airport}: No data available")
