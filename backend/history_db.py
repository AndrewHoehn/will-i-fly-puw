import sqlite3
import os
import json
import logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

class HistoryDatabase:
    def __init__(self, db_path=None):
        # 1. Determine base path
        if db_path is None:
            if os.path.exists("/data"):
                self.db_path = "/data/history.db"
            else:
                self.db_path = "history.db"
        else:
            self.db_path = db_path

        # 2. Apply DATA_DIR or local path if it's just a filename
        if os.path.basename(self.db_path) == self.db_path:
            data_dir = os.getenv("DATA_DIR")
            if data_dir:
                self.db_path = os.path.join(data_dir, self.db_path)
            else:
                # Local development: Use path relative to this file
                base_dir = os.path.dirname(os.path.abspath(__file__))
                self.db_path = os.path.join(base_dir, self.db_path)

        self._init_db()

    def _get_conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
        except Exception:
            pass
        return conn

    def _ensure_columns(self, conn, table_name, columns_dict):
        """Safely add missing columns via ALTER TABLE for backward-compatible migrations."""
        cursor = conn.execute(f"PRAGMA table_info({table_name})")
        existing = {row[1] for row in cursor.fetchall()}
        for col_name, col_type in columns_dict.items():
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}")
                logger.info(f"Migrated {table_name}: added column {col_name} ({col_type})")

    def _init_db(self):
        """Creates the tables if they don't exist."""
        # Historical flights table (completed flights for analysis)
        create_historical_sql = """
        CREATE TABLE IF NOT EXISTS historical_flights (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            flight_number TEXT,
            flight_date TEXT,
            is_cancelled INTEGER,
            visibility_miles REAL,
            wind_speed_knots REAL,
            temp_f REAL,
            snowfall_cm REAL,
            weather_code INTEGER,
            puw_visibility_miles REAL,
            puw_wind_speed_knots REAL,
            puw_wind_direction REAL,
            puw_temp_f REAL,
            puw_weather_code INTEGER,
            origin_airport TEXT,
            origin_visibility_miles REAL,
            origin_wind_speed_knots REAL,
            origin_wind_direction REAL,
            origin_temp_f REAL,
            origin_weather_code INTEGER,
            dest_airport TEXT,
            dest_visibility_miles REAL,
            dest_wind_speed_knots REAL,
            dest_wind_direction REAL,
            dest_temp_f REAL,
            dest_weather_code INTEGER,
            puw_wind_gust_knots REAL,
            puw_precipitation_in REAL,
            puw_snow_depth_in REAL,
            puw_cloud_cover_pct REAL,
            puw_pressure_mb REAL,
            puw_humidity_pct REAL,
            puw_conditions TEXT,
            origin_wind_gust_knots REAL,
            origin_precipitation_in REAL,
            origin_snow_depth_in REAL,
            origin_cloud_cover_pct REAL,
            origin_pressure_mb REAL,
            origin_humidity_pct REAL,
            origin_conditions TEXT,
            dest_wind_gust_knots REAL,
            dest_precipitation_in REAL,
            dest_snow_depth_in REAL,
            dest_cloud_cover_pct REAL,
            dest_pressure_mb REAL,
            dest_humidity_pct REAL,
            dest_conditions TEXT
        );
        """

        # Active flights table (current/upcoming flights cache)
        create_active_sql = """
        CREATE TABLE IF NOT EXISTS active_flights (
            flight_id TEXT PRIMARY KEY,
            number TEXT,
            airline TEXT,
            origin TEXT,
            destination TEXT,
            scheduled_time_str TEXT,
            actual_time_str TEXT,
            revised_time_str TEXT,
            runway_time_str TEXT,
            status TEXT,
            type TEXT,
            aircraft_reg TEXT,
            aircraft_model TEXT,
            last_updated TEXT
        );
        """

        # Metadata table for tracking sync times
        create_metadata_sql = """
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """

        # History log table for prediction tracking
        create_history_log_sql = """
        CREATE TABLE IF NOT EXISTS history_log (
            flight_id TEXT PRIMARY KEY,
            number TEXT,
            scheduled_time TEXT,
            actual_time TEXT,
            status TEXT,
            predicted_risk REAL,
            predicted_level TEXT,
            weather_visibility REAL,
            weather_wind REAL,
            weather_temp REAL,
            weather_code INTEGER,
            timestamp TEXT
        );
        """

        create_adsb_sql = """
        CREATE TABLE IF NOT EXISTS adsb_sightings (
            flight_ident TEXT NOT NULL,
            hex TEXT,
            reg TEXT,
            seen_at TEXT NOT NULL,
            lat REAL,
            lon REAL,
            alt_baro REAL,
            ground_speed REAL,
            event_type TEXT,
            PRIMARY KEY (flight_ident, seen_at)
        );
        """

        create_index_sql = """
        CREATE INDEX IF NOT EXISTS idx_weather ON historical_flights (visibility_miles, wind_speed_knots);
        """

        create_active_time_index = """
        CREATE INDEX IF NOT EXISTS idx_active_scheduled ON active_flights (scheduled_time_str);
        """

        try:
            with self._get_conn() as conn:
                conn.execute(create_historical_sql)
                conn.execute(create_active_sql)
                conn.execute(create_metadata_sql)
                conn.execute(create_history_log_sql)
                conn.execute(create_adsb_sql)
                conn.execute(create_index_sql)
                conn.execute(create_active_time_index)

                # Safe schema migrations for existing production DBs
                self._ensure_columns(conn, "historical_flights", {
                    "flight_id": "TEXT",
                    "scheduled_time": "TEXT",
                    "puw_ceiling_ft": "REAL",
                    "puw_flight_category": "TEXT",
                    "origin_ceiling_ft": "REAL",
                    "dest_ceiling_ft": "REAL",
                    "status_source": "TEXT",
                    "raw_status": "TEXT",
                    "cancellation_code": "TEXT"
                })
                self._ensure_columns(conn, "history_log", {
                    "raw_predicted_risk": "REAL"
                })
                conn.execute("CREATE INDEX IF NOT EXISTS idx_hist_flight_id ON historical_flights (flight_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_hist_date_num ON historical_flights (flight_date, flight_number)")
        except Exception as e:
            logger.error(f"Failed to init history DB: {e}")

    def get_daily_flight_counts(self, days_back=7):
        """
        Returns a dictionary of { 'YYYY-MM-DD': count } for the last N days.
        Checks both active_flights and historical_flights to prevent redundant gap backfills.
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()

            counts = {}
            for table, col in [("active_flights", "scheduled_time_str"), ("historical_flights", "flight_date")]:
                query = f"""
                SELECT substr({col}, 1, 10) as day, COUNT(*) as count
                FROM {table}
                WHERE substr({col}, 1, 10) >= date('now', ?)
                GROUP BY day
                """
                cursor.execute(query, (f'-{days_back} days',))
                for day, cnt in cursor.fetchall():
                    if day:
                        counts[day] = max(counts.get(day, 0), cnt or 0)

            conn.close()
            return counts
        except Exception as e:
            logger.error(f"Failed to get daily flight counts: {e}")
            return {}

    def add_flight(self, data):
        """
        data: dict with keys matching columns
        """
        # Check for duplicates (Flight Number + Date)
        check_sql = "SELECT id FROM historical_flights WHERE flight_number = ? AND flight_date = ?"
        insert_sql = """
        INSERT INTO historical_flights (
            flight_number, flight_date, is_cancelled, 
            visibility_miles, wind_speed_knots, temp_f, 
            snowfall_cm, weather_code
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        try:
            with self._get_conn() as conn:
                # Check
                cursor = conn.execute(check_sql, (data.get('flight_number'), data.get('flight_date')))
                if cursor.fetchone():
                    return # Already exists

                # Insert
                conn.execute(insert_sql, (
                    data.get('flight_number'),
                    data.get('flight_date'),
                    1 if data.get('is_cancelled') else 0,
                    data.get('visibility_miles'),
                    data.get('wind_speed_knots'),
                    data.get('temp_f'),
                    data.get('snowfall_cm'),
                    data.get('weather_code')
                ))
        except Exception as e:
            logger.error(f"Failed to insert flight: {e}")

    def find_similar_flights(self, visibility=None, wind=None, temp=None):
        """
        Finds flights with similar weather conditions.
        Returns (total_count, cancelled_count)
        """
        # Base query
        sql = "SELECT count(*), sum(is_cancelled) FROM historical_flights WHERE 1=1"
        params = []

        # Visibility Logic (Find flights with WORSE or SIMILAR visibility)
        # If vis is low (< 2mi), look for flights with vis <= current + 0.5
        if visibility is not None:
            if visibility < 2.0:
                sql += " AND visibility_miles <= ?"
                params.append(visibility + 0.5)
            else:
                # For good visibility, just ensure it wasn't terrible
                sql += " AND visibility_miles > 2.0"

        # Wind Logic (Find flights with HIGHER or SIMILAR wind)
        if wind is not None:
            if wind > 15:
                sql += " AND wind_speed_knots >= ?"
                params.append(wind - 5)
        
        # Temp/Snow Logic (Freezing)
        if temp is not None and temp < 34:
             sql += " AND temp_f < 34"

        try:
            with self._get_conn() as conn:
                cursor = conn.execute(sql, params)
                row = cursor.fetchone()
                if row:
                    total = row[0] or 0
                    cancelled = row[1] or 0
                    return total, cancelled
        except Exception as e:
            logger.error(f"Query failed: {e}")
        
        return 0, 0

    def get_recent_stats(self, days=30):
        """
        Returns cancellation stats for the last N days.
        Only counts flights that have actually occurred (not future flights).
        """
        try:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            c = conn.cursor()

            # Calculate cutoff date (start of period)
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")

            # Only count flights up to today (exclude future flights)
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

            c.execute("""
                SELECT COUNT(*),
                       SUM(CASE WHEN is_cancelled = 1 THEN 1 ELSE 0 END)
                FROM (
                    SELECT
                        COALESCE(
                            NULLIF(flight_id, ''),
                            flight_number || '-' || substr(flight_date, 1, 10) || '-' || COALESCE(origin_airport, '') || '-' || COALESCE(dest_airport, '')
                        ) as leg_key,
                        MAX(is_cancelled) as is_cancelled
                    FROM historical_flights
                    WHERE substr(flight_date, 1, 10) >= ? AND substr(flight_date, 1, 10) <= ?
                    GROUP BY leg_key
                )
            """, (cutoff, today))

            row = c.fetchone()
            conn.close()

            total = row[0] or 0
            cancelled = row[1] or 0
            rate = (cancelled / total * 100) if total > 0 else 0.0

            return {
                "total": total,
                "cancelled": cancelled,
                "rate": rate
            }
        except Exception as e:
            logger.error(f"Error getting stats: {e}")
            return {"total": 0, "cancelled": 0, "rate": 0.0}

    # Active Flights Management
    def upsert_active_flight(self, flight_data):
        """
        Insert or update an active flight.
        flight_data: dict with flight information
        """
        upsert_sql = """
        INSERT OR REPLACE INTO active_flights (
            flight_id, number, airline, origin, destination,
            scheduled_time_str, actual_time_str, revised_time_str, runway_time_str,
            status, type, aircraft_reg, aircraft_model, last_updated
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        try:
            with self._get_conn() as conn:
                from datetime import datetime, timezone
                conn.execute(upsert_sql, (
                    flight_data.get('id'),
                    flight_data.get('number'),
                    flight_data.get('airline'),
                    flight_data.get('origin'),
                    flight_data.get('destination'),
                    flight_data.get('scheduled_time_str'),
                    flight_data.get('actual_time_str'),
                    flight_data.get('revised_time_str'),
                    flight_data.get('runway_time_str'),
                    flight_data.get('status'),
                    flight_data.get('type'),
                    flight_data.get('aircraft_reg'),
                    flight_data.get('aircraft_model'),
                    datetime.now(timezone.utc).isoformat()
                ))
        except Exception as e:
            logger.error(f"Failed to upsert active flight: {e}")

    def get_all_active_flights(self):
        """
        Returns all active flights from the database.
        Maps flight_id to id for backward compatibility.
        """
        try:
            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("SELECT * FROM active_flights")
                rows = cursor.fetchall()
                flights = []
                for row in rows:
                    flight = dict(row)
                    # Map flight_id to id for backward compatibility
                    if 'flight_id' in flight:
                        flight['id'] = flight['flight_id']
                    flights.append(flight)
                return flights
        except Exception as e:
            logger.error(f"Failed to fetch active flights: {e}")
            return []

    def cleanup_old_flights(self, days_back=7):
        """
        Remove active flights older than specified days.
        """
        try:
            from datetime import datetime, timedelta, timezone
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days_back)).isoformat()

            with self._get_conn() as conn:
                conn.execute("""
                    DELETE FROM active_flights
                    WHERE scheduled_time_str < ?
                """, (cutoff,))
                deleted = conn.total_changes
                logger.info(f"Cleaned up {deleted} old active flights")
        except Exception as e:
            logger.error(f"Failed to cleanup old flights: {e}")

    # Metadata Management
    def set_metadata(self, key, value):
        """
        Store a metadata value.
        """
        try:
            with self._get_conn() as conn:
                conn.execute("""
                    INSERT OR REPLACE INTO metadata (key, value)
                    VALUES (?, ?)
                """, (key, value))
        except Exception as e:
            logger.error(f"Failed to set metadata: {e}")

    def get_metadata(self, key, default=None):
        """
        Retrieve a metadata value.
        """
        try:
            with self._get_conn() as conn:
                cursor = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,))
                row = cursor.fetchone()
                return row[0] if row else default
        except Exception as e:
            logger.error(f"Failed to get metadata: {e}")
            return default

    def increment_api_usage(self, provider, count=1):
        """Track daily external API call counts in metadata table."""
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            key = f"api_usage_{today}"
            with self._get_conn() as conn:
                cursor = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,))
                row = cursor.fetchone()
                usage = json.loads(row[0]) if (row and row[0]) else {}
                usage[provider] = int(usage.get(provider, 0)) + int(count)
                conn.execute(
                    "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                    (key, json.dumps(usage))
                )
        except Exception as e:
            logger.debug(f"Failed to increment API usage for {provider}: {e}")

    def get_api_usage(self, days=7):
        """Return API usage counts for the last N UTC days."""
        result = []
        totals = {}
        try:
            with self._get_conn() as conn:
                for i in range(days):
                    day = (datetime.now(timezone.utc) - timedelta(days=i)).strftime("%Y-%m-%d")
                    key = f"api_usage_{day}"
                    cursor = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,))
                    row = cursor.fetchone()
                    counts = json.loads(row[0]) if (row and row[0]) else {}
                    result.append({"date": day, "counts": counts, "total": sum(counts.values())})
                    for prov, cnt in counts.items():
                        totals[prov] = totals.get(prov, 0) + int(cnt)
        except Exception as e:
            logger.error(f"Failed to get API usage: {e}")
        return {"days": result, "totals": totals}

    # History Log Management (for prediction tracking)
    def log_prediction(self, flight, weather, risk_score, allow_overwrite=True):
        """
        Logs a flight prediction to the history_log table.
        Stores both calibrated predicted_risk and uncalibrated raw_predicted_risk.
        Never overwrites an already-logged prediction once the flight's scheduled time has passed.
        """
        if not risk_score:
            return

        flight_id = flight.get('id')
        if not flight_id:
            return

        insert_sql = """
        INSERT OR REPLACE INTO history_log (
            flight_id, number, scheduled_time, actual_time, status,
            predicted_risk, predicted_level, raw_predicted_risk,
            weather_visibility, weather_wind, weather_temp, weather_code,
            timestamp
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """

        try:
            weather_dict = weather.dict() if hasattr(weather, 'dict') else weather
            vis = weather_dict.get('visibility_miles') if weather_dict else None
            wind = weather_dict.get('wind_speed_knots') if weather_dict else None
            temp = weather_dict.get('temperature_f') if weather_dict else None
            code = weather_dict.get('weather_code') if weather_dict else None

            calibrated_score = risk_score.score if hasattr(risk_score, 'score') else risk_score
            risk_level = risk_score.risk_level if hasattr(risk_score, 'risk_level') else None
            raw_score = None
            if hasattr(risk_score, 'breakdown') and isinstance(risk_score.breakdown, dict):
                raw_score = risk_score.breakdown.get('final_score', calibrated_score)
            else:
                raw_score = calibrated_score

            sched_val = flight.get('scheduled_time_str') or flight.get('scheduled_time')
            if hasattr(sched_val, 'isoformat'):
                sched_val = sched_val.isoformat()
            actual_val = flight.get('actual_time_str') or flight.get('actual_time')
            if hasattr(actual_val, 'isoformat'):
                actual_val = actual_val.isoformat()

            with self._get_conn() as conn:
                if not allow_overwrite:
                    existing = conn.execute(
                        "SELECT flight_id FROM history_log WHERE flight_id = ?",
                        (flight_id,)
                    ).fetchone()
                    if existing:
                        return

                conn.execute(insert_sql, (
                    flight_id,
                    flight.get('number'),
                    sched_val,
                    actual_val,
                    flight.get('status'),
                    calibrated_score,
                    risk_level,
                    raw_score,
                    vis, wind, temp, code,
                    datetime.now(timezone.utc).isoformat()
                ))
        except Exception as e:
            logger.error(f"Failed to log prediction: {e}")

    def get_historical_predictions(self):
        """
        Returns a map of flight_id -> {score, level} from the history log.
        """
        try:
            with self._get_conn() as conn:
                cursor = conn.execute("""
                    SELECT flight_id, predicted_risk, predicted_level
                    FROM history_log
                """)
                rows = cursor.fetchall()
                return {
                    row[0]: {
                        'score': row[1],
                        'level': row[2]
                    }
                    for row in rows if row[0]
                }
        except Exception as e:
            logger.error(f"Failed to get historical predictions: {e}")
            return {}

    def get_monthly_statistics(self):
        """
        Returns monthly statistics from historical_flights table.
        Groups by year-month and returns total flights, cancellations, and rate.
        """
        try:
            with self._get_conn() as conn:
                cursor = conn.execute("""
                    SELECT
                        strftime('%Y-%m', flight_date) as month,
                        COUNT(*) as total_flights,
                        SUM(CASE WHEN is_cancelled = 1 THEN 1 ELSE 0 END) as cancelled,
                        AVG(visibility_miles) as avg_visibility,
                        AVG(wind_speed_knots) as avg_wind,
                        AVG(temp_f) as avg_temp
                    FROM historical_flights
                    WHERE flight_date IS NOT NULL
                    GROUP BY strftime('%Y-%m', flight_date)
                    ORDER BY month DESC
                """)
                rows = cursor.fetchall()

                results = []
                for row in rows:
                    month, total, cancelled, avg_vis, avg_wind, avg_temp = row
                    cancelled = cancelled or 0
                    rate = (cancelled / total * 100) if total > 0 else 0.0

                    results.append({
                        'month': month,
                        'total_flights': total,
                        'cancelled': cancelled,
                        'cancellation_rate': round(rate, 1),
                        'avg_visibility': round(avg_vis, 1) if avg_vis else None,
                        'avg_wind': round(avg_wind, 1) if avg_wind else None,
                        'avg_temp': round(avg_temp, 1) if avg_temp else None
                    })
                
                return results
        except Exception as e:
            logger.error(f"Failed to get monthly statistics: {e}")
            return []

    def get_history_range(self):
        """
        Returns stats about the historical data range.
        """
        try:
            with self._get_conn() as conn:
                cursor = conn.execute("""
                    SELECT 
                        MIN(flight_date), 
                        MAX(flight_date), 
                        COUNT(*) 
                    FROM historical_flights
                """)
                row = cursor.fetchone()
                
                if not row or not row[0]:
                    return {
                        "start_date": None,
                        "end_date": None,
                        "total_flights": 0,
                        "days_covered": 0
                    }
                
                start_date = row[0]
                end_date = row[1]
                total = row[2]
                
                # Calculate days covered
                from datetime import datetime
                try:
                    # Handle potential different date formats
                    # Replace Z with +00:00 for ISO format compliance
                    start_iso = start_date.replace("Z", "+00:00")
                    end_iso = end_date.replace("Z", "+00:00")
                    
                    d1 = datetime.fromisoformat(start_iso)
                    d2 = datetime.fromisoformat(end_iso)
                    
                    # Make both naive to avoid "can't subtract offset-naive and offset-aware" errors
                    if d1.tzinfo:
                        d1 = d1.replace(tzinfo=None)
                    if d2.tzinfo:
                        d2 = d2.replace(tzinfo=None)
                        
                    days = (d2 - d1).days + 1
                except Exception as e:
                    logger.error(f"Date calculation error: {e}")
                    days = 0
                    
                return {
                    "start_date": start_date,
                    "end_date": end_date,
                    "total_flights": total,
                    "days_covered": days
                }
        except Exception as e:
            logger.error(f"Failed to get history range: {e}")
            return {
                "start_date": None,
                "end_date": None,
                "total_flights": 0,
                "days_covered": 0
            }

    # ===== MULTI-AIRPORT WEATHER METHODS =====

    def add_flight_multi_weather(self, data):
        """
        Add or update a flight with comprehensive multi-airport weather data.
        Deduplicates by flight_id first, then by (flight_number, flight_date, origin_airport, dest_airport)
        so same-day multi-leg flights (e.g., AS 2100 BOI->PUW and PUW->BOI) do not collide.
        """
        flight_id = data.get('flight_id')
        flight_number = data.get('flight_number')
        flight_date = data.get('flight_date')
        origin_airport = data.get('origin_airport')
        dest_airport = data.get('dest_airport')
        puw_weather = data.get('puw_weather') or {}
        origin_weather = data.get('origin_weather') or {}
        dest_weather = data.get('dest_weather') or {}

        insert_sql = """
        INSERT INTO historical_flights (
            flight_id, scheduled_time,
            flight_number, flight_date, is_cancelled,
            raw_status, status_source,
            visibility_miles, wind_speed_knots, temp_f, snowfall_cm, weather_code,
            puw_visibility_miles, puw_wind_speed_knots, puw_wind_direction, puw_temp_f, puw_weather_code,
            puw_ceiling_ft, puw_flight_category,
            origin_airport,
            origin_visibility_miles, origin_wind_speed_knots, origin_wind_direction, origin_temp_f, origin_weather_code,
            origin_ceiling_ft,
            dest_airport,
            dest_visibility_miles, dest_wind_speed_knots, dest_wind_direction, dest_temp_f, dest_weather_code,
            dest_ceiling_ft,
            puw_wind_gust_knots, puw_precipitation_in, puw_snow_depth_in,
            puw_cloud_cover_pct, puw_pressure_mb, puw_humidity_pct, puw_conditions,
            origin_wind_gust_knots, origin_precipitation_in, origin_snow_depth_in,
            origin_cloud_cover_pct, origin_pressure_mb, origin_humidity_pct, origin_conditions,
            dest_wind_gust_knots, dest_precipitation_in, dest_snow_depth_in,
            dest_cloud_cover_pct, dest_pressure_mb, dest_humidity_pct, dest_conditions
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """

        try:
            with self._get_conn() as conn:
                existing_row = None
                if flight_id:
                    existing_row = conn.execute(
                        "SELECT id, is_cancelled, puw_visibility_miles FROM historical_flights WHERE flight_id = ? LIMIT 1",
                        (flight_id,)
                    ).fetchone()
                if not existing_row and origin_airport and dest_airport:
                    existing_row = conn.execute(
                        """SELECT id, is_cancelled, puw_visibility_miles FROM historical_flights
                           WHERE flight_number = ? AND substr(flight_date, 1, 10) = ?
                             AND origin_airport = ? AND dest_airport = ? LIMIT 1""",
                        (flight_number, flight_date[:10] if flight_date else None, origin_airport, dest_airport)
                    ).fetchone()
                if not existing_row and not flight_id:
                    existing_row = conn.execute(
                        "SELECT id, is_cancelled, puw_visibility_miles FROM historical_flights WHERE flight_number = ? AND flight_date = ? LIMIT 1",
                        (flight_number, flight_date)
                    ).fetchone()

                is_canc_val = 1 if data.get('is_cancelled') else 0

                if existing_row:
                    row_id, prev_canc, prev_vis = existing_row
                    updates = []
                    params = []
                    if flight_id:
                        updates.append("flight_id = COALESCE(flight_id, ?)")
                        params.append(flight_id)
                    if data.get('scheduled_time'):
                        updates.append("scheduled_time = COALESCE(scheduled_time, ?)")
                        params.append(data.get('scheduled_time'))
                    if data.get('raw_status'):
                        updates.append("raw_status = ?")
                        params.append(data.get('raw_status'))
                    if data.get('status_source'):
                        updates.append("status_source = ?")
                        params.append(data.get('status_source'))
                    if data.get('force_status_update') or (is_canc_val == 1 and prev_canc != 1):
                        updates.append("is_cancelled = ?")
                        params.append(is_canc_val)
                    if prev_vis is None and puw_weather.get('visibility_miles') is not None:
                        updates.extend([
                            "visibility_miles = ?", "wind_speed_knots = ?", "temp_f = ?", "weather_code = ?",
                            "puw_visibility_miles = ?", "puw_wind_speed_knots = ?", "puw_wind_direction = ?",
                            "puw_temp_f = ?", "puw_weather_code = ?", "puw_ceiling_ft = ?", "puw_flight_category = ?",
                            "puw_wind_gust_knots = ?", "puw_precipitation_in = ?", "puw_snow_depth_in = ?",
                            "puw_cloud_cover_pct = ?", "puw_pressure_mb = ?", "puw_humidity_pct = ?", "puw_conditions = ?",
                            "origin_visibility_miles = COALESCE(origin_visibility_miles, ?)",
                            "origin_wind_speed_knots = COALESCE(origin_wind_speed_knots, ?)",
                            "origin_wind_direction = COALESCE(origin_wind_direction, ?)",
                            "origin_temp_f = COALESCE(origin_temp_f, ?)",
                            "origin_ceiling_ft = COALESCE(origin_ceiling_ft, ?)",
                            "dest_visibility_miles = COALESCE(dest_visibility_miles, ?)",
                            "dest_wind_speed_knots = COALESCE(dest_wind_speed_knots, ?)",
                            "dest_wind_direction = COALESCE(dest_wind_direction, ?)",
                            "dest_temp_f = COALESCE(dest_temp_f, ?)",
                            "dest_ceiling_ft = COALESCE(dest_ceiling_ft, ?)"
                        ])
                        params.extend([
                            puw_weather.get('visibility_miles'), puw_weather.get('wind_speed_knots'),
                            puw_weather.get('temp_f'), puw_weather.get('weather_code'),
                            puw_weather.get('visibility_miles'), puw_weather.get('wind_speed_knots'),
                            puw_weather.get('wind_direction'), puw_weather.get('temp_f'),
                            puw_weather.get('weather_code'), puw_weather.get('ceiling_ft'),
                            puw_weather.get('flight_category'), puw_weather.get('wind_gust_knots'),
                            puw_weather.get('precipitation_in'), puw_weather.get('snow_depth_in'),
                            puw_weather.get('cloud_cover_pct'), puw_weather.get('pressure_mb'),
                            puw_weather.get('humidity_pct'), puw_weather.get('conditions'),
                            origin_weather.get('visibility_miles'), origin_weather.get('wind_speed_knots'),
                            origin_weather.get('wind_direction'), origin_weather.get('temp_f'),
                            origin_weather.get('ceiling_ft'),
                            dest_weather.get('visibility_miles'), dest_weather.get('wind_speed_knots'),
                            dest_weather.get('wind_direction'), dest_weather.get('temp_f'),
                            dest_weather.get('ceiling_ft')
                        ])
                    if updates:
                        params.append(row_id)
                        conn.execute(f"UPDATE historical_flights SET {', '.join(updates)} WHERE id = ?", params)
                    return

                conn.execute(insert_sql, (
                    flight_id,
                    data.get('scheduled_time'),
                    flight_number,
                    flight_date,
                    is_canc_val,
                    data.get('raw_status'),
                    data.get('status_source'),
                    # Legacy columns (use PUW data for backward compatibility)
                    puw_weather.get('visibility_miles'),
                    puw_weather.get('wind_speed_knots'),
                    puw_weather.get('temp_f'),
                    None,
                    puw_weather.get('weather_code'),
                    # PUW weather - core fields
                    puw_weather.get('visibility_miles'),
                    puw_weather.get('wind_speed_knots'),
                    puw_weather.get('wind_direction'),
                    puw_weather.get('temp_f'),
                    puw_weather.get('weather_code'),
                    puw_weather.get('ceiling_ft'),
                    puw_weather.get('flight_category'),
                    # Origin airport
                    origin_airport,
                    origin_weather.get('visibility_miles'),
                    origin_weather.get('wind_speed_knots'),
                    origin_weather.get('wind_direction'),
                    origin_weather.get('temp_f'),
                    origin_weather.get('weather_code'),
                    origin_weather.get('ceiling_ft'),
                    # Dest airport
                    dest_airport,
                    dest_weather.get('visibility_miles'),
                    dest_weather.get('wind_speed_knots'),
                    dest_weather.get('wind_direction'),
                    dest_weather.get('temp_f'),
                    dest_weather.get('weather_code'),
                    dest_weather.get('ceiling_ft'),
                    # PUW weather - comprehensive fields
                    puw_weather.get('wind_gust_knots'),
                    puw_weather.get('precipitation_in'),
                    puw_weather.get('snow_depth_in'),
                    puw_weather.get('cloud_cover_pct'),
                    puw_weather.get('pressure_mb'),
                    puw_weather.get('humidity_pct'),
                    puw_weather.get('conditions'),
                    # Origin weather - comprehensive fields
                    origin_weather.get('wind_gust_knots'),
                    origin_weather.get('precipitation_in'),
                    origin_weather.get('snow_depth_in'),
                    origin_weather.get('cloud_cover_pct'),
                    origin_weather.get('pressure_mb'),
                    origin_weather.get('humidity_pct'),
                    origin_weather.get('conditions'),
                    # Dest weather - comprehensive fields
                    dest_weather.get('wind_gust_knots'),
                    dest_weather.get('precipitation_in'),
                    dest_weather.get('snow_depth_in'),
                    dest_weather.get('cloud_cover_pct'),
                    dest_weather.get('pressure_mb'),
                    dest_weather.get('humidity_pct'),
                    dest_weather.get('conditions')
                ))
                logger.info(f"Added flight {flight_number} ({origin_airport}->{dest_airport}) with multi-airport weather")
        except Exception as e:
            logger.error(f"Failed to insert multi-airport flight: {e}", exc_info=True)

    def find_similar_flights_multi_airport(self, puw_weather=None, origin_weather=None, dest_weather=None, flight_type=None):
        """
        Find flights with similar comprehensive weather conditions across multiple airports.
        Uses advanced pattern matching with wind gusts, precipitation, and snow depth.

        Args:
            puw_weather: dict with visibility_miles, wind_speed_knots, wind_gust_knots, temp_f,
                        precipitation_in, snow_depth_in
            origin_weather: dict (same structure)
            dest_weather: dict (same structure)
            flight_type: "arrival" or "departure" (affects which airports are weighted)

        Returns:
            (total_count, cancelled_count)
        """
        sql = "SELECT count(*), sum(is_cancelled) FROM historical_flights WHERE 1=1"
        params = []

        # For arrivals, origin weather matters more
        # For departures, destination weather matters more

        if flight_type == "arrival" and origin_weather:
            # Check origin visibility
            vis = origin_weather.get('visibility_miles')
            if vis is not None and vis < 3.0:
                sql += " AND origin_visibility_miles <= ?"
                params.append(vis + 0.5)

            # Check origin wind (prefer gusts)
            wind_gust = origin_weather.get('wind_gust_knots')
            wind = origin_weather.get('wind_speed_knots')
            effective_wind = wind_gust if wind_gust is not None else wind
            if effective_wind is not None and effective_wind > 20:
                sql += " AND (origin_wind_gust_knots >= ? OR origin_wind_speed_knots >= ?)"
                params.append(effective_wind - 5)
                params.append(effective_wind - 5)

            # Check origin snow depth
            snow = origin_weather.get('snow_depth_in')
            if snow is not None and snow > 1:
                sql += " AND origin_snow_depth_in >= ?"
                params.append(max(0, snow - 2))

            # Check origin precipitation
            precip = origin_weather.get('precipitation_in')
            if precip is not None and precip > 0.1:
                sql += " AND origin_precipitation_in >= ?"
                params.append(max(0, precip - 0.1))

        elif flight_type == "departure" and dest_weather:
            # Check destination visibility
            vis = dest_weather.get('visibility_miles')
            if vis is not None and vis < 3.0:
                sql += " AND dest_visibility_miles <= ?"
                params.append(vis + 0.5)

            # Check destination wind (prefer gusts)
            wind_gust = dest_weather.get('wind_gust_knots')
            wind = dest_weather.get('wind_speed_knots')
            effective_wind = wind_gust if wind_gust is not None else wind
            if effective_wind is not None and effective_wind > 20:
                sql += " AND (dest_wind_gust_knots >= ? OR dest_wind_speed_knots >= ?)"
                params.append(effective_wind - 5)
                params.append(effective_wind - 5)

            # Check destination snow depth
            snow = dest_weather.get('snow_depth_in')
            if snow is not None and snow > 1:
                sql += " AND dest_snow_depth_in >= ?"
                params.append(max(0, snow - 2))

            # Check destination precipitation
            precip = dest_weather.get('precipitation_in')
            if precip is not None and precip > 0.1:
                sql += " AND dest_precipitation_in >= ?"
                params.append(max(0, precip - 0.1))

        # Always check PUW weather for local conditions (comprehensive)
        if puw_weather:
            vis = puw_weather.get('visibility_miles')
            if vis is not None and vis < 3.0:
                sql += " AND puw_visibility_miles <= ?"
                params.append(vis + 0.5)

            wind_gust = puw_weather.get('wind_gust_knots')
            wind = puw_weather.get('wind_speed_knots')
            effective_wind = wind_gust if wind_gust is not None else wind
            if effective_wind is not None and effective_wind > 20:
                sql += " AND (puw_wind_gust_knots >= ? OR puw_wind_speed_knots >= ?)"
                params.append(effective_wind - 5)
                params.append(effective_wind - 5)

            snow = puw_weather.get('snow_depth_in')
            if snow is not None and snow > 1:
                sql += " AND puw_snow_depth_in >= ?"
                params.append(max(0, snow - 2))

            precip = puw_weather.get('precipitation_in')
            if precip is not None and precip > 0.1:
                sql += " AND puw_precipitation_in >= ?"
                params.append(max(0, precip - 0.1))

        try:
            with self._get_conn() as conn:
                cursor = conn.execute(sql, params)
                row = cursor.fetchone()
                if row:
                    total = row[0] or 0
                    cancelled = row[1] or 0
                    return total, cancelled
        except Exception as e:
            logger.error(f"Multi-airport query failed: {e}")

        return 0, 0

    def store_active_flight_with_prediction_multi(self, flight_data, risk_score, puw_weather, origin_weather, dest_weather):
        """
        Store active flight with multi-airport prediction in history_log.

        Args:
            flight_data: flight dict
            risk_score: RiskScore object
            puw_weather: dict
            origin_weather: dict
            dest_weather: dict
        """
        insert_sql = """
        INSERT OR REPLACE INTO history_log (
            flight_id, number, scheduled_time, actual_time, status,
            predicted_risk, predicted_level,
            puw_weather_visibility, puw_weather_wind, puw_weather_temp, puw_weather_code,
            origin_weather_visibility, origin_weather_wind, origin_weather_temp, origin_weather_code,
            dest_weather_visibility, dest_weather_wind, dest_weather_temp, dest_weather_code,
            weather_visibility, weather_wind, weather_temp, weather_code,
            timestamp
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """

        try:
            from datetime import datetime, timezone
            with self._get_conn() as conn:
                conn.execute(insert_sql, (
                    flight_data.get('id'),
                    flight_data.get('number'),
                    flight_data.get('scheduled_time'),
                    flight_data.get('actual_time'),
                    flight_data.get('status'),
                    risk_score.score if risk_score else None,
                    risk_score.risk_level if risk_score else None,
                    # PUW weather
                    puw_weather.get('visibility_miles') if puw_weather else None,
                    puw_weather.get('wind_speed_knots') if puw_weather else None,
                    puw_weather.get('temp_f') if puw_weather else None,
                    puw_weather.get('weather_code') if puw_weather else None,
                    # Origin weather
                    origin_weather.get('visibility_miles') if origin_weather else None,
                    origin_weather.get('wind_speed_knots') if origin_weather else None,
                    origin_weather.get('temp_f') if origin_weather else None,
                    origin_weather.get('weather_code') if origin_weather else None,
                    # Dest weather
                    dest_weather.get('visibility_miles') if dest_weather else None,
                    dest_weather.get('wind_speed_knots') if dest_weather else None,
                    dest_weather.get('temp_f') if dest_weather else None,
                    dest_weather.get('weather_code') if dest_weather else None,
                    # Legacy columns (use PUW)
                    puw_weather.get('visibility_miles') if puw_weather else None,
                    puw_weather.get('wind_speed_knots') if puw_weather else None,
                    puw_weather.get('temp_f') if puw_weather else None,
                    puw_weather.get('weather_code') if puw_weather else None,
                    datetime.now(timezone.utc).isoformat()
                ))
        except Exception as e:
            logger.error(f"Failed to store multi-airport prediction: {e}", exc_info=True)

    def get_flight_multi_airport_weather(self, flight_number, flight_date, flight_id=None):
        """
        Retrieve multi-airport weather data for a specific historical flight.
        Matches by flight_id first if provided, falling back to (flight_number, flight_date).
        """
        if hasattr(flight_date, 'strftime'):
            date_part = flight_date.strftime('%Y-%m-%d')
        elif isinstance(flight_date, str):
            date_part = flight_date[:10] if len(flight_date) >= 10 else flight_date
        else:
            return None

        conn = self._get_conn()
        cursor = conn.cursor()

        select_cols = """
            SELECT
                puw_visibility_miles, puw_wind_speed_knots, puw_wind_direction, puw_temp_f, puw_weather_code,
                puw_wind_gust_knots, puw_precipitation_in, puw_snow_depth_in,
                puw_cloud_cover_pct, puw_pressure_mb, puw_humidity_pct, puw_conditions,
                puw_ceiling_ft, puw_flight_category,
                origin_visibility_miles, origin_wind_speed_knots, origin_wind_direction, origin_temp_f, origin_weather_code,
                origin_wind_gust_knots, origin_precipitation_in, origin_snow_depth_in,
                origin_cloud_cover_pct, origin_pressure_mb, origin_humidity_pct, origin_conditions,
                origin_ceiling_ft,
                dest_visibility_miles, dest_wind_speed_knots, dest_wind_direction, dest_temp_f, dest_weather_code,
                dest_wind_gust_knots, dest_precipitation_in, dest_snow_depth_in,
                dest_cloud_cover_pct, dest_pressure_mb, dest_humidity_pct, dest_conditions,
                dest_ceiling_ft,
                origin_airport, dest_airport
            FROM historical_flights
        """

        row = None
        if flight_id:
            cursor.execute(select_cols + " WHERE flight_id = ? LIMIT 1", (flight_id,))
            row = cursor.fetchone()
        if not row:
            cursor.execute(
                select_cols + " WHERE flight_number = ? AND substr(flight_date, 1, 10) = ? LIMIT 1",
                (flight_number, date_part)
            )
            row = cursor.fetchone()
        conn.close()

        if not row:
            return None

        (puw_vis, puw_wind, puw_wind_dir, puw_temp, puw_code,
         puw_gust, puw_precip, puw_snow, puw_cloud, puw_pressure, puw_humidity, puw_conditions,
         puw_ceiling, puw_flt_cat,
         origin_vis, origin_wind, origin_wind_dir, origin_temp, origin_code,
         origin_gust, origin_precip, origin_snow, origin_cloud, origin_pressure, origin_humidity, origin_conditions,
         origin_ceiling,
         dest_vis, dest_wind, dest_wind_dir, dest_temp, dest_code,
         dest_gust, dest_precip, dest_snow, dest_cloud, dest_pressure, dest_humidity, dest_conditions,
         dest_ceiling,
         origin_airport, dest_airport) = row

        has_puw = puw_vis is not None
        has_origin = origin_vis is not None
        has_dest = dest_vis is not None

        if not (has_puw or has_origin or has_dest):
            return None

        result = {}

        if has_puw:
            result['KPUW'] = {
                'visibility_miles': puw_vis,
                'wind_speed_knots': puw_wind,
                'wind_direction': puw_wind_dir,
                'temperature_f': puw_temp,
                'weather_code': puw_code,
                'wind_gust_knots': puw_gust,
                'precipitation_in': puw_precip,
                'snow_depth_in': puw_snow,
                'cloud_cover_pct': puw_cloud,
                'pressure_mb': puw_pressure,
                'humidity_pct': puw_humidity,
                'conditions': puw_conditions,
                'ceiling_ft': puw_ceiling,
                'flight_category': puw_flt_cat
            }

        if has_origin and origin_airport:
            result[origin_airport] = {
                'visibility_miles': origin_vis,
                'wind_speed_knots': origin_wind,
                'wind_direction': origin_wind_dir,
                'temperature_f': origin_temp,
                'weather_code': origin_code,
                'wind_gust_knots': origin_gust,
                'precipitation_in': origin_precip,
                'snow_depth_in': origin_snow,
                'cloud_cover_pct': origin_cloud,
                'pressure_mb': origin_pressure,
                'humidity_pct': origin_humidity,
                'conditions': origin_conditions,
                'ceiling_ft': origin_ceiling
            }

        if has_dest and dest_airport:
            result[dest_airport] = {
                'visibility_miles': dest_vis,
                'wind_speed_knots': dest_wind,
                'wind_direction': dest_wind_dir,
                'temperature_f': dest_temp,
                'weather_code': dest_code,
                'wind_gust_knots': dest_gust,
                'precipitation_in': dest_precip,
                'snow_depth_in': dest_snow,
                'cloud_cover_pct': dest_cloud,
                'pressure_mb': dest_pressure,
                'humidity_pct': dest_humidity,
                'conditions': dest_conditions,
                'ceiling_ft': dest_ceiling
            }

        return result if result else None

    def update_flight_cancellation_status(self, flight_number, flight_date, is_cancelled, flight_id=None, raw_status=None, status_source=None):
        """
        Update the is_cancelled status for a historical flight.
        Matches by flight_id if available, otherwise (flight_number, flight_date).
        """
        try:
            with self._get_conn() as conn:
                if flight_id:
                    cur = conn.execute("""
                        UPDATE historical_flights
                        SET is_cancelled = ?,
                            raw_status = COALESCE(?, raw_status),
                            status_source = COALESCE(?, status_source)
                        WHERE flight_id = ?
                    """, (1 if is_cancelled else 0, raw_status, status_source, flight_id))
                    if cur.rowcount > 0:
                        return
                conn.execute("""
                    UPDATE historical_flights
                    SET is_cancelled = ?,
                        raw_status = COALESCE(?, raw_status),
                        status_source = COALESCE(?, status_source)
                    WHERE flight_number = ? AND substr(flight_date, 1, 10) = ?
                """, (1 if is_cancelled else 0, raw_status, status_source, flight_number, flight_date[:10] if flight_date else flight_date))
                logger.debug(f"Updated cancellation status for {flight_number} on {flight_date}")
        except Exception as e:
            logger.error(f"Failed to update cancellation status: {e}")

    def upsert_historical_flight_outcome(self, flight, is_cancelled, raw_status=None, status_source="aerodatabox"):
        """
        Ensure an active/completed flight outcome is recorded in historical_flights
        without waiting for a frontend /api/dashboard cache miss.
        """
        sched_str = flight.get('scheduled_time_str') or flight.get('scheduled_time')
        if hasattr(sched_str, 'isoformat'):
            sched_str = sched_str.isoformat()
        if not sched_str:
            return

        date_str = sched_str[:10]
        self.add_flight_multi_weather({
            'flight_id': flight.get('id') or flight.get('flight_id'),
            'scheduled_time': sched_str,
            'flight_number': flight.get('number'),
            'flight_date': date_str,
            'is_cancelled': bool(is_cancelled),
            'raw_status': raw_status or flight.get('status'),
            'status_source': status_source,
            'force_status_update': True,
            'origin_airport': flight.get('origin'),
            'dest_airport': flight.get('destination'),
            'puw_weather': {},
            'origin_weather': {},
            'dest_weather': {}
        })

    def record_adsb_sightings(self, sightings):
        """
        Store ADS-B sightings reported by a local collector near PUW.
        Returns number of rows inserted.
        """
        if not sightings:
            return 0
        sql = """
        INSERT OR REPLACE INTO adsb_sightings (
            flight_ident, hex, reg, seen_at, lat, lon, alt_baro, ground_speed, event_type
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        inserted = 0
        try:
            with self._get_conn() as conn:
                for s in sightings:
                    ident = (s.get('flight_ident') or s.get('flight') or '').strip().upper()
                    seen_at = s.get('seen_at') or datetime.now(timezone.utc).isoformat()
                    if not ident:
                        continue
                    conn.execute(sql, (
                        ident,
                        s.get('hex'),
                        s.get('reg'),
                        seen_at,
                        s.get('lat'),
                        s.get('lon'),
                        s.get('alt_baro'),
                        s.get('ground_speed'),
                        s.get('event_type', 'observed')
                    ))
                    inserted += 1
        except Exception as e:
            logger.error(f"Failed to record ADS-B sightings: {e}")
        return inserted

    def find_adsb_match(self, flight_number, aircraft_reg, scheduled_dt, window_minutes=90):
        """
        Check if local ADS-B collector observed this flight within ±window_minutes of scheduled_dt.
        Matches ICAO/IATA callsign variants (e.g., AS 2356 <-> ASA2356 / QXE2356) or aircraft registration.
        """
        if not scheduled_dt:
            return None
        try:
            clean_num = (flight_number or '').replace(' ', '').upper()
            candidates = {clean_num}
            if clean_num.startswith('AS'):
                num_part = clean_num[2:]
                candidates.add(f"ASA{num_part}")
                candidates.add(f"QXE{num_part}")
            elif clean_num.startswith('DL'):
                candidates.add(f"DAL{clean_num[2:]}")
            elif clean_num.startswith('UA'):
                candidates.add(f"UAL{clean_num[2:]}")

            start_iso = (scheduled_dt - timedelta(minutes=window_minutes)).isoformat()
            end_iso = (scheduled_dt + timedelta(minutes=window_minutes)).isoformat()

            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                placeholders = ",".join("?" for _ in candidates)
                params = list(candidates) + [start_iso, end_iso]
                query = f"""
                    SELECT * FROM adsb_sightings
                    WHERE (flight_ident IN ({placeholders})
                """
                if aircraft_reg and aircraft_reg != 'Unknown':
                    query += " OR UPPER(reg) = ?"
                    params.insert(len(candidates), aircraft_reg.strip().upper())
                query += ") AND seen_at >= ? AND seen_at <= ? ORDER BY seen_at DESC LIMIT 1"
                row = conn.execute(query, params).fetchone()
                return dict(row) if row else None
        except Exception as e:
            logger.debug(f"ADS-B match lookup failed: {e}")
            return None

    def analyze_feature_importance(self):
        """
        Analyze which weather factors correlate with actual flight cancellations.

        Returns dict with:
        - Feature correlations (visibility, wind, temp, etc.)
        - Cancellation rates by condition thresholds
        - Recommended scoring weights based on data
        """
        try:
            with self._get_conn() as conn:
                cursor = conn.cursor()

                # Get all flights with weather data and outcomes
                cursor.execute("""
                    SELECT
                        puw_visibility_miles, puw_wind_speed_knots, puw_wind_gust_knots,
                        puw_temp_f, puw_precipitation_in, puw_snow_depth_in,
                        puw_cloud_cover_pct, is_cancelled
                    FROM historical_flights
                    WHERE puw_visibility_miles IS NOT NULL
                        AND substr(flight_date, 1, 10) <= date('now')
                """)

                flights = cursor.fetchall()
                if len(flights) < 10:
                    return {"error": "Insufficient data", "flights_analyzed": len(flights)}

                total_flights = len(flights)
                total_cancelled = sum(1 for f in flights if f[7] == 1)
                baseline_rate = (total_cancelled / total_flights * 100) if total_flights > 0 else 0

                # Analyze each feature
                features = {
                    "visibility": self._analyze_visibility_importance(flights, baseline_rate),
                    "wind": self._analyze_wind_importance(flights, baseline_rate),
                    "temperature": self._analyze_temperature_importance(flights, baseline_rate),
                    "precipitation": self._analyze_precipitation_importance(flights, baseline_rate),
                    "snow": self._analyze_snow_importance(flights, baseline_rate)
                }

                return {
                    "total_flights": total_flights,
                    "total_cancelled": total_cancelled,
                    "baseline_cancellation_rate": round(baseline_rate, 2),
                    "features": features,
                    "recommendations": self._generate_recommendations(features, baseline_rate)
                }

        except Exception as e:
            logger.error(f"Error analyzing feature importance: {e}")
            return {"error": str(e)}

    def _analyze_visibility_importance(self, flights, baseline_rate):
        """Analyze visibility impact on cancellations."""
        thresholds = [0.5, 1.0, 3.0, 5.0]
        results = []

        for threshold in thresholds:
            matching = [f for f in flights if f[0] is not None and f[0] < threshold]
            if len(matching) >= 5:
                cancelled = sum(1 for f in matching if f[7] == 1)
                rate = (cancelled / len(matching) * 100) if len(matching) > 0 else 0
                lift = rate - baseline_rate

                results.append({
                    "condition": f"< {threshold} mi",
                    "flights": len(matching),
                    "cancelled": cancelled,
                    "rate": round(rate, 1),
                    "lift": round(lift, 1),
                    "significance": "high" if abs(lift) > 5 else ("medium" if abs(lift) > 2 else "low")
                })

        return results

    def _analyze_wind_importance(self, flights, baseline_rate):
        """Analyze wind speed impact on cancellations."""
        thresholds = [20, 30, 40]
        results = []

        for threshold in thresholds:
            # Use gust if available, otherwise sustained wind
            matching = [f for f in flights if (f[2] or f[1]) and (f[2] or f[1]) > threshold]
            if len(matching) >= 5:
                cancelled = sum(1 for f in matching if f[7] == 1)
                rate = (cancelled / len(matching) * 100) if len(matching) > 0 else 0
                lift = rate - baseline_rate

                results.append({
                    "condition": f"> {threshold} kt",
                    "flights": len(matching),
                    "cancelled": cancelled,
                    "rate": round(rate, 1),
                    "lift": round(lift, 1),
                    "significance": "high" if abs(lift) > 5 else ("medium" if abs(lift) > 2 else "low")
                })

        return results

    def _analyze_temperature_importance(self, flights, baseline_rate):
        """Analyze temperature impact (especially freezing conditions)."""
        results = []

        # Freezing temps
        matching = [f for f in flights if f[3] is not None and f[3] < 32]
        if len(matching) >= 5:
            cancelled = sum(1 for f in matching if f[7] == 1)
            rate = (cancelled / len(matching) * 100) if len(matching) > 0 else 0
            lift = rate - baseline_rate

            results.append({
                "condition": "< 32°F (freezing)",
                "flights": len(matching),
                "cancelled": cancelled,
                "rate": round(rate, 1),
                "lift": round(lift, 1),
                "significance": "high" if abs(lift) > 5 else ("medium" if abs(lift) > 2 else "low")
            })

        # Freezing + precipitation (icing)
        matching = [f for f in flights if f[3] is not None and f[3] < 32
                   and f[4] is not None and f[4] > 0]
        if len(matching) >= 5:
            cancelled = sum(1 for f in matching if f[7] == 1)
            rate = (cancelled / len(matching) * 100) if len(matching) > 0 else 0
            lift = rate - baseline_rate

            results.append({
                "condition": "< 32°F + precip (icing)",
                "flights": len(matching),
                "cancelled": cancelled,
                "rate": round(rate, 1),
                "lift": round(lift, 1),
                "significance": "high" if abs(lift) > 5 else ("medium" if abs(lift) > 2 else "low")
            })

        return results

    def _analyze_precipitation_importance(self, flights, baseline_rate):
        """Analyze precipitation impact."""
        thresholds = [0.1, 0.3, 0.5]
        results = []

        for threshold in thresholds:
            matching = [f for f in flights if f[4] is not None and f[4] > threshold]
            if len(matching) >= 5:
                cancelled = sum(1 for f in matching if f[7] == 1)
                rate = (cancelled / len(matching) * 100) if len(matching) > 0 else 0
                lift = rate - baseline_rate

                results.append({
                    "condition": f"> {threshold} in",
                    "flights": len(matching),
                    "cancelled": cancelled,
                    "rate": round(rate, 1),
                    "lift": round(lift, 1),
                    "significance": "high" if abs(lift) > 5 else ("medium" if abs(lift) > 2 else "low")
                })

        return results

    def _analyze_snow_importance(self, flights, baseline_rate):
        """Analyze snow depth impact."""
        thresholds = [1, 3, 6]
        results = []

        for threshold in thresholds:
            matching = [f for f in flights if f[5] is not None and f[5] > threshold]
            if len(matching) >= 5:
                cancelled = sum(1 for f in matching if f[7] == 1)
                rate = (cancelled / len(matching) * 100) if len(matching) > 0 else 0
                lift = rate - baseline_rate

                results.append({
                    "condition": f"> {threshold} in",
                    "flights": len(matching),
                    "cancelled": cancelled,
                    "rate": round(rate, 1),
                    "lift": round(lift, 1),
                    "significance": "high" if abs(lift) > 5 else ("medium" if abs(lift) > 2 else "low")
                })

        return results

    def _generate_recommendations(self, features, baseline_rate):
        """Generate recommendations based on feature analysis."""
        recommendations = []

        # Find high-impact features
        for feature_name, conditions in features.items():
            high_impact = [c for c in conditions if c.get('significance') == 'high']
            if high_impact:
                for condition in high_impact:
                    if condition['lift'] > 5:
                        recommendations.append({
                            "feature": feature_name,
                            "finding": f"{condition['condition']}: {condition['rate']}% cancel rate (+{condition['lift']}% above baseline)",
                            "action": "Consider increasing weight in scoring algorithm",
                            "data_quality": f"{condition['flights']} flights analyzed"
                        })
                    elif condition['lift'] < -5:
                        recommendations.append({
                            "feature": feature_name,
                            "finding": f"{condition['condition']}: {condition['rate']}% cancel rate ({condition['lift']}% below baseline)",
                            "action": "Current weight may be too high - consider reducing",
                            "data_quality": f"{condition['flights']} flights analyzed"
                        })

        # Check for features with no impact
        for feature_name, conditions in features.items():
            if all(c.get('significance') == 'low' for c in conditions):
                recommendations.append({
                    "feature": feature_name,
                    "finding": "No significant correlation with cancellations",
                    "action": "Consider reducing weight or removing from scoring",
                    "data_quality": f"Multiple thresholds analyzed"
                })

        if not recommendations:
            recommendations.append({
                "feature": "overall",
                "finding": "No strong correlations found yet",
                "action": "Continue collecting data - need more cancellation events for reliable analysis",
                "data_quality": f"Baseline rate: {baseline_rate:.1f}%"
            })

        return recommendations
