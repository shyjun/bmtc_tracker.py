#!/usr/bin/env python3
"""
BMTC Bus Tracker

Monitors a BMTC bus by calling BMTC's internal APIs and generates
notifications when the tracking becomes stale.

Run with -h for usage info.
"""

import atexit
import io
import json
import math
import os
import signal
import subprocess
import sys
import time
import warnings
from argparse import ArgumentParser
from datetime import datetime, timedelta
from typing import Any, Optional

warnings.filterwarnings("ignore", message=".*urllib3.*doesn't match a supported version")

import requests

from shapely.geometry import Point, LineString


################################################################################
# Constants
################################################################################

VERSION = "0.9.0"
NOTIFY_GAP_SECS = 20
SLEEP_HEARTBEAT_SECS = 30 * 60
SLEEP_GAP_SECS = 120

# Location-fallback direction/completion guards.
FB_DIR_MIN_MOVE_M = 120.0       # net movement needed before judging direction
FB_DIR_WINDOW_SECS = 180.0      # rolling position-history window
FB_DIR_MAX_ANGLE = 90.0         # max bearing error to call it "toward destination"
FB_DIR_CONFIRM_STREAK = 2       # consecutive "toward" polls before completing
FB_SOURCE_RADIUS_M = 2000.0     # bus must be seen this close to the schedule source
FB_END_APPROACH_MARGIN_M = 300.0  # must be this far outside the end zone first
FB_VERIFY_SECS = 600.0          # quiet watching period after a fallback completion
TRIP_END_NEAR_M = 3000.0        # GPS must get this close to the end stop for trip completion
_http_timeout = 10
LIST_VEHICLES_URL = "https://bmtcmobileapi.karnataka.gov.in/WebAPI/ListVehicles"
TRIP_DETAILS_URL = "https://bmtcmobileapi.karnataka.gov.in/WebAPI/VehicleTripDetails_v2"

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Referer": "https://nammabmtcapp.karnataka.gov.in/",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/150.0.0.0 Safari/537.36"
    ),
    "deviceType": "WEB",
    "lan": "en",
    "sec-ch-ua-platform": '"Linux"',
    "sec-ch-ua": (
        '"Not;A=Brand";v="8", '
        '"Chromium";v="150", '
        '"Google Chrome";v="150"'
    ),
    "sec-ch-ua-mobile": "?0",
}

DAY_NAMES = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASH_CMDS_DIR = "/home/snarangaprath/WORK/BASH_CMDS"
DEVELOPMENT_MODE = False


################################################################################
# Tracker State
################################################################################

TRACKER_RUNNING = "running"
TRACKER_IDLE = "idle"
TRACKER_OFFLINE = "offline"


################################################################################
# Logging Helpers
################################################################################

_verbose = False
_show_http_msgs = False


def _toggle_http_msgs(signum, frame):
    """Toggle HTTP message display on SIGUSR1."""
    global _show_http_msgs
    _show_http_msgs = not _show_http_msgs
    log(f"HTTP message display {'enabled' if _show_http_msgs else 'disabled'}")


signal.signal(signal.SIGUSR1, _toggle_http_msgs)


def log(message: str = "") -> None:
    """Print a message to stdout and write to the log file."""
    print(message)
    file_log(message)


def log_error(message: str) -> None:
    """Print an error message to stderr and write to the log file."""
    print(message, file=sys.stderr)
    file_log(message)


def log_separator() -> None:
    """Print a separator line."""
    log("=" * 56)


def print_header(title: str) -> None:
    """Print a section header with separator."""
    log_separator()
    log(title)
    log_separator()


def print_section(title: str) -> None:
    """Print a labelled section."""
    log(title)


def print_key_value(key: str, value: Any) -> None:
    """Print a labelled value pair."""
    log(f"{key:<18}: {value}")


def print_arrow() -> None:
    """Print a downward arrow."""
    log("  \u2193")


def print_blank() -> None:
    """Print a blank line."""
    log()


################################################################################
# File Logging
################################################################################


def _close_log() -> None:
    """Close the log file handle if open."""
    global _log_fp
    if _log_fp is not None:
        _log_fp.close()
        _log_fp = None


def _rotate_log() -> None:
    """Trim the log file to _log_trim_to_lines lines when it exceeds _log_max_lines."""
    global _log_fp, _log_line_count
    _close_log()
    try:
        with open(_log_file_path, "r") as f:
            lines = f.readlines()
        keep = lines[-_log_trim_to_lines:]
        with open(_log_file_path, "w") as f:
            f.writelines(keep)
    except (OSError, IOError):
        pass
    _log_fp = open(_log_file_path, "a")
    _log_line_count = _log_trim_to_lines


def file_log(message: str) -> None:
    """Write a timestamped line to the log file. Ignores empty messages."""
    global _log_fp, _log_line_count
    if _log_fp is None or message == "":
        return
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n"
    _log_fp.write(line)
    _log_fp.flush()
    _log_line_count += 1
    if _log_line_count > _log_max_lines:
        _rotate_log()


def init_logging(config: dict[str, Any]) -> None:
    """Initialize the log file from config: count existing lines and open for appending."""
    global _log_fp, _log_line_count, _log_file_path, _log_enabled, _log_max_lines, _log_trim_to_lines

    log_cfg = config.get("log", {})
    _log_enabled = log_cfg.get("enabled", True)
    _log_max_lines = log_cfg.get("max_lines", 2000)
    _log_trim_to_lines = log_cfg.get("trim_to_lines", 1000)

    if not _log_enabled:
        _log_fp = None
        return

    filename = log_cfg.get("file", "bmtc_tracker.log")
    _log_file_path = os.path.join(SCRIPT_DIR, filename)
    if os.path.isfile(_log_file_path):
        try:
            with open(_log_file_path, "r") as f:
                for _ in f:
                    _log_line_count += 1
        except (OSError, IOError):
            _log_line_count = 0
    _log_fp = open(_log_file_path, "a")
    atexit.register(_close_log)


################################################################################
# Configuration
################################################################################


def load_config(config_path: str) -> dict[str, Any]:
    """Load configuration from a JSON file."""
    with open(config_path, "r") as f:
        return json.load(f)


def find_config() -> str:
    """Locate config.json in the current directory or script directory."""
    candidates = [
        os.path.join(os.getcwd(), "config.json"),
        os.path.join(SCRIPT_DIR, "config.json"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    log_error("Error: config.json not found.")
    sys.exit(1)


def parse_cli_args() -> Any:
    """Parse command-line arguments."""
    parser = ArgumentParser(description="BMTC Bus Tracker")
    parser.add_argument(
        "--bus-num",
        dest="bus_num",
        default=None,
        help="Override bus number from config.json",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        dest="verbose",
        default=False,
        help="Enable verbose logging",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Show version and exit",
    )
    parser.add_argument(
        "--always-track",
        action="store_true",
        dest="always_track",
        default=False,
        help="Ignore schedule and track continuously",
    )
    parser.add_argument(
        "--show-http-msgs",
        action="store_true",
        dest="show_http_msgs",
        default=False,
        help="Print HTTP request and response messages",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="HTTP request timeout in seconds (overrides config.json)",
    )
    return parser.parse_args()


def validate_config(config: dict[str, Any]) -> None:
    """Validate required configuration fields, exiting on failure."""
    required = ["bus_number", "poll_interval_secs", "offline_after_mins", "schedule"]
    for key in required:
        if key not in config:
            log_error(f"Error: config.json missing required key '{key}'.")
            sys.exit(1)
    if not isinstance(config["schedule"], list) or len(config["schedule"]) == 0:
        log_error("Error: config.json 'schedule' must be a non-empty list.")
        sys.exit(1)
    for entry in config["schedule"]:
        for key in ("name", "enabled", "days", "start", "end",
                     "source", "destination", "alert"):
            if key not in entry:
                log_error(f"Error: schedule entry missing '{key}'.")
                sys.exit(1)
        for day in entry["days"]:
            if day not in DAY_NAMES:
                log_error(
                    f"Error: invalid day '{day}' in schedule entry "
                    f"'{entry['name']}'."
                )
                sys.exit(1)
        try:
            datetime.strptime(entry["start"], "%H:%M")
            datetime.strptime(entry["end"], "%H:%M")
        except ValueError:
            log_error(
                f"Error: invalid time format in schedule entry '{entry['name']}'."
            )
            sys.exit(1)
        alert = entry["alert"]
        if not isinstance(alert, dict):
            log_error(f"Error: 'alert' in schedule entry '{entry['name']}' must be an object.")
            sys.exit(1)
        for key in ("alert_start_location", "alert_end_location", "notification"):
            if key not in alert:
                log_error(
                    f"Error: schedule entry '{entry['name']}' alert missing '{key}'."
                )
                sys.exit(1)
        if entry.get("alert_on_trip_start", False):
            if not isinstance(entry.get("alert_on_trip_start"), bool):
                log_error(
                    f"Error: 'alert_on_trip_start' in schedule entry '{entry['name']}' "
                    "must be a boolean."
                )
                sys.exit(1)
            dist = entry.get("trip_start_distance_m", 100)
            if not isinstance(dist, (int, float)) or dist <= 0:
                log_error(
                    f"Error: 'trip_start_distance_m' in schedule entry '{entry['name']}' "
                    "must be a positive number."
                )
                sys.exit(1)

    log_cfg = config.get("log", {})
    l_max = log_cfg.get("max_lines", 2000)
    l_trim = log_cfg.get("trim_to_lines", 1000)
    if l_trim >= l_max:
        log_error(
            "Error: 'log.trim_to_lines' must be less than 'log.max_lines' "
            f"({l_trim} >= {l_max})."
        )
        sys.exit(1)


################################################################################
# BMTC API Helpers
################################################################################


def _api_post(
    session: requests.Session,
    url: str,
    payload: dict[str, Any],
) -> Any:
    """Make an API POST request with standard headers and timeout."""
    if _show_http_msgs:
        print_blank()
        log("--- HTTP REQUEST ---")
        log(f"POST {url}")
        log("Headers:")
        for k, v in HEADERS.items():
            log(f"  {k}: {v}")
        log("Body:")
        for line in json.dumps(payload, indent=2).splitlines():
            log(f"  {line}")

    _t0 = time.monotonic()
    resp = session.post(url, headers=HEADERS, json=payload, timeout=_http_timeout)
    _elapsed = time.monotonic() - _t0
    log(f"HTTP {resp.status_code} (response took {_elapsed:.2f}s)")

    try:
        resp.raise_for_status()
    except requests.HTTPError:
        log(f"Response body: {resp.text}")
        raise

    data = resp.json()

    if url == TRIP_DETAILS_URL:
        ll = data.get("LiveLocation")
        if isinstance(ll, list) and len(ll) > 0:
            rc = ll[0].get("responsecode")
        else:
            rc = data.get("responsecode")
        if rc is not None:
            log(f"RespCode {rc}")

    if _show_http_msgs:
        print_blank()
        log("--- HTTP RESPONSE ---")
        log(f"Status: {resp.status_code}")
        log("Headers:")
        for k, v in resp.headers.items():
            log(f"  {k}: {v}")
        log("Body:")
        try:
            pretty = json.dumps(data, indent=2)
            for line in pretty.splitlines():
                log(f"  {line}")
        except Exception:
            for line in resp.text.splitlines():
                log(f"  {line}")

    return data


def fetch_trip_details(
    session: requests.Session, vehicle_id: int
) -> Optional[dict[str, Any]]:
    """
    Fetch live trip details for a given vehicle ID.

    Returns the parsed JSON dict, or None on failure.
    """
    payload: dict[str, Any] = {"vehicleId": vehicle_id}
    try:
        return _api_post(session, TRIP_DETAILS_URL, payload)
    except (requests.RequestException, json.JSONDecodeError) as e:
        if _verbose:
            log_error(f"Error: trip details fetch failed: {e}")
        return None


def resolve_vehicle_id(session: requests.Session, bus_num: str) -> int:
    """
    Resolve a vehicle ID from a bus registration number.

    Calls the ListVehicles API and finds the matching vehicle.
    Retries indefinitely on transient failures, sending a one-time
    phone notification on the 10th failure.
    Exits on logical failures.
    """
    payload: dict[str, Any] = {"vehicleRegNo": bus_num.strip().lower()}
    attempts = 0
    while True:
        try:
            body = _api_post(session, LIST_VEHICLES_URL, payload)
            break
        except (requests.RequestException, json.JSONDecodeError) as e:
            attempts += 1
            if attempts == 10:
                notify_alert_message(
                    f"Bus {bus_num} startup failed: vehicle lookup. "
                    f"Error: {e}. Will keep retrying every 10s."
                )
            log_error(f"Error: vehicle lookup failed: {e}. Retrying in 10 seconds...")
            time.sleep(10)

    if not isinstance(body, dict):
        log_error("Error: unexpected response format from ListVehicles.")
        sys.exit(1)

    vehicles = body.get("data", [])
    if not isinstance(vehicles, list):
        log_error("Error: 'data' field is not a list.")
        sys.exit(1)

    for vehicle in vehicles:
        if not isinstance(vehicle, dict):
            continue
        reg_no = vehicle.get("vehicleregno", "").strip().upper()
        if reg_no == bus_num.strip().upper():
            vid = vehicle.get("vehicleid")
            if vid is None:
                log_error("Error: vehicle found but 'vehicleid' missing.")
                sys.exit(1)
            return int(vid)

    log_error(f"Error: vehicle '{bus_num}' not found in API response.")
    sys.exit(1)


################################################################################
# BMTC Response Accessors
################################################################################


def get_route_details(trip_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract RouteDetails list from a trip data response."""
    raw = trip_data.get("RouteDetails")
    if isinstance(raw, list):
        return raw
    return []


def get_live_location(trip_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract LiveLocation list from a trip data response."""
    raw = trip_data.get("LiveLocation")
    if isinstance(raw, list):
        return raw
    return []


def get_first_route(trip_data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Return the first RouteDetails entry, or None."""
    routes = get_route_details(trip_data)
    if routes:
        return routes[0]
    return None


def get_first_location(trip_data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Return the first LiveLocation entry, or None."""
    locations = get_live_location(trip_data)
    if locations:
        return locations[0]
    return None


def get_source_station(trip_data: dict[str, Any]) -> Optional[str]:
    """Return the source station from RouteDetails, or None."""
    route = get_first_route(trip_data)
    if route:
        return route.get("sourcestation")
    return None


def get_destination_station(trip_data: dict[str, Any]) -> Optional[str]:
    """Return the destination station from RouteDetails, or None."""
    route = get_first_route(trip_data)
    if route:
        return route.get("destinationstation")
    return None


def get_previous_stop(trip_data: dict[str, Any]) -> Optional[str]:
    """Return the previous stop from LiveLocation, or None."""
    loc = get_first_location(trip_data)
    if loc:
        return loc.get("previousstop")
    return None


def get_next_stop(trip_data: dict[str, Any]) -> Optional[str]:
    """Return the next stop from LiveLocation, or None."""
    loc = get_first_location(trip_data)
    if loc:
        return loc.get("nextstop")
    return None


################################################################################
# TripInfo
################################################################################


def extract_trip_info(trip_data: dict[str, Any]) -> dict[str, Any]:
    """
    Extract all relevant fields from a raw BMTC API response into a flat dict.

    This isolates the rest of the code from the BMTC JSON structure.
    """
    loc = get_first_location(trip_data)
    route = get_first_route(trip_data)

    last_refresh_str = (loc.get("lastrefreshon") if loc else None) or ""
    last_refresh = parse_timestamp(last_refresh_str) if last_refresh_str else None

    info: dict[str, Any] = {
        "source": route.get("sourcestation") if route else None,
        "destination": route.get("destinationstation") if route else None,
        "bm_previous_stop": loc.get("previousstop") if loc else None,
        "bm_next_stop": loc.get("nextstop") if loc else None,
        "previous_stop": loc.get("previousstop") if loc else None,
        "next_stop": loc.get("nextstop") if loc else None,
        "location": loc.get("location") if loc else None,
        "latitude": loc.get("latitude") if loc else None,
        "longitude": loc.get("longitude") if loc else None,
        "curr_latitude": loc.get("latitude") if loc else None,
        "curr_longitude": loc.get("longitude") if loc else None,
        "heading": loc.get("heading") if loc else None,
        "trip_status": loc.get("trip_status") if loc else None,
        "last_refresh_str": last_refresh_str,
        "last_refresh": last_refresh,
        "is_idle": len(get_route_details(trip_data)) == 0,
        "_raw_location_valid": loc is not None,
        "_segment_source": None,
    }
    return info


def determine_tracker_state(
    trip_info: dict[str, Any],
    offline_after: timedelta,
) -> str:
    """
    Return TRACKER_RUNNING, TRACKER_IDLE, or TRACKER_OFFLINE.

    Offline takes precedence: if last_refresh is stale, the tracker is offline
    regardless of RouteDetails.
    """
    if trip_info["last_refresh"] is not None:
        diff = datetime.now() - trip_info["last_refresh"]
        if diff > offline_after:
            return TRACKER_OFFLINE

    if trip_info["is_idle"]:
        return TRACKER_IDLE

    return TRACKER_RUNNING


################################################################################
# Time Helpers
################################################################################


def parse_timestamp(ts_str: str) -> Optional[datetime]:
    """Parse a timestamp string into a datetime object, trying multiple formats."""
    cleaned = ts_str.strip()
    for fmt in (
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
    ):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        return None


def time_str_to_time(t_str: str):
    """Convert 'HH:MM' string to a time object."""
    return datetime.strptime(t_str, "%H:%M").time()


def is_in_window(now: datetime, entry: dict[str, Any]) -> bool:
    """
    Check whether *now* falls inside a single schedule entry.

    Returns True if the entry is enabled, today's day name matches,
    and the current time is between start and end (inclusive).
    """
    if not entry.get("enabled", False):
        return False
    if now.strftime("%a") not in entry["days"]:
        return False
    start = time_str_to_time(entry["start"])
    end = time_str_to_time(entry["end"])
    current = now.time()
    return start <= current <= end


def find_next_window(
    now: datetime, schedule: list[dict[str, Any]]
) -> Optional[datetime]:
    """
    Find the earliest datetime after *now* when any enabled window starts.

    Searches up to 14 days ahead.  Returns None if no window exists.
    """
    best: Optional[datetime] = None
    for entry in schedule:
        if not entry.get("enabled", False):
            continue
        start_time = time_str_to_time(entry["start"])
        for day_offset in range(14):
            candidate_date = now + timedelta(days=day_offset)
            if candidate_date.strftime("%a") not in entry["days"]:
                continue
            candidate_dt = datetime.combine(candidate_date.date(), start_time)
            if candidate_dt <= now:
                continue
            if best is None or candidate_dt < best:
                best = candidate_dt
    return best


def get_active_window_name(now: datetime, schedule: list[dict[str, Any]]) -> Optional[str]:
    """Return the name of the first enabled schedule window covering *now*, or None."""
    for entry in schedule:
        if is_in_window(now, entry):
            return entry["name"]
    return None


def format_timedelta(delta: timedelta) -> str:
    """Format a timedelta as a human-readable string (e.g. '3 min 20 sec')."""
    total = int(delta.total_seconds())
    minutes = total // 60
    seconds = total % 60
    if minutes >= 60:
        hours = minutes // 60
        minutes = minutes % 60
        parts = []
        if hours:
            parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        if seconds:
            parts.append(f"{seconds}s")
        return " ".join(parts) if parts else "0s"
    if minutes > 0:
        return f"{minutes} min {seconds} sec"
    return f"{seconds} sec"


def format_schedule_days(days: list[str]) -> str:
    """Condense a list of day abbreviations into a readable range."""
    sorted_days = sorted(days, key=lambda d: DAY_NAMES[d])
    if len(sorted_days) < 2:
        return "-".join(sorted_days)
    indices = [DAY_NAMES[d] for d in sorted_days]
    if indices == list(range(indices[0], indices[-1] + 1)):
        return f"{sorted_days[0]}-{sorted_days[-1]}"
    return "-".join(sorted_days)


def format_wait_duration(seconds: float) -> str:
    """Format a duration in seconds to a human-readable string."""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    parts = []
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if secs > 0 or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


################################################################################
# Notification State
################################################################################

_stale_notified = False
_stale_since: Optional[datetime] = None
notify_on_tracking_resume = True
_notify_queue: list[tuple[float, str]] = []
_notify_next_ready: float = 0.0
_travel_alert_fired: dict[str, bool] = {}
_last_call_fired: dict[str, bool] = {}
_boarding_notified: dict[str, bool] = {}
_trip_start_anchor: dict[str, tuple[float, float]] = {}
_trip_start_fired: dict[str, bool] = {}
_fb_anchor: Optional[tuple[float, float]] = None
_fb_move_notified = False
_fb_trigger_point: Optional[tuple[float, float]] = None
_fb_zone_warned: set[str] = set()
_fb_history: dict[str, list[tuple[float, float, float]]] = {}
_fb_toward_streak: dict[str, int] = {}
_fb_source_seen: dict[str, bool] = {}
_fb_outside_end: dict[str, bool] = {}
_fb_wrong_way: dict[str, bool] = {}
_fb_verify_until: dict[str, float] = {}
_trip_end_near: dict[str, bool] = {}
_trip_end_hold_logged: set[str] = set()
_completed_notified: set[str] = set()
_fb_suppress_logged: set[str] = set()
_was_idle = False
_last_good_refresh: Optional[datetime] = None
_last_good_location: Optional[str] = None
_last_good_route: Optional[str] = None

_log_fp: Optional[io.TextIOWrapper] = None
_log_line_count: int = 0
_log_file_path: str = ""
_log_enabled: bool = True
_log_max_lines: int = 2000
_log_trim_to_lines: int = 1000


################################################################################
# Notifications
################################################################################


def _find_script(name: str) -> Optional[str]:
    """Locate a shell script in PATH or the known BASH_CMDS_DIR."""
    for dir_path in os.environ.get("PATH", "").split(":"):
        full = os.path.join(dir_path, name)
        if os.path.isfile(full):
            return full
    full = os.path.join(BASH_CMDS_DIR, name)
    if os.path.isfile(full):
        return full
    return None


def _last_update_tail(trip_info: dict[str, Any]) -> str:
    """Comma-joined last update time and location for alert messages."""
    t = trip_info.get("last_refresh_str") or "unknown"
    loc = trip_info.get("location") or "Unknown"
    return f", Last update: {t}, Location: {loc}"


def trip_status_tail(trip_info: dict[str, Any]) -> str:
    """Suffix stating whether a trip is assigned to the vehicle."""
    src = trip_info.get("source")
    dst = trip_info.get("destination")
    if trip_info.get("is_idle") or not src or not dst:
        return " — No trip assigned"
    return f" — Trip: {src} → {dst}"


def notify_alert_message(message: str) -> None:
    """Send stale notification via pushover and show it on screen."""
    build_script = _find_script("buildresultshow.sh")
    if build_script:
        try:
            subprocess.run(
                [build_script, "3", message],
                timeout=10,
                capture_output=True,
            )
            log(f"buildresultshow.sh: {message}")
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            log_error(f"Warning: buildresultshow.sh failed: {e}")
    else:
        log_error("Warning: buildresultshow.sh not found; skipping display notification.")

    push_script = _find_script("pushover_msg_send.sh")
    if push_script:
        try:
            subprocess.run(
                [push_script, message],
                timeout=10,
                capture_output=True,
            )
            log(f"pushover_msg_send.sh: {message}")
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            log_error(f"Warning: pushover_msg_send.sh failed: {e}")
    else:
        log_error("Warning: pushover_msg_send.sh not found; skipping push notification.")

    ntfy_script = _find_script("ntfy_send.sh")
    if ntfy_script:
        try:
            subprocess.run(
                [ntfy_script, message],
                timeout=10,
                capture_output=True,
            )
            log(f"ntfy_send.sh: {message}")
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            log_error(f"Warning: ntfy_send.sh failed: {e}")
    else:
        log_error("Warning: ntfy_send.sh not found; skipping ntfy notification.")

def notify_resumed() -> None:
    """Clear the stale notification display."""
    kill_script = _find_script("kill_buildresultshow.sh")
    if kill_script:
        try:
            subprocess.run([kill_script], timeout=10, capture_output=True)
            return
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            log_error(f"Warning: kill_buildresultshow.sh failed: {e}")

    try:
        subprocess.run(
            ["pkill", "-f", "result_show.py"],
            timeout=5,
            capture_output=True,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        log_error(f"Warning: pkill fallback failed: {e}")


def notify_tracking_started(
    schedule_name: str,
    bus_num: str,
    entry: dict[str, Any],
) -> None:
    """Notify that a schedule window opened while the tool was already running."""
    msg = (
        f"Tracking started — {schedule_name} "
        f"({entry['start']}-{entry['end']}) — Bus {bus_num} "
        f"— {datetime.now():%a %d %b %H:%M:%S}"
    )
    notify_alert_message(msg)


def queue_notify(message: str) -> None:
    """Queue a notification to be sent after a gap from the previous one.

    The first queued message fires immediately; subsequent ones are delayed
    by NOTIFY_GAP_SECS so mobile notifications arrive one-by-one.
    """
    global _notify_next_ready
    now_mono = time.monotonic()
    ready_at = max(now_mono, _notify_next_ready) + NOTIFY_GAP_SECS
    if not _notify_queue:
        ready_at = now_mono
    _notify_queue.append((ready_at, message))
    _notify_next_ready = ready_at
    if _verbose:
        log(
            f"[notify-queue] queued (ready in "
            f"{ready_at - now_mono:.1f}s, queue depth {len(_notify_queue)}): "
            f"{message[:80]}"
        )


def flush_notify_queue() -> None:
    """Send any queued notifications whose time has arrived."""
    global _notify_queue
    now_mono = time.monotonic()
    ready = [item for item in _notify_queue if item[0] <= now_mono]
    if ready:
        _notify_queue = [item for item in _notify_queue if item[0] > now_mono]
        for _, msg in ready:
            if _verbose:
                log(f"[notify-queue] flushing: {msg[:80]}")
            notify_alert_message(msg)


def sleep_until(target: datetime) -> None:
    """Sleep until *target* wall-clock time.

    Sleeps in short chunks and re-checks the wall clock each time, so a
    system suspend (which pauses the monotonic clock) cannot push the
    wake-up past *target*.  The notification queue is flushed while
    waiting, and the sleep shortens for any due item.  During long
    sleeps a progress line prints every SLEEP_HEARTBEAT_SECS, and a note
    prints on resume if the machine was suspended/not running for more
    than SLEEP_GAP_SECS during a nap.
    """
    last_beat = datetime.now()
    prev_wall = last_beat
    prev_mono = time.monotonic()
    while True:
        flush_notify_queue()
        now = datetime.now()
        gap = (now - prev_wall).total_seconds() - (time.monotonic() - prev_mono)
        if gap > SLEEP_GAP_SECS:
            log(
                f"Note: system suspended/not running for {format_wait_duration(gap)} "
                "during this sleep."
            )
        remaining = (target - now).total_seconds()
        if remaining <= 0:
            break
        if (now - last_beat).total_seconds() >= SLEEP_HEARTBEAT_SECS:
            log(
                f"[{now:%Y-%m-%d %H:%M:%S}] "
                f"Sleeping: {format_wait_duration(remaining)} remaining "
                f"till {target:%a %b %d %H:%M:%S}"
            )
            last_beat = now
        wait = min(remaining, 30.0)
        if _notify_queue:
            wait = min(wait, max(0.5, _notify_queue[0][0] - time.monotonic()))
        prev_wall = datetime.now()
        prev_mono = time.monotonic()
        time.sleep(wait)


################################################################################
# Tracking
################################################################################


def check_tracking(
    trip_info: dict[str, Any],
    bus_num: str,
    offline_after: timedelta,
) -> bool:
    """
    Evaluate the freshness of tracking data.

    Compares *last_refresh* against the current time.  If the difference
    exceeds *offline_after*, tracking is considered stale.

    Generates exactly ONE notification when tracking goes stale, and
    clears it when tracking resumes.

    Returns True if tracking is OK, False if stale.
    """
    global _stale_notified, _stale_since

    if not trip_info["_raw_location_valid"]:
        log("No LiveLocation data available.")
        print_blank()
        return True

    if not trip_info["last_refresh_str"]:
        log("No 'lastrefreshon' field in response.")
        print_blank()
        return True

    if trip_info["last_refresh"] is None:
        log(f"Could not parse lastrefreshon: {trip_info['last_refresh_str']}")
        print_blank()
        return True

    now = datetime.now()
    diff = now - trip_info["last_refresh"]

    print_key_value("Last Refresh", trip_info["last_refresh"])
    print_key_value("Current Time", now)
    print_key_value("Difference", format_timedelta(diff))
    print_blank()

    if not trip_info["is_idle"]:
        prev_stop = trip_info["previous_stop"] or "N/A"
        next_stop = trip_info["next_stop"] or "N/A"
        log("Bus is between:")
        log(f"  {prev_stop}")
        print_arrow()
        log(f"  {next_stop}")
        if trip_info["heading"]:
            print_key_value("Heading", trip_info["heading"])
        if trip_info["location"]:
            print_key_value("Location", trip_info["location"])
        if trip_info["trip_status"]:
            print_key_value("Trip Status", trip_info["trip_status"])
        lat = trip_info["latitude"] or "N/A"
        lon = trip_info["longitude"] or "N/A"
        print_key_value("Coordinates", f"{lat}, {lon}")
        seg_src = trip_info.get("_segment_source")
        if seg_src == "BMTC_VERIFIED":
            print_key_value("Source", "BMTC (Verified)")
        elif seg_src == "SHAPELY_CORRECTED":
            print_key_value("Source", "Shapely (Corrected)")
            bm_prev = trip_info.get("bm_previous_stop") or "N/A"
            bm_next = trip_info.get("bm_next_stop") or "N/A"
            print_key_value("BMTC reported", f"{bm_prev} \u2192 {bm_next}")
        elif seg_src == "SHAPELY_FALLBACK":
            print_key_value("Source", "Shapely (Fallback)")
            print_key_value("BMTC reported", "Unavailable")
        print_blank()

    is_stale = diff > offline_after

    if is_stale:
        log("Tracking appears stale")
        if trip_info["is_idle"]:
            loc_name = trip_info["location"] or "Unknown"
            lat = trip_info["latitude"] or "?"
            lon = trip_info["longitude"] or "?"
            log(
                f"Location: {loc_name} ({lat}, {lon}) "
                f"(fix {format_timedelta(diff)} old)"
            )
        if not _stale_notified:
            _stale_since = trip_info["last_refresh"]
            loc_name = trip_info["location"] or "Unknown"
            route_src = trip_info["source"] or "N/A"
            route_dst = trip_info["destination"] or "N/A"
            msg = (
                f"Bus {bus_num} tracking is stale. "
                f"Last refresh: {trip_info['last_refresh_str']}. "
                f"Location: {loc_name}. "
                f"Route: {route_src} \u2192 {route_dst}."
                + trip_status_tail(trip_info)
            )
            notify_alert_message(msg)
            _stale_notified = True
    else:
        log("Tracking OK")
        if _stale_notified:
            notify_resumed()
            if notify_on_tracking_resume and _stale_since is not None:
                offline_dur = now - _stale_since
                loc_name = trip_info["location"] or "Unknown"
                route_src = trip_info["source"] or "N/A"
                route_dst = trip_info["destination"] or "N/A"
                msg = (
                    f"Bus {bus_num} tracking resumed after being stale for "
                    f"{format_timedelta(offline_dur)}. "
                    f"Location: {loc_name}. "
                    f"Route: {route_src} \u2192 {route_dst}."
                    + trip_status_tail(trip_info)
                )
                queue_notify(msg)
            _stale_since = None
            _stale_notified = False

    print_blank()
    return not is_stale


################################################################################
# Geocache (learned station coordinates)
################################################################################

GEOCACHE_PATH = os.path.join(SCRIPT_DIR, "geocache.json")
_geocache: dict[str, dict[str, float]] = {}
_geocache_loaded = False


def _load_geocache() -> None:
    """Load geocache.json once into memory (missing file -> empty cache)."""
    global _geocache, _geocache_loaded
    if _geocache_loaded:
        return
    _geocache_loaded = True
    if not os.path.isfile(GEOCACHE_PATH):
        return
    try:
        with open(GEOCACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _geocache = data
    except (OSError, json.JSONDecodeError) as e:
        log_error(f"Warning: could not load geocache: {e}")


def _save_geocache() -> None:
    """Persist geocache to disk (best effort)."""
    try:
        with open(GEOCACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(_geocache, f, indent=2, sort_keys=True)
    except OSError as e:
        log_error(f"Warning: could not save geocache: {e}")


def learn_geocache(trip_data: dict[str, Any]) -> None:
    """Learn station coordinates from RouteDetails; save only when changed."""
    _load_geocache()
    changed = False
    for r in get_route_details(trip_data):
        name = r.get("stationname")
        if not name:
            continue
        try:
            lat = float(r.get("latitude"))
            lon = float(r.get("longitude"))
        except (TypeError, ValueError):
            continue
        if lat == 0 and lon == 0:
            continue
        key = _normalize(name)
        if not key:
            continue
        cached = _geocache.get(key)
        if cached is None or cached.get("lat") != lat or cached.get("lon") != lon:
            _geocache[key] = {"lat": lat, "lon": lon, "name": name}
            changed = True
    if changed:
        _save_geocache()


def _resolve_zone(zone_cfg: Any) -> Optional[tuple[float, float, float]]:
    """Resolve a zone config to (lat, lon, radius_m), or None if unresolvable.

    Accepts {"lat":…, "lon":…, "radius_m":…} or {"stop":"Name","radius_m":…}
    where "stop" is looked up (normalized) in the geocache.
    """
    if not isinstance(zone_cfg, dict):
        return None
    try:
        radius = float(zone_cfg.get("radius_m", 500))
    except (TypeError, ValueError):
        return None
    if "lat" in zone_cfg and "lon" in zone_cfg:
        try:
            return float(zone_cfg["lat"]), float(zone_cfg["lon"]), radius
        except (TypeError, ValueError):
            return None
    stop = zone_cfg.get("stop")
    if stop:
        _load_geocache()
        entry = _geocache.get(_normalize(stop))
        if entry:
            try:
                return float(entry["lat"]), float(entry["lon"]), radius
            except (TypeError, ValueError):
                return None
    return None


def _station_coords(station: Optional[str]) -> Optional[tuple[float, float]]:
    """Look up a station's (lat, lon) in the geocache, or None."""
    if not station:
        return None
    _load_geocache()
    entry = _geocache.get(_normalize(station))
    if not isinstance(entry, dict):
        return None
    try:
        return float(entry["lat"]), float(entry["lon"])
    except (KeyError, TypeError, ValueError):
        return None


def _geo_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Approximate distance in metres using an equirectangular projection."""
    mid_lat = math.radians((lat1 + lat2) / 2.0)
    dx = (lon2 - lon1) * math.cos(mid_lat)
    dy = lat2 - lat1
    return math.hypot(dx, dy) * 111320.0


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing in degrees (0 = north, clockwise) from point 1 to point 2."""
    mid_lat = math.radians((lat1 + lat2) / 2.0)
    dx = (lon2 - lon1) * math.cos(mid_lat)
    dy = lat2 - lat1
    return math.degrees(math.atan2(dx, dy))


def _angle_diff_deg(a: float, b: float) -> float:
    """Smallest absolute difference between two bearings, in [0, 180]."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _distance_to_station_m(
    trip_info: dict[str, Any], station: Optional[str]
) -> Optional[float]:
    """Distance in metres from the bus to a geocached station, or None."""
    coords = _station_coords(station)
    lat = trip_info.get("latitude")
    lon = trip_info.get("longitude")
    if coords is None or lat is None or lon is None:
        return None
    try:
        return _geo_distance_m(float(lat), float(lon), coords[0], coords[1])
    except (TypeError, ValueError):
        return None


def _record_fb_sample(
    name: str, lat: float, lon: float, now_ts: Optional[float] = None
) -> list[tuple[float, float, float]]:
    """Append a position sample to the rolling fallback history."""
    if now_ts is None:
        now_ts = time.time()
    hist = _fb_history.setdefault(name, [])
    hist.append((now_ts, lat, lon))
    cutoff = now_ts - FB_DIR_WINDOW_SECS
    while len(hist) > 1 and hist[0][0] < cutoff:
        hist.pop(0)
    if len(hist) > 60:
        del hist[:-60]
    return hist


def _fb_movement(name: str) -> Optional[tuple[float, float]]:
    """Return (metres_moved, bearing) over the history window, or None if too small."""
    hist = _fb_history.get(name)
    if not hist:
        return None
    _, ref_lat, ref_lon = hist[0]
    _, lat, lon = hist[-1]
    moved = _geo_distance_m(ref_lat, ref_lon, lat, lon)
    if moved < FB_DIR_MIN_MOVE_M:
        return None
    return moved, _bearing_deg(ref_lat, ref_lon, lat, lon)


def _update_fb_direction(
    entry: dict[str, Any], lat: float, lon: float, now_ts: float
) -> Optional[bool]:
    """Judge whether the bus is moving toward the schedule destination.

    Returns True (toward), False (away), or None (not enough movement to tell).
    Updates the per-entry consecutive-toward streak.
    """
    name = entry["name"]
    _record_fb_sample(name, lat, lon, now_ts)
    movement = _fb_movement(name)
    if movement is None:
        if _fb_toward_streak.get(name, 0) > 0:
            log(
                f"[fallback] {name}: direction unknown "
                f"(movement < {FB_DIR_MIN_MOVE_M:.0f}m); streak reset"
            )
        _fb_toward_streak[name] = 0
        return None

    moved, move_bearing = movement
    dest = _station_coords(entry.get("destination"))
    if dest is None:
        _fb_toward_streak[name] = 0
        return None

    dest_bearing = _bearing_deg(lat, lon, dest[0], dest[1])
    diff = _angle_diff_deg(move_bearing, dest_bearing)
    toward = diff <= FB_DIR_MAX_ANGLE
    streak = _fb_toward_streak.get(name, 0) + 1 if toward else 0
    _fb_toward_streak[name] = streak
    log(
        f"[fallback] {name}: moved {moved:.0f}m, bearing {move_bearing:.0f}\u00b0, "
        f"destination {dest_bearing:.0f}\u00b0 ({diff:.0f}\u00b0 off) -> "
        f"{'toward' if toward else 'away'} destination (streak {streak})"
    )
    return toward


################################################################################
# Travel Alerts
################################################################################


def _normalize(name: Optional[str]) -> str:
    """Normalize a station name for tolerant comparison."""
    if not name:
        return ""
    import re as _re
    name = _re.sub(r"\s+", " ", name.strip().lower())
    name = _re.sub(r"\s*\(.*?\)\s*", " ", name).strip()
    return _re.sub(r"\s+", " ", name)


def matches_route(trip_info: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Check if the current trip route matches the entry source/destination."""
    return (
        _normalize(trip_info["source"]) == _normalize(entry["source"])
        and _normalize(trip_info["destination"]) == _normalize(entry["destination"])
    )


def matches_day(trip_info: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Check if today's weekday is in the entry's configured days."""
    return datetime.now().strftime("%a") in entry["days"]


def _build_stop_list(trip_data: dict[str, Any]) -> list[str]:
    """Extract ordered stop names from RouteDetails in route order."""
    routes = get_route_details(trip_data)
    stops = []
    for r in routes:
        name = r.get("stationname")
        if name:
            stops.append(name)
    return stops


def _build_route_segments(
    trip_data: dict[str, Any],
) -> list[tuple[int, int, Any]]:
    """Build LineString segments from consecutive RouteDetails stops with valid coords.

    Returns list of (from_idx, to_idx, LineString) tuples.
    """
    routes = get_route_details(trip_data)
    segments = []
    prev_idx = None
    prev_lat = None
    prev_lon = None
    for i, r in enumerate(routes):
        try:
            lat = float(r.get("latitude", 0))
            lon = float(r.get("longitude", 0))
        except (TypeError, ValueError):
            lat = lon = None
        if lat is not None and lon is not None and lat != 0 and lon != 0:
            if prev_idx is not None and prev_lat is not None and prev_lon is not None:
                seg = LineString([(prev_lon, prev_lat), (lon, lat)])
                segments.append((prev_idx, i, seg))
            prev_idx = i
            prev_lat = lat
            prev_lon = lon
    return segments


def _find_nearest_segment(
    lat: float, lon: float, segments: list[tuple[int, int, Any]]
) -> tuple[Optional[int], Optional[int], float]:
    """Find the route segment closest to the given GPS coordinate.

    Returns (from_idx, to_idx, distance_m) of the nearest segment.
    Returns (None, None, inf) if no segments.
    """
    if not segments:
        return None, None, float("inf")
    pt = Point(lon, lat)
    best = None
    best_dist = float("inf")
    for from_idx, to_idx, seg in segments:
        d = seg.distance(pt)
        if d < best_dist:
            best_dist = d
            best = (from_idx, to_idx)
    if best is None:
        return None, None, float("inf")
    # Convert degrees to approximate metres
    dist_m = best_dist * 111320
    return best[0], best[1], dist_m


def resolve_segment(trip_info: dict[str, Any], trip_data: dict[str, Any]) -> None:
    """Verify BMTC segment data against GPS position using Shapely.

    Sets trip_info["_segment_source"] to one of:
      "BMTC_VERIFIED"     — BMTC provided values, Shapely matched
      "SHAPELY_CORRECTED"  — BMTC provided values, Shapely disagreed
      "SHAPELY_FALLBACK"   — BMTC did not provide values, Shapely filled in
      None                — Shapely could not resolve

    The resolved segment overwrites previous_stop / next_stop unless
    BMTC_VERIFIED (in which case BMTC values are kept as-is).
    """
    lat = trip_info.get("latitude")
    lon = trip_info.get("longitude")
    if lat is None or lon is None:
        return

    segments = _build_route_segments(trip_data)
    if not segments:
        return

    routes = get_route_details(trip_data)
    from_idx, to_idx, dist_m = _find_nearest_segment(lat, lon, segments)
    if from_idx is None or to_idx is None:
        return

    shapely_prev = routes[from_idx].get("stationname", "")
    shapely_next = routes[to_idx].get("stationname", "")

    bmtc_prev = trip_info.get("bm_previous_stop")
    bmtc_next = trip_info.get("bm_next_stop")

    bmtc_available = bool(bmtc_prev and bmtc_next)

    if bmtc_available:
        prev_match = _normalize(bmtc_prev) == _normalize(shapely_prev)
        next_match = _normalize(bmtc_next) == _normalize(shapely_next)
    else:
        prev_match = next_match = False

    if prev_match and next_match:
        trip_info["_segment_source"] = "BMTC_VERIFIED"
    elif bmtc_available:
        trip_info["previous_stop"] = shapely_prev
        trip_info["next_stop"] = shapely_next
        trip_info["_segment_source"] = "SHAPELY_CORRECTED"
    else:
        trip_info["previous_stop"] = shapely_prev
        trip_info["next_stop"] = shapely_next
        trip_info["_segment_source"] = "SHAPELY_FALLBACK"

    # Find BMTC segment indices in the route list
        bmtc_from_idx = bmtc_to_idx = None
        if bmtc_available:
            norm_routes = [_normalize(r.get("stationname", "")) for r in routes]
            n_bmtc_prev = _normalize(bmtc_prev)
            n_bmtc_next = _normalize(bmtc_next)
            try:
                bmtc_from_idx = norm_routes.index(n_bmtc_prev)
                bmtc_to_idx = norm_routes.index(n_bmtc_next)
            except ValueError:
                pass

        log_separator()
        log("Segment Verification")
        log_separator()
        if bmtc_available and bmtc_from_idx is not None:
            log(f"BMTC Segment     : [{bmtc_from_idx} \u2192 {bmtc_to_idx}] {bmtc_prev} \u2192 {bmtc_next}")
        else:
            log("BMTC Segment     : Unavailable")
        log(f"Shapely Segment  : [{from_idx} \u2192 {to_idx}] {shapely_prev} \u2192 {shapely_next}")
        log()
        if bmtc_available:
            if prev_match and next_match:
                log("Result           : MATCH")
            else:
                log("Result           : MISMATCH")
        else:
            log("Result           : BMTC did not provide previous/next.")
        src = trip_info["_segment_source"]
        if src == "BMTC_VERIFIED":
            log("Using            : BMTC (Verified)")
        elif src == "SHAPELY_CORRECTED":
            log("Using            : Shapely (Corrected)")
        elif src == "SHAPELY_FALLBACK":
            log("Using            : Shapely (Fallback)")
        log_separator()


def _check_alert_positional(
    trip_info: dict[str, Any],
    trip_data: dict[str, Any],
    entry: dict[str, Any],
) -> None:
    """
    Evaluate a travel alert using the verified segment.

    Builds an ordered stop list from RouteDetails, locates the bus
    within it using the verified previous_stop / next_stop (which may
    have been resolved by Shapely), and compares against
    alert_start_location / alert_end_location indices to fire/dismiss
    notifications and mark completion.
    """
    global _travel_alert_fired, _last_call_fired, _boarding_notified

    stops = _build_stop_list(trip_data)
    if not stops:
        return

    if _verbose:
        log("Route stop list:")
        for i, s in enumerate(stops):
            log(f"  {i}: {s}")

    norm_stops = [_normalize(s) for s in stops]
    alert = entry["alert"]
    norm_start = _normalize(alert["alert_start_location"])
    norm_end = _normalize(alert["alert_end_location"])

    try:
        start_idx = norm_stops.index(norm_start)
    except ValueError:
        return
    try:
        end_idx = norm_stops.index(norm_end)
    except ValueError:
        return

    # Determine where the bus currently is along the stop list
    current_idx = None
    next_stop = trip_info.get("next_stop")
    prev_stop = trip_info.get("previous_stop")
    location = trip_info.get("location")

    if next_stop:
        norm_next = _normalize(next_stop)
        try:
            next_idx = norm_stops.index(norm_next)
            current_idx = next_idx - 1
            if current_idx < 0:
                current_idx = 0
        except ValueError:
            pass

    if current_idx is None and prev_stop:
        norm_prev = _normalize(prev_stop)
        try:
            current_idx = norm_stops.index(norm_prev)
        except ValueError:
            pass

    if current_idx is None and location:
        norm_loc = _normalize(location)
        for i, s in enumerate(stops):
            ns = norm_stops[i]
            if ns in norm_loc or norm_loc in ns:
                current_idx = i
                break

    if current_idx is None:
        return

    name = entry["name"]
    was_fired = _travel_alert_fired.get(name, False)

    # Geographic sanity latch: remember if the GPS actually got close to the
    # alert end location during this trip. A stop-index jump alone must not
    # complete the alert from far away.
    end_dist = _distance_to_station_m(trip_info, alert["alert_end_location"])
    if end_dist is not None and end_dist <= TRIP_END_NEAR_M:
        _trip_end_near[name] = True

    boarding_location = alert.get("boarding_location")
    if boarding_location and not _boarding_notified.get(name):
        routes = get_route_details(trip_data)
        for r in routes:
            if _normalize(r.get("stationname")) == _normalize(boarding_location):
                try:
                    stop_lat = float(r.get("latitude", 0))
                    stop_lon = float(r.get("longitude", 0))
                except (TypeError, ValueError):
                    break
                if stop_lat and stop_lon:
                    bus_lat = trip_info.get("latitude")
                    bus_lon = trip_info.get("longitude")
                    if bus_lat is not None and bus_lon is not None:
                        bus_pt = Point(bus_lon, bus_lat)
                        stop_pt = Point(stop_lon, stop_lat)
                        dist_m = bus_pt.distance(stop_pt) * 111320
                        if dist_m <= 200:
                            notify_alert_message(
                                f"Bus arrived at {boarding_location}"
                                + _last_update_tail(trip_info)
                                + trip_status_tail(trip_info)
                            )
                            _boarding_notified[name] = True
                break

    if current_idx >= end_idx:
        if end_dist is not None and not _trip_end_near.get(name, False):
            if name not in _trip_end_hold_logged:
                _trip_end_hold_logged.add(name)
                log(
                    f"[alert] {name}: stop index past "
                    f"{alert['alert_end_location']} but GPS is {end_dist:.0f}m "
                    "away; not completing"
                )
            return
        if was_fired:
            notify_resumed()
            _travel_alert_fired.pop(name, None)
        _last_call_fired.pop(name, None)
        _boarding_notified.pop(name, None)
        entry["_state"] = "COMPLETED"
        entry["_completion_source"] = "trip"
        return

    if current_idx >= start_idx:
        if not was_fired:
            _fire_travel_alert(entry, trip_info)
            _travel_alert_fired[name] = True
        if _travel_alert_fired.get(name) and current_idx >= start_idx + 1:
            if not _last_call_fired.get(name):
                queue_notify(
                    "Last call to leave! "
                    + alert["notification"]
                    + _last_update_tail(trip_info)
                    + trip_status_tail(trip_info)
                )
                _last_call_fired[name] = True
        return

    if was_fired:
        notify_resumed()
        _travel_alert_fired.pop(name, None)
        _last_call_fired.pop(name, None)

def _fire_travel_alert(entry: dict[str, Any], trip_info: dict[str, Any]) -> None:
    """Send the travel alert notification and log the formatted block."""
    alert = entry["alert"]
    log_separator()
    print_blank()
    print_section("TRAVEL ALERT")
    print_blank()
    log("Alert Name")
    log(entry["name"])
    print_blank()
    log("Source")
    log(entry["source"])
    print_blank()
    log("Destination")
    log(entry["destination"])
    print_blank()
    log("Bus Segment")
    log(alert["alert_start_location"])
    print_arrow()
    log(alert["alert_end_location"])
    print_blank()
    log("Notification")
    log(alert["notification"])
    print_blank()
    log_separator()
    print_blank()

    queue_notify(
        alert["notification"]
        + _last_update_tail(trip_info)
        + trip_status_tail(trip_info)
    )


def check_trip_start(trip_info: dict[str, Any], entry: dict[str, Any]) -> None:
    """
    Fire a one-shot alert when the bus first starts moving from its source.

    On the first poll where the matching trip is active, the bus's current
    position is stored as the trip-start anchor (the parked/resting position).
    Once the bus has moved more than *trip_start_distance_m* away from that
    anchor, a notification is sent.  Does not affect the existing travel alert,
    last-call, or boarding logic.

    Distance threshold defaults to 100m when *trip_start_distance_m* is not set.
    """
    global _trip_start_anchor, _trip_start_fired

    name = entry["name"]
    if _trip_start_fired.get(name, False):
        return

    dist_m = entry.get("trip_start_distance_m", 100)
    if dist_m <= 0:
        dist_m = 100

    lat = trip_info.get("latitude")
    lon = trip_info.get("longitude")
    if lat is None or lon is None:
        return

    anchor = _trip_start_anchor.get(name)
    if anchor is None:
        _trip_start_anchor[name] = (lat, lon)
        log(f"Trip-start anchor set for {name} at ({lat}, {lon}); will alert after {dist_m}m movement.")
        print_blank()
        return

    bus_pt = Point(lon, lat)
    anchor_pt = Point(anchor[1], anchor[0])
    moved_m = bus_pt.distance(anchor_pt) * 111320

    if moved_m <= dist_m:
        return

    source = trip_info.get("source") or "Unknown"
    message = (
        f"Bus started from source location {source} "
        f"and covered {moved_m:.0f} meters"
    ) + _last_update_tail(trip_info) + trip_status_tail(trip_info)
    _fire_trip_start_block(entry, source, moved_m, message)
    notify_alert_message(message)
    _trip_start_fired[name] = True
    _trip_start_anchor.pop(name, None)


def _fire_trip_start_block(
    entry: dict[str, Any],
    source: str,
    moved_m: float,
    message: str,
) -> None:
    """Log a formatted block describing a trip-start alert."""
    log_separator()
    print_blank()
    print_section("TRIP START ALERT")
    print_blank()
    log("Alert Name")
    log(entry["name"])
    print_blank()
    log("Source")
    log(source)
    print_blank()
    log("Destination")
    log(entry.get("destination", "") or "")
    print_blank()
    log("Moved")
    log(f"{moved_m:.0f} meters")
    print_blank()
    log("Notification")
    log(message)
    print_blank()
    log_separator()
    print_blank()


def check_travel_alerts(
    trip_info: dict[str, Any],
    trip_data: dict[str, Any],
    schedule: list[dict[str, Any]],
) -> None:
    """Evaluate alerts from enabled schedule entries against the current trip."""
    global _travel_alert_fired, _last_call_fired, _boarding_notified

    if not schedule:
        return
    if trip_info["is_idle"]:
        return
    if not trip_info["source"] or not trip_info["destination"]:
        return

    if DEVELOPMENT_MODE:
        stops = _build_stop_list(trip_data)
        if stops:
            loc = trip_info.get("location")
            current_idx = None
            if loc:
                norm_loc = _normalize(loc)
                norm_stops = [_normalize(s) for s in stops]
                for i, ns in enumerate(norm_stops):
                    if ns in norm_loc or norm_loc in ns:
                        current_idx = i
                        break
            log("Route stop list:")
            for i, s in enumerate(stops):
                marker = "  <<<<<" if i == current_idx else ""
                log(f"  {i}: {s}{marker}")

    for entry in schedule:
        if not entry.get("enabled", False):
            continue
        if not is_in_window(datetime.now(), entry):
            continue
        if entry.get("_state") == "COMPLETED":
            continue
        alert = entry.get("alert")
        if not alert:
            continue

        if not matches_day(trip_info, entry):
            _travel_alert_fired.pop(entry["name"], None)
            _last_call_fired.pop(entry["name"], None)
            _boarding_notified.pop(entry["name"], None)
            _trip_start_anchor.pop(entry["name"], None)
            _trip_start_fired.pop(entry["name"], None)
            _trip_end_near.pop(entry["name"], None)
            _trip_end_hold_logged.discard(entry["name"])
            continue

        if not matches_route(trip_info, entry):
            _travel_alert_fired.pop(entry["name"], None)
            _last_call_fired.pop(entry["name"], None)
            _boarding_notified.pop(entry["name"], None)
            _trip_start_anchor.pop(entry["name"], None)
            _trip_start_fired.pop(entry["name"], None)
            _trip_end_near.pop(entry["name"], None)
            _trip_end_hold_logged.discard(entry["name"])
            continue

        if entry.get("alert_on_trip_start"):
            check_trip_start(trip_info, entry)

        _check_alert_positional(trip_info, trip_data, entry)


################################################################################
# Idle State
################################################################################


def print_idle_status(trip_info: dict[str, Any]) -> None:
    """Print the idle status block showing current location."""
    location_name = "Unknown"
    if trip_info["_raw_location_valid"]:
        location_name = trip_info["location"] or "Unknown"
        lat = trip_info["latitude"]
        lon = trip_info["longitude"]
        if lat is not None and lon is not None:
            location_name = f"{location_name} ({lat}, {lon})"

    log_separator()
    print_blank()
    print_section("Bus Status")
    print_blank()
    log("Idle (No Active Trip)")
    print_blank()
    log("Current Location")
    log(location_name)
    print_blank()
    log("Waiting for next trip...")
    print_blank()
    log_separator()
    print_blank()


def _reset_fallback_state() -> None:
    """Clear location-fallback per-window state (call at Schedule Started / new day)."""
    global _fb_anchor, _fb_move_notified, _fb_trigger_point
    _fb_anchor = None
    _fb_move_notified = False
    _fb_trigger_point = None
    _fb_zone_warned.clear()
    _fb_history.clear()
    _fb_toward_streak.clear()
    _fb_source_seen.clear()
    _fb_outside_end.clear()
    _fb_wrong_way.clear()
    _fb_verify_until.clear()
    _fb_suppress_logged.clear()


def check_location_fallback(
    trip_info: dict[str, Any],
    entry: dict[str, Any],
    bus_num: str,
) -> None:
    """Geofence fallback ladder when the bus has no trip assigned.

    Runs only while the tracker is idle (no RouteDetails) inside an active
    window. Stages, each one-shot per window:
      time_to_leave_zone entry -> queue time-to-leave notification
      last_call_move_m past the trigger point -> last-call notification
      boarding_zone entry -> "Bus arrived at ..." notification (only while
        approaching from the schedule source and not moving away)
      end_zone entry -> provisional COMPLETED (requires a confirmed approach
        from the source and sustained movement toward the destination)
    A fallback COMPLETED is provisional: the main loop keeps polling for a
    short verification period so a wrong-direction pass can be re-armed.
    Plus a generic move_alert_m heads-up when the bus moves far from its
    first-seen idle position regardless of zones.
    Shares _travel_alert_fired / _last_call_fired / _boarding_notified with
    trip mode so a trip appearing later never double-fires.
    """
    global _fb_anchor, _fb_move_notified, _fb_trigger_point

    lf = entry.get("location_fallback")
    if not lf:
        return

    lat = trip_info.get("latitude")
    lon = trip_info.get("longitude")
    if lat is None or lon is None:
        return
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return

    name = entry["name"]
    if entry.get("_state") == "COMPLETED":
        return
    bus_pt = Point(lon, lat)
    alert = entry.get("alert", {})
    tails = _last_update_tail(trip_info) + trip_status_tail(trip_info)

    if _fb_anchor is None:
        _fb_anchor = (lat, lon)
        log(f"[fallback] {name}: idle anchor set at ({lat}, {lon})")

    # Direction check: use a rolling displacement over several minutes and
    # compare its bearing with the bearing to the schedule destination.
    # A single noisy GPS fix must not flip the verdict.
    now_ts = time.time()
    moving_toward_dest = _update_fb_direction(entry, lat, lon, now_ts)
    toward_streak = _fb_toward_streak.get(name, 0)
    confirmed_toward = moving_toward_dest is True and toward_streak >= FB_DIR_CONFIRM_STREAK

    # Latch a wrong-direction verdict for the rest of this window. Once the
    # bus has been seen moving away from the destination, keep suppressing
    # zone alerts even if it later stops and the direction becomes unknown.
    # The latch clears only after sustained movement back toward it.
    if moving_toward_dest is False:
        _fb_wrong_way[name] = True
    elif confirmed_toward:
        _fb_wrong_way.pop(name, None)
    wrong_way = _fb_wrong_way.get(name, False)

    def _zone_dist(zone_key: str) -> Optional[tuple[float, float]]:
        """Return (distance_m, radius_m) if zone resolves, else None."""
        resolved = _resolve_zone(lf.get(zone_key))
        if resolved is None:
            if zone_key not in _fb_zone_warned:
                _fb_zone_warned.add(zone_key)
                log(
                    f"[fallback] {name}: zone '{zone_key}' unresolved "
                    f"(waiting for geocache); stage inactive this window"
                )
            return None
        zlat, zlon, zrad = resolved
        dist = bus_pt.distance(Point(zlon, zlat)) * 111320
        return dist, zrad

    def _moved_from_anchor_m() -> float:
        if _fb_anchor is None:
            return 0.0
        return bus_pt.distance(Point(_fb_anchor[1], _fb_anchor[0])) * 111320

    # Approach gate: the bus must have been seen near the schedule source
    # since this window started, and outside the end zone earlier in the
    # window. This stops the return leg (or an unrelated pass) from
    # completing the alert.
    src_coords = _station_coords(entry.get("source"))
    if src_coords is None:
        source_gate = True  # cannot verify; rely on the direction check
    else:
        src_dist = _geo_distance_m(lat, lon, src_coords[0], src_coords[1])
        if src_dist <= FB_SOURCE_RADIUS_M:
            if not _fb_source_seen.get(name):
                log(
                    f"[fallback] {name}: seen near source "
                    f"{entry.get('source')} ({src_dist:.0f}m)"
                )
            _fb_source_seen[name] = True
        source_gate = _fb_source_seen.get(name, False)

    end_resolved = _resolve_zone(lf.get("end_zone"))
    if end_resolved is None:
        outside_gate = True
    else:
        _ez_lat, _ez_lon, _ez_rad = end_resolved
        if _geo_distance_m(lat, lon, _ez_lat, _ez_lon) > _ez_rad + FB_END_APPROACH_MARGIN_M:
            if not _fb_outside_end.get(name):
                log(f"[fallback] {name}: outside end zone, approach recorded")
            _fb_outside_end[name] = True
        outside_gate = _fb_outside_end.get(name, False)

    approach_ok = source_gate and outside_gate

    # The bus is on the schedule's source->destination leg when either it was
    # seen near the source and has not gone the wrong way since, or it is
    # currently moving toward the destination. A wrong-way pass that later
    # stops inside a zone stays blocked by the wrong_way latch.
    leg_ok = (approach_ok and not wrong_way) or confirmed_toward

    def _leg_reason() -> str:
        if wrong_way:
            return "moving away from destination"
        return "not approaching from schedule source"

    fired_this_poll = False

    # Stage 1: time-to-leave zone entry (requires movement from anchor so a
    # bus parked at the source inside the zone overnight does not fire)
    if not _travel_alert_fired.get(name):
        z = _zone_dist("time_to_leave_zone")
        if z is not None:
            dist, zrad = z
            depart_gate = float(entry.get("trip_start_distance_m", 50))
            if dist <= zrad and _moved_from_anchor_m() >= depart_gate:
                if leg_ok:
                    queue_notify(alert.get("notification", "") + tails)
                    _travel_alert_fired[name] = True
                    _fb_trigger_point = (lat, lon)
                    fired_this_poll = True
                    log(f"[fallback] {name}: time-to-leave zone entry")
                else:
                    key = f"{name}:time-to-leave"
                    if key not in _fb_suppress_logged:
                        _fb_suppress_logged.add(key)
                        log(
                            f"[fallback] {name}: time-to-leave zone entered "
                            f"but {_leg_reason()}, suppressed"
                        )

    # Stage 2: last call — moved past the trigger point
    if (
        _travel_alert_fired.get(name)
        and not _last_call_fired.get(name)
        and _fb_trigger_point is not None
    ):
        try:
            last_call_m = float(lf.get("last_call_move_m", 600))
        except (TypeError, ValueError):
            last_call_m = 600.0
        trig = bus_pt.distance(
            Point(_fb_trigger_point[1], _fb_trigger_point[0])
        ) * 111320
        if trig > last_call_m:
            if leg_ok:
                queue_notify(
                    "Last call to leave! " + alert.get("notification", "") + tails
                )
                _last_call_fired[name] = True
                fired_this_poll = True
                log(f"[fallback] {name}: last call ({trig:.0f}m past trigger)")
            else:
                key = f"{name}:last-call"
                if key not in _fb_suppress_logged:
                    _fb_suppress_logged.add(key)
                    log(
                        f"[fallback] {name}: last call passed but "
                        f"{_leg_reason()}, suppressed"
                    )

    # Stage 3: boarding zone entry (only while approaching from the source
    # and not moving away from the destination)
    if not _boarding_notified.get(name):
        z = _zone_dist("boarding_zone")
        if z is not None:
            dist, zrad = z
            if dist <= zrad and leg_ok:
                boarding_location = alert.get("boarding_location") or "boarding point"
                notify_alert_message(
                    f"Bus arrived at {boarding_location}" + tails
                )
                _boarding_notified[name] = True
                fired_this_poll = True
                log(f"[fallback] {name}: boarding zone entry")
            elif dist <= zrad:
                key = f"{name}:boarding"
                if key not in _fb_suppress_logged:
                    _fb_suppress_logged.add(key)
                    log(
                        f"[fallback] {name}: boarding zone entered but "
                        f"{_leg_reason()}, suppressed"
                    )

    # Stage 4: end zone -> COMPLETED (deferred until boarding fired if a
    # boarding zone is configured, since its radius can be smaller and sit
    # inside the end zone). Requires a confirmed approach from the source
    # and sustained movement toward the destination.
    if lf.get("end_zone"):
        z = _zone_dist("end_zone")
        if z is not None:
            dist, zrad = z
            boarding_pending = lf.get("boarding_zone") and not _boarding_notified.get(name)
            if dist <= zrad and not boarding_pending and confirmed_toward and approach_ok:
                end_name = alert.get("alert_end_location") or "end zone"
                queue_notify(
                    f"{name} alert completed — bus crossed {end_name}." + tails
                )
                entry["_state"] = "COMPLETED"
                entry["_completion_source"] = "fallback"
                _fb_verify_until[name] = time.monotonic() + FB_VERIFY_SECS
                fired_this_poll = True
                log(f"[fallback] {name}: end zone entry -> COMPLETED (provisional)")
            elif dist <= zrad and not boarding_pending:
                if not approach_ok:
                    reason = "not approaching from schedule source"
                else:
                    reason = "direction not confirmed"
                log(
                    f"[fallback] {name}: end zone entered but {reason}, "
                    "completion suppressed"
                )

    # Generic movement heads-up, checked last and skipped when a zone stage
    # fired this poll (bus appearing mid-route and entering a zone at once
    # should not double-notify).
    move_alert_m = lf.get("move_alert_m")
    if (
        move_alert_m
        and not _fb_move_notified
        and not fired_this_poll
        and not _travel_alert_fired.get(name)
    ):
        if _moved_from_anchor_m() > float(move_alert_m):
            queue_notify(
                f"Bus {bus_num} is moving near "
                f"{trip_info.get('location') or 'Unknown'}, but no trip is "
                f"assigned. Check the BMTC app."
                + tails
            )
            _fb_move_notified = True


def _rearm_fallback(entry: dict[str, Any], reason: str) -> None:
    """Undo a provisional fallback completion so alerts can fire again."""
    name = entry["name"]
    entry["_state"] = "ACTIVE"
    entry.pop("_completion_source", None)
    _completed_notified.discard(name)
    _boarding_notified.pop(name, None)
    _fb_verify_until.pop(name, None)
    _fb_toward_streak[name] = 0
    _trip_end_near.pop(name, None)
    _trip_end_hold_logged.discard(name)
    log(f"[fallback] {name}: alert re-armed — {reason}")


def check_fallback_rearm(
    trip_info: dict[str, Any],
    entry: dict[str, Any],
    bus_num: str,
) -> None:
    """Re-arm a provisional fallback completion if the bus was only passing.

    A completion is re-armed when the bus leaves the end zone heading back
    toward the schedule source, or when a matching trip appears while the bus
    is away from the end zone. A genuine arrival continues toward the
    destination and stays completed.
    """
    if entry.get("_state") != "COMPLETED":
        return
    if entry.get("_completion_source") != "fallback":
        return
    if not is_in_window(datetime.now(), entry):
        return

    lf = entry.get("location_fallback")
    if not lf:
        return
    lat = trip_info.get("latitude")
    lon = trip_info.get("longitude")
    if lat is None or lon is None:
        return
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return

    name = entry["name"]
    _record_fb_sample(name, lat, lon, time.time())

    end_resolved = _resolve_zone(lf.get("end_zone"))
    if end_resolved is None:
        return
    end_lat, end_lon, end_rad = end_resolved
    end_dist = _geo_distance_m(lat, lon, end_lat, end_lon)

    if not trip_info.get("is_idle") and matches_route(trip_info, entry):
        if end_dist > end_rad + FB_END_APPROACH_MARGIN_M:
            _rearm_fallback(entry, "matching trip appeared away from end zone")
        return

    if end_dist <= end_rad + FB_END_APPROACH_MARGIN_M:
        return

    src_coords = _station_coords(entry.get("source"))
    if src_coords is None:
        return
    movement = _fb_movement(name)
    if movement is None:
        return
    moved, move_bearing = movement
    src_bearing = _bearing_deg(lat, lon, src_coords[0], src_coords[1])
    if _angle_diff_deg(move_bearing, src_bearing) <= FB_DIR_MAX_ANGLE:
        _rearm_fallback(
            entry,
            f"left end zone toward source ({moved:.0f}m, bearing {move_bearing:.0f}\u00b0)",
        )


def check_completed_fallback_rearms(
    trip_info: dict[str, Any],
    schedule: list[dict[str, Any]],
    bus_num: str,
) -> None:
    """Run re-arm checks for every provisionally completed fallback alert."""
    now = datetime.now()
    for entry in schedule:
        if entry.get("_state") != "COMPLETED":
            continue
        if entry.get("_completion_source") != "fallback":
            continue
        if not is_in_window(now, entry):
            continue
        check_fallback_rearm(trip_info, entry, bus_num)


################################################################################
# Monitoring
################################################################################


def monitor(
    session: requests.Session,
    vehicle_id: int,
    bus_num: str,
    offline_after: timedelta,
    poll_interval: int,
    schedule: Optional[list[dict[str, Any]]] = None,
    schedule_name: Optional[str] = None,
) -> None:
    """Perform a single poll of vehicle tracking data."""
    global _was_idle, _last_good_refresh, _stale_notified, _stale_since, _last_good_location, _last_good_route

    log_separator()
    log(datetime.now().strftime("%a %b %d %H:%M:%S"))
    if schedule_name:
        log(f"[{schedule_name}] Checking {bus_num}")
    else:
        log(f"Checking {bus_num}")
    log_separator()
    print_blank()

    trip_data = fetch_trip_details(session, vehicle_id)
    if trip_data is None:
        if _last_good_refresh and datetime.now() - _last_good_refresh > offline_after:
            if not _stale_notified:
                _stale_since = _last_good_refresh
                msg = (
                    f"Bus {bus_num} tracking is stale. "
                    f"No API response received since {_last_good_refresh}. "
                    f"Location: {_last_good_location or 'Unknown'}. "
                    f"Route: {_last_good_route or 'N/A'}."
                )
                notify_alert_message(msg)
                _stale_notified = True
        log(f"Network/API error. Retrying in {poll_interval} seconds...")
        print_blank()
        return

    trip_info = extract_trip_info(trip_data)
    resolve_segment(trip_info, trip_data)

    if trip_info["last_refresh"] is not None:
        if _last_good_refresh is None or trip_info["last_refresh"] > _last_good_refresh:
            _last_good_refresh = trip_info["last_refresh"]
            _last_good_location = trip_info["location"]
            src = trip_info["source"] or "N/A"
            dst = trip_info["destination"] or "N/A"
            _last_good_route = f"{src} \u2192 {dst}"

    state = determine_tracker_state(trip_info, offline_after)

    if state == TRACKER_OFFLINE:
        check_tracking(trip_info, bus_num, offline_after)
        return

    if state == TRACKER_IDLE:
        check_tracking(trip_info, bus_num, offline_after)
        _was_idle = True
        print_idle_status(trip_info)
        if schedule:
            now = datetime.now()
            check_completed_fallback_rearms(trip_info, schedule, bus_num)
            for entry in schedule:
                if not is_in_window(now, entry):
                    continue
                if entry.get("_state") == "COMPLETED":
                    continue
                check_location_fallback(trip_info, entry, bus_num)
        return

    if state == TRACKER_RUNNING:
        check_tracking(trip_info, bus_num, offline_after)
        learn_geocache(trip_data)
        if _was_idle:
            _was_idle = False
        if schedule:
            check_completed_fallback_rearms(trip_info, schedule, bus_num)
            check_travel_alerts(trip_info, trip_data, schedule)
        return


################################################################################
# Startup Banner
################################################################################


def print_startup_banner(
    config: dict[str, Any],
    bus_num: str,
    vehicle_id: int,
    always_track: bool,
) -> None:
    """Print a one-time startup summary with full configuration details."""
    log_separator()
    log(f"BMTC Bus Tracker v{VERSION}")
    log_separator()
    print_blank()
    print_key_value("Bus Number", bus_num)
    print_key_value("Vehicle ID", vehicle_id)
    print_blank()
    print_key_value("Poll Interval", f"{config['poll_interval_secs']} sec")
    print_key_value("Offline Alert", f"{config['offline_after_mins']} min")
    print_key_value("HTTP Timeout", f"{_http_timeout} sec")
    print_blank()

    if always_track:
        log("Mode                : Continuous tracking (schedule ignored)")
    else:
        enabled_entries = [e for e in config["schedule"] if e.get("enabled", False)]
        for i, entry in enumerate(enabled_entries):
            days_str = format_schedule_days(entry["days"])
            alert = entry["alert"]
            log(entry["name"])
            log(days_str)
            log(f"{entry['start']} - {entry['end']}")
            log(entry["source"])
            print_arrow()
            log(entry["destination"])
            log("Alert")
            log(alert["alert_start_location"])
            print_arrow()
            log(alert["alert_end_location"])
            log("Notification")
            log(alert["notification"])
            lf = entry.get("location_fallback")
            if lf:
                log("Fallback zones (no trip)")
                stages = []
                if lf.get("time_to_leave_zone"):
                    stages.append("time-to-leave")
                if lf.get("last_call_move_m"):
                    stages.append(f"last-call ({lf['last_call_move_m']}m move)")
                if lf.get("boarding_zone"):
                    stages.append("boarding")
                if lf.get("end_zone"):
                    stages.append("end")
                if lf.get("move_alert_m"):
                    stages.append(f"move-alert ({lf['move_alert_m']}m)")
                log(" + ".join(stages) if stages else "none")
            if i < len(enabled_entries) - 1:
                log("-" * 56)
    print_blank()
    log("Send SIGUSR1 to toggle HTTP message display")
    print_blank()

    log_separator()
    print_blank()


################################################################################
# Main
################################################################################


def main() -> None:
    """Entry point."""
    global _verbose, _show_http_msgs, _http_timeout
    global _stale_notified, _stale_since

    args = parse_cli_args()

    if args.version:
        log(f"bmtc_tracker.py version {VERSION}")
        sys.exit(0)

    _verbose = args.verbose
    _show_http_msgs = args.show_http_msgs

    config_path = find_config()
    config = load_config(config_path)
    init_logging(config)
    validate_config(config)

    bus_num = args.bus_num or config["bus_number"]
    poll_interval = config["poll_interval_secs"]
    offline_after = timedelta(minutes=config["offline_after_mins"])
    _http_timeout = args.timeout or config.get("http_timeout_secs", 10)
    always_track = args.always_track
    schedule = config["schedule"]
    for entry in schedule:
        entry["_state"] = "ACTIVE"

    session = requests.Session()
    log(f"Resolving vehicle ID for {bus_num}...")
    vehicle_id = resolve_vehicle_id(session, bus_num)

    print_startup_banner(config, bus_num, vehicle_id, always_track)

    _active_schedule: Optional[str] = None
    _current_date = datetime.now().date()
    first_iteration = True

    while True:
        if always_track:
            monitor(session, vehicle_id, bus_num, offline_after, poll_interval, schedule, "Always")
            sleep_until(datetime.now() + timedelta(seconds=poll_interval))
            continue

        now = datetime.now()

        new_date = now.date()
        if new_date != _current_date:
            _current_date = new_date
            for entry in schedule:
                entry["_state"] = "ACTIVE"
                entry.pop("_completion_source", None)
            _travel_alert_fired.clear()
            _last_call_fired.clear()
            _boarding_notified.clear()
            _trip_start_anchor.clear()
            _trip_start_fired.clear()
            _trip_end_near.clear()
            _trip_end_hold_logged.clear()
            _completed_notified.clear()
            _reset_fallback_state()
            log("New day. All schedules reset.")
            print_blank()

        active_schedule_list = schedule
        active = get_active_window_name(now, active_schedule_list)
        suppress_start_notify = first_iteration
        first_iteration = False

        if active:
            active_entry = next((e for e in schedule if e["name"] == active), None)
            if active != _active_schedule:
                if _active_schedule is not None:
                    log(f"{_active_schedule} Schedule Ended")
                log(f"{active} Schedule Started")
                print_blank()
                _active_schedule = active
                _stale_notified = False
                _stale_since = None
                _reset_fallback_state()
                if active_entry is not None:
                    if suppress_start_notify:
                        log(
                            f"Started inside active {active} window; "
                            "start notification suppressed."
                        )
                    else:
                        notify_tracking_started(active, bus_num, active_entry)

            is_completed = active_entry and active_entry.get("_state") == "COMPLETED"
            completion_source = (
                active_entry.get("_completion_source") if active_entry else None
            )

            if is_completed:
                if active not in _completed_notified:
                    log_separator()
                    log(f"{active} alert completed — bus crossed {active_entry['alert']['alert_end_location']}.")
                    log_separator()
                    print_blank()
                    _completed_notified.add(active)
                    if completion_source == "fallback":
                        log(
                            f"{active}: provisional completion — watching "
                            f"{format_wait_duration(FB_VERIFY_SECS)} for a "
                            "wrong-direction pass before sleeping."
                        )
                        print_blank()

                # A fallback completion is provisional: keep polling briefly so
                # a wrong-way pass through the end zone can be re-armed.
                verify_until = _fb_verify_until.get(active, 0.0)
                if completion_source == "fallback" and time.monotonic() < verify_until:
                    monitor(
                        session,
                        vehicle_id,
                        bus_num,
                        offline_after,
                        poll_interval,
                        schedule,
                        active,
                    )
                    sleep_until(datetime.now() + timedelta(seconds=poll_interval))
                    continue

                next_dt = find_next_window(datetime.now(), schedule)
                target_name = ""
                if next_dt:
                    for e in schedule:
                        if not e.get("enabled", False):
                            continue
                        t = time_str_to_time(e["start"])
                        if next_dt.strftime("%a") in e["days"] and t == next_dt.time():
                            target_name = f"{e['name']} at {e['start']}"
                            log(f"Next schedule: {target_name}")
                            break
                else:
                    log("No upcoming schedules.")
                if _active_schedule is not None:
                    log(f"{_active_schedule} Schedule Ended")
                    print_blank()
                    _active_schedule = None
                if next_dt:
                    sleep_secs = (next_dt - datetime.now()).total_seconds()
                    if sleep_secs > 0:
                        if target_name:
                            log(f"Sleeping for {format_wait_duration(sleep_secs)} till {target_name}")
                        sleep_until(next_dt)
                    continue
                sleep_until(datetime.now() + timedelta(hours=1))
                continue
            else:
                monitor(session, vehicle_id, bus_num, offline_after, poll_interval, schedule, active)

            sleep_until(datetime.now() + timedelta(seconds=poll_interval))
        else:
            if _active_schedule is not None:
                log(f"{_active_schedule} Schedule Ended")
                print_blank()
                _active_schedule = None

            next_window = find_next_window(now, active_schedule_list)
            if next_window is None:
                log(f"{datetime.now():%a %b %d %H:%M:%S} No upcoming windows found in the next 14 days. Sleeping 1 hour.")
                sleep_until(datetime.now() + timedelta(hours=1))
                continue

            sleep_secs = (next_window - datetime.now()).total_seconds()
            if sleep_secs <= 0:
                continue

            wait_str = format_wait_duration(sleep_secs)
            log_separator()
            print_blank()
            log("Outside Monitoring Window")
            print_blank()
            log("Current Time")
            log(f"{now.strftime('%a %b %d %H:%M:%S')}")
            print_blank()
            log("Next Monitoring Window")
            log(f"{next_window.strftime('%a %b %d %H:%M:%S')}")
            print_blank()
            log("Sleeping For")
            log(wait_str)
            print_blank()
            log_separator()
            print_blank()
            sleep_until(next_window)


if __name__ == "__main__":
    main()
