import requests
import xml.etree.ElementTree as ET
import logging
import threading
from datetime import datetime, timezone

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class FAAStatusAPI:
    """
    Fetches official FAA NAS Status airport delay/closure information
    using the structured XML feed (https://nasstatus.faa.gov/api/airport-status-information)
    with a 15-minute TTL cache so SEA and BOI share one lightweight (~2.6 KB) request.
    """
    CACHE_TTL_SECONDS = 900  # 15 minutes

    def __init__(self, usage_callback=None):
        self.url = "https://nasstatus.faa.gov/api/airport-status-information"
        self.usage_callback = usage_callback
        self._lock = threading.Lock()
        self._cached_statuses = {}
        self._last_fetched = None

    def _fetch_all_statuses(self):
        now = datetime.now(timezone.utc)
        with self._lock:
            if (
                self._last_fetched
                and (now - self._last_fetched).total_seconds() < self.CACHE_TTL_SECONDS
                and self._cached_statuses is not None
            ):
                return self._cached_statuses

        statuses = {}
        try:
            if self.usage_callback:
                self.usage_callback("faa", 1)
            response = requests.get(self.url, timeout=10)
            response.raise_for_status()
            root = ET.fromstring(response.text)

            for delay_type in root.findall("Delay_type"):
                # 1. Ground Stop Programs
                for gs_list in delay_type.findall("Ground_Stop_List"):
                    for program in gs_list.findall("Program"):
                        arpt = (program.findtext("ARPT") or "").strip().upper()
                        reason = (program.findtext("Reason") or "Ground Stop").strip()
                        end_time = (program.findtext("End_Time") or "").strip()
                        if arpt:
                            details = f"{reason}" + (f" (until {end_time})" if end_time else "")
                            statuses[arpt] = {"status": "Ground Stop", "details": details}

                # 2. Ground Delay Programs
                for gd_list in delay_type.findall("Ground_Delay_List"):
                    for gd in gd_list.findall("Ground_Delay"):
                        arpt = (gd.findtext("ARPT") or "").strip().upper()
                        reason = (gd.findtext("Reason") or "Ground Delay").strip()
                        avg = (gd.findtext("Avg") or "").strip()
                        if arpt and arpt not in statuses:
                            details = f"{reason}" + (f" (avg {avg})" if avg else "")
                            statuses[arpt] = {"status": "Ground Delay", "details": details}

                # 3. General Arrival/Departure Delays
                for ad_list in delay_type.findall("Arrival_Departure_Delay_List"):
                    for delay in ad_list.findall("Delay"):
                        arpt = (delay.findtext("ARPT") or "").strip().upper()
                        reason = (delay.findtext("Reason") or "Delays reported").strip()
                        arr_dep = delay.find("Arrival_Departure")
                        min_d = arr_dep.findtext("Min") if arr_dep is not None else ""
                        max_d = arr_dep.findtext("Max") if arr_dep is not None else ""
                        if arpt and arpt not in statuses:
                            range_str = f" ({min_d}-{max_d})" if (min_d and max_d) else ""
                            statuses[arpt] = {"status": "Delay", "details": f"{reason}{range_str}"}

                # 4. Airport Closures
                for cl_list in delay_type.findall("Airport_Closure_List"):
                    for airport in cl_list.findall("Airport"):
                        arpt = (airport.findtext("ARPT") or "").strip().upper()
                        reason = (airport.findtext("Reason") or "Airport Closed").strip()
                        if arpt:
                            statuses[arpt] = {"status": "Closed", "details": reason}

            with self._lock:
                self._cached_statuses = statuses
                self._last_fetched = datetime.now(timezone.utc)
            return statuses

        except Exception as e:
            logger.error(f"Failed to fetch FAA NAS status: {e}")
            with self._lock:
                if self._cached_statuses:
                    return self._cached_statuses
            return None

    def get_airport_status(self, airport_code):
        """
        Returns status dictionary for an IATA airport code (e.g. 'SEA', 'BOI'):
        {
            "status": "Normal" | "Ground Stop" | "Ground Delay" | "Delay" | "Closed" | "Unknown",
            "details": "..."
        }
        """
        code = (airport_code or "").strip().upper()
        if len(code) == 4 and code.startswith("K"):
            code = code[1:]

        all_statuses = self._fetch_all_statuses()
        if all_statuses is None:
            return {"status": "Unknown", "details": "Could not fetch FAA NAS status."}
        return all_statuses.get(code, {"status": "Normal", "details": "No delays reported."})


if __name__ == "__main__":
    faa = FAAStatusAPI()
    print("SEA:", faa.get_airport_status("SEA"))
    print("BOI:", faa.get_airport_status("BOI"))
