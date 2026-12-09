from datetime import datetime, timezone
from .history_db import HistoryDatabase
import math
import json
import os
import logging

logger = logging.getLogger(__name__)

class RiskScore:
    def __init__(self, score, factors, risk_level, breakdown, detailed_factors):
        self.score = score # 0-100
        self.factors = factors # List of strings
        self.risk_level = risk_level # Low, Medium, High
        self.breakdown = breakdown # Dict of component scores
        self.detailed_factors = detailed_factors # List of structured factor dicts

    def to_dict(self):
        return {
            "score": self.score,
            "factors": self.factors,
            "risk_level": self.risk_level,
            "breakdown": self.breakdown,
            "detailed_factors": self.detailed_factors
        }

class PredictionEngine:
    # Multi-Airport Runway Configurations
    RUNWAY_HEADINGS = {
        "KPUW": [50, 230],           # Runway 05/23
        "KSEA": [160, 340, 170, 350],  # Runways 16L/34R, 16C/34C, 16R/34L
        "KBOI": [100, 280, 120, 300]   # Runways 10L/28R, 10R/28L
    }

    # Legacy single-airport support
    LEGACY_RUNWAY_HEADINGS = [50, 230]  # KPUW

    def __init__(self):
        # Estimated cancellation rates (%) by month for KPUW
        # Estimated cancellation rates (%) by month for KPUW (Based on BTS Data 2020-2025)
        self.seasonal_baselines = {
            1: 4.1, 2: 4.8, 3: 0.5, 4: 1.6, 5: 0.7, 6: 0.9,
            7: 0.4, 8: 0.9, 9: 0.6, 10: 0.1, 11: 1.7, 12: 5.9
        }
        self.history_db = HistoryDatabase()

        # Persistent path for learned weights (/data on Fly.io so weights survive deploys)
        default_weights_file = os.path.join(os.path.dirname(__file__), 'learned_weights.json')
        if os.path.exists("/data"):
            self.weights_path = "/data/learned_weights.json"
            self._bundled_weights_path = default_weights_file
        else:
            self.weights_path = default_weights_file
            self._bundled_weights_path = default_weights_file

        # Dynamic calibration: Automatically computed from actual performance
        self.calibration_factor = self._compute_calibration_factor()

        # Load learned weights (dynamically adjusted based on feature importance)
        self.weights = self._load_learned_weights()

    def get_seasonal_baseline(self, date_obj):
        return self.seasonal_baselines.get(date_obj.month, 5)

    def refresh_calibration(self):
        """Recompute calibration factor dynamically from latest history."""
        self.calibration_factor = self._compute_calibration_factor()
        return self.calibration_factor

    def _compute_calibration_factor(self):
        """
        Dynamically compute calibration factor from historical performance.
        Uses raw_predicted_risk (uncalibrated) to avoid circular feedback loops,
        and guards against incomplete cancellation logging by requiring >= 50 predictions
        AND >= 5 actual recorded cancellations before adjusting strongly.
        """
        try:
            conn = self.history_db._get_conn()
            cursor = conn.cursor()

            cursor.execute("""
                SELECT
                    COUNT(*) as total,
                    AVG(COALESCE(hl.raw_predicted_risk, hl.predicted_risk)) as avg_raw_predicted,
                    SUM(CASE WHEN hf.is_cancelled = 1 THEN 1 ELSE 0 END) as actual_cancelled
                FROM history_log hl
                JOIN historical_flights hf
                    ON (hl.flight_id = hf.flight_id OR (hl.number = hf.flight_number AND substr(hl.scheduled_time, 1, 10) = hf.flight_date))
                WHERE COALESCE(hl.raw_predicted_risk, hl.predicted_risk) IS NOT NULL
            """)

            row = cursor.fetchone()
            conn.close()

            if not row or row[0] is None:
                return 0.85

            total, avg_predicted, actual_cancelled = row
            actual_cancelled = actual_cancelled or 0

            # Require both sufficient volume AND actual cancellations recorded so missing
            # cancellation data doesn't crush calibration down to 0.3
            if total < 50 or actual_cancelled < 5:
                return 0.85

            actual_rate = (actual_cancelled / total) * 100 if total > 0 else 0
            if not avg_predicted or avg_predicted <= 0:
                return 0.85

            ideal_factor = actual_rate / avg_predicted
            # Clamp to safe bounds [0.55, 1.5] so genuine severe-weather alerts remain actionable
            calibration_factor = max(0.55, min(1.5, ideal_factor))
            return round(calibration_factor, 3)

        except Exception as e:
            logger.warning(f"Error computing calibration factor: {e}")
            return 0.85

    def _load_learned_weights(self):
        """
        Load learned weights from persistent /data/learned_weights.json or bundled file.
        Merges missing categories from defaults cleanly.
        """
        defaults = self._get_default_weights()
        candidates = [self.weights_path]
        if getattr(self, '_bundled_weights_path', None) and self._bundled_weights_path != self.weights_path:
            candidates.append(self._bundled_weights_path)

        for path in candidates:
            try:
                if os.path.exists(path):
                    with open(path, 'r') as f:
                        weights_config = json.load(f)
                        loaded = weights_config.get('weights', {})
                        merged = defaults.copy()
                        for k, v in loaded.items():
                            if isinstance(v, dict) and k in merged:
                                merged[k] = {**merged[k], **v}
                            else:
                                merged[k] = v
                        logger.info(
                            f"Loaded learned weights from {path} (version {weights_config.get('version', 0)}, "
                            f"{weights_config.get('training_data_size', 0)} training samples)"
                        )
                        return merged
            except Exception as e:
                logger.warning(f"Error loading learned weights from {path}: {e}")

        logger.info("No learned weights file found, using default weights")
        return defaults

    def _get_default_weights(self):
        """
        Get default weight configuration.
        """
        return {
            "visibility": {
                "critical": 60,
                "low": 40,
                "reduced": 15,
                "adjustment_factor": 1.0
            },
            "ceiling": {
                "below_minimums": 55,
                "lifr": 35,
                "ifr": 15,
                "adjustment_factor": 1.0
            },
            "crosswind": {
                "extreme": 50,
                "high": 30,
                "moderate": 10,
                "adjustment_factor": 1.0
            },
            "wind": {
                "extreme": 50,
                "high": 30,
                "breezy": 10,
                "adjustment_factor": 1.0
            },
            "icing": {
                "base": 25,
                "adjustment_factor": 1.0
            }
        }

    def update_weights_from_feature_importance(self, min_samples=50):
        """
        Update scoring weights based on feature importance analysis.

        Uses actual correlation data to adjust weights:
        - Features with high lift → increase weight
        - Features with low/negative lift → decrease weight
        - Conservative adjustments to avoid overcorrection

        Args:
            min_samples: Minimum number of flights required before adjusting weights

        Returns:
            dict: Updated weights configuration with statistics
        """
        try:
            # Get feature importance analysis
            analysis = self.history_db.analyze_feature_importance()

            total_flights = analysis['total_flights']
            baseline_rate = analysis['baseline_cancellation_rate']

            # Don't adjust weights until we have sufficient data
            if total_flights < min_samples:
                logger.info(f"Insufficient data for weight adjustment ({total_flights} < {min_samples})")
                return {
                    'status': 'insufficient_data',
                    'total_flights': total_flights,
                    'required': min_samples
                }

            # Calculate adjustment factors based on lift values
            adjustments = {}

            # Visibility adjustment - find the most critical threshold (< 0.5mi)
            vis_conditions = analysis['features']['visibility']
            vis_critical = next((c for c in vis_conditions if '< 0.5' in c['condition']), None)

            if vis_critical and vis_critical['flights'] >= 10:
                vis_lift = vis_critical['lift']
                # Lift to adjustment factor mapping
                # +5% lift → 1.5x weight, 0% lift → 1.0x, -5% lift → 0.5x
                vis_adjustment = 1.0 + (vis_lift / 10.0)  # Conservative scaling
                vis_adjustment = max(0.3, min(1.5, vis_adjustment))  # Clamp to [0.3, 1.5]
                adjustments['visibility'] = vis_adjustment

            # Wind adjustment - find the extreme threshold (> 40kt)
            wind_conditions = analysis['features']['wind']
            wind_extreme = next((c for c in wind_conditions if '> 40' in c['condition']), None)

            if wind_extreme and wind_extreme['flights'] >= 10:
                wind_lift = wind_extreme['lift']
                wind_adjustment = 1.0 + (wind_lift / 10.0)
                wind_adjustment = max(0.3, min(1.5, wind_adjustment))
                adjustments['wind'] = wind_adjustment
                adjustments['crosswind'] = wind_adjustment  # Apply same to crosswind

            # Temperature/Icing adjustment - find freezing conditions
            temp_conditions = analysis['features']['temperature']
            freezing = next((c for c in temp_conditions if '32' in c['condition']), None)

            if freezing and freezing['flights'] >= 10:
                freezing_lift = freezing['lift']
                icing_adjustment = 1.0 + (freezing_lift / 10.0)
                icing_adjustment = max(0.5, min(2.0, icing_adjustment))  # Allow higher boost for icing
                adjustments['icing'] = icing_adjustment

            # Apply adjustments to weights
            updated_weights = self._get_default_weights()

            for category, factor in adjustments.items():
                if category in updated_weights:
                    updated_weights[category]['adjustment_factor'] = round(factor, 2)

            # Save updated weights
            weights_config = {
                'version': 1,
                'last_updated': datetime.now(timezone.utc).isoformat(),
                'training_data_size': total_flights,
                'weights': updated_weights,
                'feature_importance': {
                    'temperature_freezing': {
                        'lift': round(freezing['lift'], 2) if freezing else 0,
                        'sample_size': freezing['flights'] if freezing else 0,
                        'cancel_rate': freezing['rate'] if freezing else 0
                    },
                    'visibility_critical': {
                        'lift': round(vis_critical['lift'], 2) if vis_critical else 0,
                        'sample_size': vis_critical['flights'] if vis_critical else 0,
                        'cancel_rate': vis_critical['rate'] if vis_critical else 0
                    },
                    'wind_extreme': {
                        'lift': round(wind_extreme['lift'], 2) if wind_extreme else 0,
                        'sample_size': wind_extreme['flights'] if wind_extreme else 0,
                        'cancel_rate': wind_extreme['rate'] if wind_extreme else 0
                    }
                }
            }

            with open(self.weights_path, 'w') as f:
                json.dump(weights_config, f, indent=2)

            logger.info(f"Updated learned weights based on {total_flights} flights: {adjustments}")

            # Reload weights
            self.weights = self._load_learned_weights()

            return {
                'status': 'success',
                'adjustments': adjustments,
                'total_flights': total_flights,
                'baseline_rate': baseline_rate
            }

        except Exception as e:
            logger.error(f"Error updating weights from feature importance: {e}", exc_info=True)
            return {
                'status': 'error',
                'message': str(e)
            }

    def apply_calibration(self, raw_score):
        """
        Apply learned calibration to raw prediction score.

        Based on historical performance analysis, we adjust predictions
        to better match actual cancellation rates while remaining conservative.

        Args:
            raw_score: Uncalibrated risk score (0-100)

        Returns:
            Calibrated risk score (0-100)
        """
        # Apply calibration factor
        calibrated = raw_score * self.calibration_factor

        # Ensure we stay in valid range
        return max(0, min(100, calibrated))

    def calculate_crosswind(self, wind_speed, wind_direction, airport_code="KPUW"):
        """
        Calculates the crosswind component for a given airport's runways.
        Returns the minimum crosswind component (uses the most favorable runway).

        Args:
            wind_speed: Wind speed in knots
            wind_direction: Wind direction in degrees (0-360)
            airport_code: ICAO code (KPUW, KSEA, KBOI)

        Returns:
            Crosswind component in knots
        """
        if wind_speed is None or wind_direction is None:
            return None

        # Get runway headings for this airport
        runway_headings = self.RUNWAY_HEADINGS.get(airport_code, self.LEGACY_RUNWAY_HEADINGS)

        # Calculate crosswind for all runway headings, use the minimum
        crosswinds = []
        for runway_heading in runway_headings:
            # Angle between wind and runway
            angle_diff = abs(wind_direction - runway_heading)

            # Normalize to 0-180 range
            if angle_diff > 180:
                angle_diff = 360 - angle_diff

            # Crosswind component = wind_speed * sin(angle)
            crosswind = abs(wind_speed * math.sin(math.radians(angle_diff)))
            crosswinds.append(crosswind)

        # Return the minimum crosswind (best case runway choice)
        return min(crosswinds)

    def calculate_risk(self, flight, weather):
        """
        Calculates flight cancellation risk based on weather and season.
        Returns a RiskScore object.
        """
        score = 0
        factors = []
        detailed_factors = []
        breakdown = {
            "seasonal_baseline": 0,
            "weather_score": 0,
            "history_adjustment": 0,
            "final_score": 0
        }

        # 1. Seasonal Baseline
        # We use the scheduled time of the flight
        dt = flight.get('scheduled_time')
        if isinstance(dt, str):
            try:
                dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
            except ValueError:
                dt = None
        
        if dt:
            baseline = self.get_seasonal_baseline(dt)
            score += baseline
            breakdown["seasonal_baseline"] = baseline
            if baseline > 10:
                desc = f"Seasonal Baseline: {baseline}% (High for {dt.strftime('%b')})"
                factors.append(desc)
                detailed_factors.append({
                    "category": "Seasonal",
                    "description": desc,
                    "details": {"month": dt.strftime('%B'), "baseline": baseline}
                })
        
        # 2. Weather Heuristics (using learned weights)
        weather_score = 0
        if weather:
            # Get adjustment factors from learned weights
            vis_factor = self.weights['visibility']['adjustment_factor']
            wind_factor = self.weights['wind']['adjustment_factor']
            crosswind_factor = self.weights['crosswind']['adjustment_factor']
            icing_factor = self.weights['icing']['adjustment_factor']

            # Visibility
            vis = weather.get('visibility_miles')
            if vis is not None:
                if vis < 0.5:
                    penalty = int(self.weights['visibility']['critical'] * vis_factor)
                    weather_score += penalty
                    desc = f"Critical Visibility ({vis}mi)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Visibility", "value": vis, "penalty": penalty}})
                elif vis < 1.0:
                    penalty = int(self.weights['visibility']['low'] * vis_factor)
                    weather_score += penalty
                    desc = f"Low Visibility ({vis}mi)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Visibility", "value": vis, "penalty": penalty}})
                elif vis < 3.0:
                    penalty = int(self.weights['visibility']['reduced'] * vis_factor)
                    weather_score += penalty
                    desc = f"Reduced Visibility ({vis}mi)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Visibility", "value": vis, "penalty": penalty}})

            # Wind (using crosswind component)
            wind = weather.get('wind_speed_knots')
            wind_dir = weather.get('wind_direction')

            # Calculate crosswind component
            crosswind = self.calculate_crosswind(wind, wind_dir)

            if crosswind is not None:
                # Use crosswind component for more accurate risk assessment
                if crosswind > 25:
                    penalty = int(self.weights['crosswind']['extreme'] * crosswind_factor)
                    weather_score += penalty
                    desc = f"Extreme Crosswind ({crosswind:.1f}kt, Wind {wind:.0f}kt @ {wind_dir:.0f}°)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Crosswind", "crosswind": round(crosswind, 1), "wind_speed": wind, "wind_direction": wind_dir, "penalty": penalty}})
                elif crosswind > 15:
                    penalty = int(self.weights['crosswind']['high'] * crosswind_factor)
                    weather_score += penalty
                    desc = f"High Crosswind ({crosswind:.1f}kt, Wind {wind:.0f}kt @ {wind_dir:.0f}°)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Crosswind", "crosswind": round(crosswind, 1), "wind_speed": wind, "wind_direction": wind_dir, "penalty": penalty}})
                elif crosswind > 10:
                    penalty = int(self.weights['crosswind']['moderate'] * crosswind_factor)
                    weather_score += penalty
                    desc = f"Moderate Crosswind ({crosswind:.1f}kt, Wind {wind:.0f}kt @ {wind_dir:.0f}°)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Crosswind", "crosswind": round(crosswind, 1), "wind_speed": wind, "wind_direction": wind_dir, "penalty": penalty}})
            elif wind is not None:
                # Fallback to total wind if direction is unavailable
                if wind > 40:
                    penalty = int(self.weights['wind']['extreme'] * wind_factor)
                    weather_score += penalty
                    desc = f"Extreme Wind ({wind}kt)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Wind", "value": wind, "penalty": penalty}})
                elif wind > 30:
                    penalty = int(self.weights['wind']['high'] * wind_factor)
                    weather_score += penalty
                    desc = f"High Wind ({wind}kt)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Wind", "value": wind, "penalty": penalty}})
                elif wind > 20:
                    penalty = int(self.weights['wind']['breezy'] * wind_factor)
                    weather_score += penalty
                    desc = f"Breezy ({wind}kt)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Wind", "value": wind, "penalty": penalty}})

            # Temperature / Precip (Icing Risk)
            temp = weather.get('temperature_f')
            desc_text = weather.get('description', '').lower()
            if temp is not None and temp < 32:
                if 'snow' in desc_text or 'rain' in desc_text or 'drizzle' in desc_text or 'fog' in desc_text:
                    penalty = int(self.weights['icing']['base'] * icing_factor)
                    weather_score += penalty
                    desc = "Icing Conditions (Freezing Precip/Fog)"
                    factors.append(desc)
                    detailed_factors.append({"category": "Weather", "description": desc, "details": {"type": "Icing", "temp": temp, "penalty": penalty}})
        
        score += weather_score
        breakdown["weather_score"] = weather_score

        # 3. Historical Data Check
        # Check factors independently to maximize data availability
        
        # Visibility Check
        if vis is not None and vis < 3.0:
            total, cancelled = self.history_db.find_similar_flights(visibility=vis)
            if total >= 5:
                hist_prob = (cancelled / total) * 100
                desc = f"History: {int(hist_prob)}% cancelled when Vis < {vis+0.5:.1f}mi ({cancelled}/{total})"
                factors.append(desc)
                detailed_factors.append({
                    "category": "History",
                    "description": desc,
                    "details": {
                        "match_criteria": f"Visibility < {vis+0.5:.1f}mi",
                        "total_flights": total,
                        "cancelled_flights": cancelled,
                        "cancellation_rate": int(hist_prob)
                    }
                })
                
                # Blend: Average
                new_score = (score + hist_prob) / 2
                breakdown["history_adjustment"] = new_score - score
                score = new_score

        # Wind Check
        if wind is not None and wind > 20:
            total, cancelled = self.history_db.find_similar_flights(wind=wind)
            if total >= 5:
                hist_prob = (cancelled / total) * 100
                desc = f"History: {int(hist_prob)}% cancelled when Wind > {wind-5:.0f}kt ({cancelled}/{total})"
                factors.append(desc)
                detailed_factors.append({
                    "category": "History",
                    "description": desc,
                    "details": {
                        "match_criteria": f"Wind > {wind-5:.0f}kt",
                        "total_flights": total,
                        "cancelled_flights": cancelled,
                        "cancellation_rate": int(hist_prob)
                    }
                })
                
                # Blend: Max
                new_score = max(score, hist_prob)
                if new_score > score:
                    breakdown["history_adjustment"] += (new_score - score)
                score = new_score

        # Icing Check
        if temp is not None and temp < 32 and ('snow' in desc_text or 'rain' in desc_text or 'fog' in desc_text):
                total, cancelled = self.history_db.find_similar_flights(temp=temp)
                if total >= 5:
                    hist_prob = (cancelled / total) * 100
                    desc = f"History: {int(hist_prob)}% cancelled in freezing temps ({cancelled}/{total})"
                    factors.append(desc)
                    detailed_factors.append({
                        "category": "History",
                        "description": desc,
                        "details": {
                            "match_criteria": "Freezing Temps + Precip",
                            "total_flights": total,
                            "cancelled_flights": cancelled,
                            "cancellation_rate": int(hist_prob)
                        }
                    })
                    
                    # Blend: Max
                    new_score = max(score, hist_prob)
                    if new_score > score:
                        breakdown["history_adjustment"] += (new_score - score)
                    score = new_score

        # Cap score at 99% (nothing is certain)
        score = min(score, 99)
        score = max(score, 0)
        breakdown["final_score"] = score

        # Apply calibration (learned from historical performance)
        raw_score = score
        score = self.apply_calibration(score)
        breakdown["calibrated_score"] = score
        breakdown["calibration_adjustment"] = score - raw_score

        # Determine Level (using calibrated score)
        if score >= 70:
            level = "High"
        elif score >= 40:
            level = "Medium"
        else:
            level = "Low"

        return RiskScore(score, factors, level, breakdown, detailed_factors)

    # ===== MULTI-AIRPORT WEATHER METHODS =====

    def _has_adverse_weather_signal(self, weather):
        """True only when weather contains at least one meaningful adverse condition."""
        if not weather:
            return False
        vis = weather.get('visibility_miles')
        ceil = weather.get('ceiling_ft')
        wind = weather.get('wind_speed_knots')
        gust = weather.get('wind_gust_knots')
        temp = weather.get('temperature_f')
        precip = weather.get('precipitation_in')
        snow = weather.get('snow_depth_in')
        eff_wind = gust if gust is not None else wind

        return (
            (vis is not None and vis < 3.0)
            or (ceil is not None and ceil < 1000)
            or (eff_wind is not None and eff_wind > 20)
            or (temp is not None and temp < 32)
            or (precip is not None and precip > 0.1)
            or (snow is not None and snow > 1.0)
        )

    def determine_active_runway(self, wind_speed, wind_direction, airport_code="KPUW"):
        """
        Determine likely active runway & approach minimums at KPUW from wind vector.
        RWY 05 (050°) has precision ILS (~200 ft / 0.5 SM minimums);
        RWY 23 (230°) uses RNAV/GPS (~350 ft / 0.75 SM minimums) when RWY 05 tailwind > 8 kt.
        """
        if airport_code != "KPUW":
            return None

        if wind_speed is None or wind_direction is None or wind_speed < 3:
            return {
                "runway": "05",
                "approach": "ILS",
                "min_ceiling_ft": 200,
                "min_vis_mi": 0.5,
                "headwind_kt": round(wind_speed, 1) if wind_speed is not None else 0.0,
                "crosswind_kt": 0.0,
            }

        angle_diff = abs(wind_direction - 50)
        if angle_diff > 180:
            angle_diff = 360 - angle_diff
        headwind_05 = wind_speed * math.cos(math.radians(angle_diff))
        crosswind = abs(wind_speed * math.sin(math.radians(angle_diff)))

        if headwind_05 < -8.0:
            # Tailwind > 8 kt on RWY 05 forces RWY 23 RNAV
            return {
                "runway": "23",
                "approach": "RNAV (GPS)",
                "min_ceiling_ft": 350,
                "min_vis_mi": 0.75,
                "headwind_kt": round(-headwind_05, 1),
                "crosswind_kt": round(crosswind, 1),
            }

        return {
            "runway": "05",
            "approach": "ILS",
            "min_ceiling_ft": 200,
            "min_vis_mi": 0.5,
            "headwind_kt": round(headwind_05, 1),
            "crosswind_kt": round(crosswind, 1),
        }

    def calculate_risk_multi_airport(
        self,
        flight,
        puw_weather,
        origin_weather,
        dest_weather,
        inbound_alert=None,
        inbound_risk_score=None,
        puw_trend=None,
        pirep_summary=None,
    ):
        """
        Calculate flight cancellation risk using weather from all relevant airports,
        runway-specific minimums, 3h Palouse trends, nearby PIREPs, learned weights,
        and inbound aircraft status.
        """
        score = 0
        factors = []
        detailed_factors = []
        breakdown = {
            "seasonal_baseline": 0,
            "puw_weather_score": 0,
            "origin_weather_score": 0,
            "dest_weather_score": 0,
            "inbound_impact": 0,
            "trend_impact": 0,
            "pirep_impact": 0,
            "history_adjustment": 0,
            "final_score": 0
        }

        # 1. Seasonal Baseline
        dt = flight.get('scheduled_time')
        if isinstance(dt, str):
            try:
                dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
            except ValueError:
                dt = None

        if dt:
            baseline = self.get_seasonal_baseline(dt)
            score += baseline
            breakdown["seasonal_baseline"] = baseline
            if baseline > 10:
                desc = f"Seasonal Baseline: {baseline}% (High for {dt.strftime('%b')})"
                factors.append(desc)
                detailed_factors.append({
                    "category": "Seasonal",
                    "description": desc,
                    "details": {"month": dt.strftime('%B'), "baseline": baseline}
                })

        # 2. PUW Weather Score (with runway-specific ILS/RNAV minimums)
        runway_info = self.determine_active_runway(
            puw_weather.get('wind_gust_knots') if (puw_weather and puw_weather.get('wind_gust_knots') is not None) else (puw_weather.get('wind_speed_knots') if puw_weather else None),
            puw_weather.get('wind_direction') if puw_weather else None,
            "KPUW"
        )
        puw_score = self._score_airport_weather(puw_weather, "KPUW", flight.get('type'), runway_info=runway_info)
        if puw_score > 0:
            score += puw_score
            breakdown["puw_weather_score"] = round(puw_score, 1)
            puw_desc = self._describe_weather(puw_weather, "KPUW")
            if runway_info and runway_info["runway"] == "23":
                vis_val = puw_weather.get('visibility_miles') if puw_weather else None
                ceil_val = puw_weather.get('ceiling_ft') if puw_weather else None
                if (ceil_val is not None and ceil_val <= 600) or (vis_val is not None and vis_val <= 1.5):
                    puw_desc += " (RWY 23 RNAV active — higher minimums)"
            factors.append(f"PUW: {puw_desc} (+{int(round(puw_score))}%)")
            detailed_factors.append({
                "category": "PUW Weather",
                "description": f"KPUW conditions: {puw_desc}",
                "details": {
                    "airport": "KPUW",
                    "conditions": puw_desc,
                    "runway": f"RWY {runway_info['runway']} ({runway_info['approach']})" if runway_info else None,
                    "impact": f"+{int(round(puw_score))}%"
                }
            })

        # 3. Origin Weather Score (critical for arrivals)
        if flight.get('type') == 'arrival' and origin_weather:
            origin_code = flight.get('origin', 'Unknown')
            origin_score = self._score_airport_weather(origin_weather, origin_code, 'departure')

            if origin_score > 15:
                weighted_score = origin_score * 0.7
                score += weighted_score
                breakdown["origin_weather_score"] = round(weighted_score, 1)
                origin_desc = self._describe_weather(origin_weather, origin_code)
                factors.append(f"{origin_code}: {origin_desc} (+{int(round(weighted_score))}%)")
                detailed_factors.append({
                    "category": "Origin Weather",
                    "description": f"{origin_code} weather affecting departure",
                    "details": {
                        "airport": origin_code,
                        "conditions": origin_desc,
                        "impact": f"+{int(round(weighted_score))}%"
                    }
                })

        # 4. Destination Weather Score (critical for departures)
        if flight.get('type') == 'departure' and dest_weather:
            dest_code = flight.get('destination', 'Unknown')
            dest_score = self._score_airport_weather(dest_weather, dest_code, 'arrival')

            if dest_score > 15:
                weighted_score = dest_score * 0.6
                score += weighted_score
                breakdown["dest_weather_score"] = round(weighted_score, 1)
                dest_desc = self._describe_weather(dest_weather, dest_code)
                factors.append(f"{dest_code}: {dest_desc} (+{int(round(weighted_score))}%)")
                detailed_factors.append({
                    "category": "Destination Weather",
                    "description": f"{dest_code} weather affecting arrival",
                    "details": {
                        "airport": dest_code,
                        "conditions": dest_desc,
                        "impact": f"+{int(round(weighted_score))}%"
                    }
                })

        # 5. Inbound Aircraft Risk Propagation (for departures)
        if inbound_alert:
            alert_lower = inbound_alert.lower()
            if 'cancel' in alert_lower or 'divert' in alert_lower:
                impact = max(0, 88 - score)
                score = max(score, 88)
                breakdown["inbound_impact"] = round(impact, 1)
                factors.append(inbound_alert)
                detailed_factors.append({
                    "category": "Inbound Aircraft",
                    "description": inbound_alert,
                    "details": {"impact": f"+{int(round(impact))}%"}
                })
            elif 'delay' in alert_lower:
                impact = 18
                score += impact
                breakdown["inbound_impact"] = impact
                factors.append(inbound_alert)
                detailed_factors.append({
                    "category": "Inbound Aircraft",
                    "description": inbound_alert,
                    "details": {"impact": "+18%"}
                })
        elif inbound_risk_score is not None and inbound_risk_score >= 40:
            impact = round((inbound_risk_score - 25) * 0.35, 1)
            if impact > 0:
                score += impact
                breakdown["inbound_impact"] = impact
                desc = f"Inbound aircraft faces elevated risk ({int(round(inbound_risk_score))}%)"
                factors.append(desc)
                detailed_factors.append({
                    "category": "Inbound Aircraft",
                    "description": desc,
                    "details": {"impact": f"+{int(round(impact))}%"}
                })

        # 6. Historical Matching (ONLY when adverse conditions exist, and with conservative shrinkage)
        puw_total, puw_cancelled = 0, 0
        if self._has_adverse_weather_signal(puw_weather):
            puw_total, puw_cancelled = self.history_db.find_similar_flights(
                visibility=puw_weather.get('visibility_miles') if puw_weather else None,
                wind=puw_weather.get('wind_speed_knots') if puw_weather else None,
                temp=puw_weather.get('temperature_f') if puw_weather else None
            )

        other_total, other_cancelled = 0, 0
        if flight.get('type') == 'arrival' and self._has_adverse_weather_signal(origin_weather):
            other_total, other_cancelled = self.history_db.find_similar_flights_multi_airport(
                puw_weather=None,
                origin_weather=origin_weather,
                dest_weather=None,
                flight_type='arrival'
            )
        elif flight.get('type') == 'departure' and self._has_adverse_weather_signal(dest_weather):
            other_total, other_cancelled = self.history_db.find_similar_flights_multi_airport(
                puw_weather=None,
                origin_weather=None,
                dest_weather=dest_weather,
                flight_type='departure'
            )

        historical_signals = []
        if puw_total >= 15 and (puw_cancelled > 0 or puw_total <= 250):
            puw_hist_prob = (puw_cancelled / puw_total) * 100
            historical_signals.append(puw_hist_prob)
            desc = f"PUW History: {int(round(puw_hist_prob))}% cancelled in similar conditions ({puw_cancelled}/{puw_total})"
            factors.append(desc)
            detailed_factors.append({
                "category": "Historical - PUW",
                "description": desc,
                "details": {
                    "total_flights": puw_total,
                    "cancelled_flights": puw_cancelled,
                    "cancellation_rate": round(puw_hist_prob, 1)
                }
            })

        if other_total >= 15 and (other_cancelled > 0 or other_total <= 250):
            other_hist_prob = (other_cancelled / other_total) * 100
            historical_signals.append(other_hist_prob)
            airport_name = flight.get('origin') if flight.get('type') == 'arrival' else flight.get('destination')
            desc = f"{airport_name} History: {int(round(other_hist_prob))}% cancelled in similar conditions ({other_cancelled}/{other_total})"
            factors.append(desc)
            detailed_factors.append({
                "category": f"Historical - {airport_name}",
                "description": desc,
                "details": {
                    "total_flights": other_total,
                    "cancelled_flights": other_cancelled,
                    "cancellation_rate": round(other_hist_prob, 1)
                }
            })

        # 5b. Near-term 3-hour PUW Trend & Nearby PIREPs (ONLY within next 4 hours)
        is_near_term = False
        if dt is not None:
            dt_utc = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            hours_until = (dt_utc - datetime.now(timezone.utc)).total_seconds() / 3600.0
            is_near_term = -0.5 <= hours_until <= 4.0

        if is_near_term and puw_trend:
            trend_pts = 0
            trend_msgs = []
            vis_delta = puw_trend.get('vis_delta_mi') or 0
            latest_vis = puw_trend.get('latest_vis')
            ceil_delta = puw_trend.get('ceiling_delta_ft') or 0
            latest_ceil = puw_trend.get('latest_ceiling_ft')
            fog_risk = bool(puw_trend.get('fog_risk'))
            latest_temp = puw_trend.get('latest_temp_f')

            if (vis_delta <= -2.0 and latest_vis is not None and latest_vis < 5.0) or (
                ceil_delta <= -800 and latest_ceil is not None and latest_ceil < 1500
            ):
                trend_pts += 12
                trend_msgs.append(puw_trend.get('summary') or "PUW weather deteriorating rapidly")

            if fog_risk and latest_temp is not None and latest_temp <= 38:
                trend_pts += 15
                trend_msgs.append(f"Palouse fog forming (dewpoint spread {puw_trend.get('latest_spread_f')}°F)")

            if trend_pts > 0:
                score += trend_pts
                breakdown["trend_impact"] = trend_pts
                desc = " · ".join(trend_msgs)
                factors.append(f"Trend: {desc} (+{trend_pts}%)")
                detailed_factors.append({
                    "category": "Weather Trend",
                    "description": desc,
                    "details": {"impact": f"+{trend_pts}%"}
                })

        if is_near_term and pirep_summary:
            pirep_pts = 0
            pirep_msgs = []
            max_icg = pirep_summary.get('max_icing', 'none')
            max_tb = pirep_summary.get('max_turbulence', 'none')
            poor_brk = bool(pirep_summary.get('poor_braking'))

            if max_icg == 'severe':
                pirep_pts += 25
                pirep_msgs.append("Severe icing PIREP near PUW")
            elif max_icg == 'moderate':
                pirep_pts += 15
                pirep_msgs.append("Moderate icing PIREP near PUW")

            if max_tb == 'severe':
                pirep_pts += 15
                pirep_msgs.append("Severe low-level turbulence PIREP")
            if poor_brk:
                pirep_pts += 15
                pirep_msgs.append("Poor/Nil runway braking PIREP")

            if pirep_pts > 0:
                score += pirep_pts
                breakdown["pirep_impact"] = pirep_pts
                desc = " · ".join(pirep_msgs)
                factors.append(f"PIREP: {desc} (+{pirep_pts}%)")
                detailed_factors.append({
                    "category": "Pilot Reports",
                    "description": desc,
                    "details": {"impact": f"+{pirep_pts}%"}
                })

        # Conservative Bayesian blend: max 25% weight to historical rate so an active LIFR storm
        # is never crushed down to "Low" by sparse cancellation history
        if historical_signals and any(s > 0 for s in historical_signals):
            avg_hist_prob = sum(historical_signals) / len(historical_signals)
            new_score = (score * 0.75) + (avg_hist_prob * 0.25)
            breakdown["history_adjustment"] = round(new_score - score, 1)
            score = new_score

        # Cap raw score
        score = min(score, 99)
        score = max(score, 0)
        breakdown["final_score"] = round(score, 1)

        # Apply calibration unless inbound cancellation already forced high certainty
        raw_score = score
        if breakdown["inbound_impact"] >= 50:
            calibrated = raw_score
        else:
            calibrated = self.apply_calibration(raw_score)
        breakdown["calibrated_score"] = round(calibrated, 1)
        breakdown["calibration_adjustment"] = round(calibrated - raw_score, 1)

        # Determine Level (using calibrated score)
        if calibrated >= 70:
            level = "High"
        elif calibrated >= 40:
            level = "Medium"
        else:
            level = "Low"

        return RiskScore(calibrated, factors, level, breakdown, detailed_factors)

    def _score_airport_weather(self, weather, airport_code, operation_type, runway_info=None):
        """
        Score weather conditions at a specific airport using comprehensive aviation weather data
        (including runway-specific ceiling/visibility minimums, flight_category, wind shear,
        freezing fog, and learned weights).
        """
        if not weather:
            return 0

        score = 0
        vis = weather.get('visibility_miles')
        wind = weather.get('wind_speed_knots')
        wind_dir = weather.get('wind_direction')
        wind_gust = weather.get('wind_gust_knots')
        wind_shear = weather.get('wind_shear_kts')
        temp = weather.get('temperature_f')
        spread_f = weather.get('temp_dewpoint_spread_f')
        precip = weather.get('precipitation_in')
        snow_depth = weather.get('snow_depth_in')
        cloud_cover = weather.get('cloud_cover_pct')
        ceiling_ft = weather.get('ceiling_ft')
        humidity = weather.get('humidity_pct')
        conditions = (weather.get('conditions') or '').lower()

        vis_factor = self.weights.get('visibility', {}).get('adjustment_factor', 1.0)
        ceil_weights = self.weights.get('ceiling', {"below_minimums": 55, "lifr": 35, "ifr": 15, "adjustment_factor": 1.0})
        ceil_factor = ceil_weights.get('adjustment_factor', 1.0)
        cross_factor = self.weights.get('crosswind', {}).get('adjustment_factor', 1.0)
        wind_factor = self.weights.get('wind', {}).get('adjustment_factor', 1.0)
        icing_factor = self.weights.get('icing', {}).get('adjustment_factor', 1.0)

        min_ceil = runway_info['min_ceiling_ft'] if runway_info else 200
        min_vis = runway_info['min_vis_mi'] if runway_info else 0.5

        # Visibility scoring (runway-minimums aware)
        if vis is not None:
            if vis < min_vis:
                score += int(self.weights['visibility']['critical'] * vis_factor)
            elif vis < 1.0:
                score += int(self.weights['visibility']['low'] * vis_factor)
            elif vis < 3.0:
                score += int(self.weights['visibility']['reduced'] * vis_factor)

        # Ceiling / Cloud base scoring (RWY 05 ILS 200ft vs RWY 23 RNAV 350ft)
        if ceiling_ft is not None:
            if ceiling_ft <= min_ceil:
                score += int(ceil_weights['below_minimums'] * ceil_factor)
            elif ceiling_ft < 500:
                score += int(ceil_weights['lifr'] * ceil_factor)
            elif ceiling_ft < 1000:
                score += int(ceil_weights['ifr'] * ceil_factor)
            elif ceiling_ft <= 1500 and vis is not None and vis < 3.0:
                score += 8

        # Extra risk when RWY 23 RNAV is forced in low-ceiling/visibility (loses RWY 05 ILS)
        if runway_info and runway_info.get('runway') == '23':
            if (ceiling_ft is not None and ceiling_ft <= 600) or (vis is not None and vis <= 1.5):
                score += 10

        # Wind gusts are more critical than sustained winds for landing/takeoff safety
        effective_wind = wind_gust if wind_gust is not None else wind

        # Crosswind scoring
        crosswind = self.calculate_crosswind(effective_wind, wind_dir, airport_code)
        if crosswind is not None:
            if crosswind > 25:
                score += int(self.weights['crosswind']['extreme'] * cross_factor)
            elif crosswind > 15:
                score += int(self.weights['crosswind']['high'] * cross_factor)
            elif crosswind > 10:
                score += int(self.weights['crosswind']['moderate'] * cross_factor)
        elif effective_wind is not None:
            if effective_wind > 40:
                score += int(self.weights['wind']['extreme'] * wind_factor)
            elif effective_wind > 30:
                score += int(self.weights['wind']['high'] * wind_factor)
            elif effective_wind > 20:
                score += int(self.weights['wind']['breezy'] * wind_factor)

        # Low-level wind shear from TAF
        if wind_shear is not None and wind_shear >= 30:
            score += 15

        # Snow on runway
        if snow_depth is not None and snow_depth > 0:
            if snow_depth > 6:
                score += 40
            elif snow_depth > 3:
                score += 25
            elif snow_depth > 1:
                score += 15

        # Active precipitation
        if precip is not None and precip > 0:
            if temp is not None and temp < 32:
                if precip > 0.3:
                    score += 30
                elif precip > 0.1:
                    score += 20
                else:
                    score += 10
            else:
                if precip > 0.5:
                    score += 15
                elif precip > 0.1:
                    score += 8

        # Cloud cover / ceiling fallback when METAR/TAF ceiling unavailable
        if ceiling_ft is None and cloud_cover is not None and cloud_cover > 90 and vis is not None and vis < 5:
            score += 10

        # Freezing fog / Icing risk (major PUW winter cancellation trigger)
        is_freezing_fog = (
            temp is not None and temp <= 33 and (
                'fog' in conditions or 'freezing' in conditions
                or (vis is not None and vis < 1.5 and spread_f is not None and spread_f <= 3.0)
            )
        )
        if is_freezing_fog:
            score += int(self.weights['icing']['base'] * icing_factor)
        elif temp is not None and temp < 32:
            if humidity is not None and humidity > 80 and precip is not None and precip > 0:
                score += int(20 * icing_factor)
            elif 'snow' in conditions or 'ice' in conditions or 'freezing' in conditions:
                score += int(15 * icing_factor)

        return score

    def _describe_weather(self, weather, airport_code="KPUW"):
        """
        Generate human-readable weather description matching all risk-contributing factors
        (never returns 'Good conditions' when crosswind/ceiling/wind-shear triggers fired).
        """
        if not weather:
            return "No data"

        parts = []
        vis = weather.get('visibility_miles')
        ceiling_ft = weather.get('ceiling_ft')
        flt_cat = weather.get('flight_category')
        wind = weather.get('wind_speed_knots')
        wind_dir = weather.get('wind_direction')
        wind_gust = weather.get('wind_gust_knots')
        wind_shear = weather.get('wind_shear_kts')
        temp = weather.get('temperature_f')
        snow_depth = weather.get('snow_depth_in')
        precip = weather.get('precipitation_in')
        conditions = weather.get('conditions', '')

        # Ceiling / Flight Category
        if ceiling_ft is not None and ceiling_ft < 1000:
            cat_label = flt_cat or ("LIFR" if ceiling_ft < 500 else "IFR")
            parts.append(f"{cat_label} ceiling {ceiling_ft}ft")
        elif ceiling_ft is not None and ceiling_ft <= 1500 and vis is not None and vis < 3.0:
            parts.append(f"Low ceiling {ceiling_ft}ft")

        # Visibility
        if vis is not None:
            if vis < 1.0:
                parts.append(f"Low visibility ({vis:.1f}mi)")
            elif vis < 3.0:
                parts.append(f"Reduced visibility ({vis:.1f}mi)")

        # Wind & Crosswind
        effective_wind = wind_gust if wind_gust is not None else wind
        crosswind = self.calculate_crosswind(effective_wind, wind_dir, airport_code)
        if crosswind is not None and crosswind > 10:
            parts.append(f"Crosswind {crosswind:.0f}kt")
        elif wind_gust is not None and wind_gust > 15 and wind is not None:
            parts.append(f"Gusty winds ({wind:.0f}kt gusting {wind_gust:.0f}kt)")
        elif wind is not None and wind > 20:
            parts.append(f"High wind ({wind:.0f}kt)")

        if wind_shear is not None and wind_shear >= 30:
            parts.append(f"Wind shear {wind_shear}kt")

        # Snow depth
        if snow_depth is not None and snow_depth > 0:
            parts.append(f"{snow_depth:.1f}\" snow on ground")

        # Active precipitation
        if precip is not None and precip > 0.05:
            if temp is not None and temp < 32:
                parts.append(f"Freezing precip ({precip:.2f}\")")
            else:
                parts.append(f"Rain ({precip:.2f}\")")

        # Temperature (if freezing)
        if temp is not None and temp < 32:
            parts.append(f"Freezing ({temp:.0f}°F)")

        # Conditions text (if notable)
        if conditions and any(word in conditions.lower() for word in ['storm', 'thunder', 'heavy', 'ice', 'fog', 'freezing']):
            parts.append(conditions)

        if not parts:
            return "Good conditions"

        return ", ".join(parts)
