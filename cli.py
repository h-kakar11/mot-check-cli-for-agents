from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

__version__ = "1.0.0"

DEFAULT_API_BASE = "https://history.mot.api.gov.uk"
DEFAULT_SCOPE = "https://tapi.dvsa.gov.uk/.default"
TOKEN_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
REGISTER_URL = "https://documentation.history.mot.api.gov.uk/mot-history-api/register"
USER_AGENT = f"mot-check-cli/{__version__}"

HTTP_TIMEOUT = 20      # seconds for each HTTP request
MAX_RETRIES = 3        # retries after rate limits (429) and server errors (5xx)
MAX_RETRY_WAIT = 30    # longest wait between retries, in seconds
KM_TO_MILES = 0.621371
LONG_GAP_DAYS = 400    # about 13 months: a longer gap between tests is reported
DUE_SOON_DAYS = 30     # warn when the MOT runs out within this many days


# =============================================================================
# Errors
# =============================================================================

class ConfigError(Exception):
    """Required settings are missing."""

    def __init__(self, missing: List[str]) -> None:
        super().__init__("Missing settings: " + ", ".join(missing))
        self.missing = missing


class MotApiError(Exception):
    """The MOT History API, or its login service, returned an error."""

    def __init__(self, message: str, status: Optional[int] = None,
                 code: Optional[str] = None, request_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id


class VehicleNotFound(MotApiError):
    """The API has no record for the registration."""


# Error codes: https://documentation.history.mot.api.gov.uk/mot-history-api/error-codes/
ERROR_HINTS = {
    "MOTH-BR-01": "The request was not valid.",
    "MOTH-UA-01": "Authorisation failed. Check MOT_CLIENT_ID, MOT_CLIENT_SECRET and MOT_TOKEN_URL.",
    "MOTH-FB-01": "Your API account does not have access to this endpoint.",
    "MOTH-FB-02": "The access token has expired.",
    "MOTH-FB-03": "The API key was not recognised. Check MOT_API_KEY.",
    "MOTH-FB-04": "The access token was missing from the request.",
    "MOTH-RL-01": "Your daily quota is used up. Access comes back automatically within 24 hours.",
    "MOTH-RL-02": "Too many requests in a short time. Wait a few minutes and try again.",
    "MOTH-NP-02": "The registration is missing.",
    "MOTH-IV-03": "The registration is not valid.",
    "MOTH-NF-02": "The API address was not found. Check MOT_API_BASE.",
    "MOTH-UN-01": "DVSA reported an unknown error. Try again later.",
}

STATUS_HINTS = {
    400: "The request was not valid.",
    401: "Authorisation failed. Check your API credentials.",
    403: "Access was denied. Check MOT_API_KEY.",
    429: "The rate limit was reached. Wait a moment and try again.",
    500: "The DVSA service had an error. Try again later.",
    502: "The DVSA service is not available. Try again later.",
    503: "The DVSA service is not available. Try again later.",
    504: "The DVSA service timed out. Try again later.",
}


def describe_api_error(status: int, code: Optional[str], message: str) -> str:
    """Turn an API error into a short, helpful message."""
    hint = ERROR_HINTS.get(code or "") or STATUS_HINTS.get(status) or "Unexpected response from the API."
    text = f"{hint} (HTTP {status}{', ' + code if code else ''})"
    if message and message.strip().rstrip(".").lower() not in hint.lower():
        text += f"\n  DVSA says: {message.strip()}"
    return text


# =============================================================================
# Settings
# =============================================================================

@dataclass
class Config:
    client_id: str
    client_secret: str
    api_key: str
    token_url: str
    scope: str = DEFAULT_SCOPE
    api_base: str = DEFAULT_API_BASE


def load_dotenv(path: Path) -> None:
    """Read KEY=VALUE lines from a .env file. Real environment variables win."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def load_config() -> Config:
    """Get the API settings from the environment and any .env file."""
    load_dotenv(Path.cwd() / ".env")
    load_dotenv(Path(__file__).resolve().parent / ".env")

    def env(name: str) -> str:
        return os.environ.get(name, "").strip()

    token_url = env("MOT_TOKEN_URL")
    if not token_url and env("MOT_TENANT_ID"):
        token_url = TOKEN_URL_TEMPLATE.format(tenant=env("MOT_TENANT_ID"))

    required = {
        "MOT_CLIENT_ID": env("MOT_CLIENT_ID"),
        "MOT_CLIENT_SECRET": env("MOT_CLIENT_SECRET"),
        "MOT_API_KEY": env("MOT_API_KEY"),
        "MOT_TOKEN_URL": token_url,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise ConfigError(missing)

    return Config(
        client_id=required["MOT_CLIENT_ID"],
        client_secret=required["MOT_CLIENT_SECRET"],
        api_key=required["MOT_API_KEY"],
        token_url=token_url,
        scope=env("MOT_SCOPE") or DEFAULT_SCOPE,
        api_base=(env("MOT_API_BASE") or DEFAULT_API_BASE).rstrip("/"),
    )


# =============================================================================
# API client
# =============================================================================

def _read_json(body: bytes) -> Dict[str, Any]:
    """Decode a JSON object. Return {} if the body is not a JSON object."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _http(request: urllib.request.Request) -> Tuple[int, bytes, Any]:
    """Send a request. Return (status, body, headers). HTTP errors are returned, not raised."""
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return exc.code, body, exc.headers
    except urllib.error.URLError as exc:
        host = urllib.parse.urlsplit(request.full_url).netloc
        raise MotApiError(f"Could not connect to {host}: {exc.reason}") from None
    except (socket.timeout, TimeoutError):
        raise MotApiError("The request timed out. Check your internet connection and try again.") from None
    except OSError as exc:
        raise MotApiError(f"Network error: {exc}") from None


def _retry_after(headers: Any) -> Optional[float]:
    """Read the Retry-After header (in seconds), if there is one."""
    value = headers.get("Retry-After") if headers is not None else None
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None


class MotHistoryClient:
    """Small client for the DVSA MOT History API (v1)."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._token: Optional[str] = None
        self._token_expires_at = 0.0

    def _access_token(self, refresh: bool = False) -> str:
        """Get an OAuth2 access token (client credentials). Tokens are reused until they expire."""
        if self._token and not refresh and time.time() < self._token_expires_at:
            return self._token

        form = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "scope": self.config.scope,
        }).encode("ascii")
        request = urllib.request.Request(
            self.config.token_url,
            data=form,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        status, body, _ = _http(request)
        payload = _read_json(body)
        token = payload.get("access_token")
        if status != 200 or not token:
            detail = str(payload.get("error_description") or payload.get("error") or "").strip()
            message = f"Login to the DVSA API failed (HTTP {status})."
            if detail:
                message += f"\n  Login service says: {detail.splitlines()[0]}"
            message += "\n  Check MOT_CLIENT_ID, MOT_CLIENT_SECRET, MOT_TOKEN_URL and MOT_SCOPE."
            raise MotApiError(message, status=status)

        try:
            lifetime = int(payload.get("expires_in", 3600))
        except (TypeError, ValueError):
            lifetime = 3600
        self._token = str(token)
        # Renew a little early so that a token never runs out mid-request.
        self._token_expires_at = time.time() + max(lifetime - 120, 30)
        return self._token

    def vehicle_by_registration(self, registration: str) -> Dict[str, Any]:
        """Return the vehicle details and MOT tests for one registration."""
        url = (f"{self.config.api_base}/v1/trade/vehicles/registration/"
               f"{urllib.parse.quote(registration, safe='')}")
        refresh = False
        token_renewed = False

        for attempt in range(MAX_RETRIES + 1):
            request = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self._access_token(refresh)}",
                "X-API-Key": self.config.api_key,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            })
            refresh = False
            status, body, headers = _http(request)

            if status == 200:
                data = _read_json(body)
                if not data:
                    raise MotApiError("The API sent data that could not be read.", status=status)
                return data

            error = _read_json(body)
            code = error.get("errorCode")
            message = str(error.get("errorMessage") or error.get("message") or "")
            request_id = error.get("requestId")

            if code == "MOTH-NF-01" or (status == 404 and code != "MOTH-NF-02"):
                raise VehicleNotFound(f"No MOT record found for {registration}.", status, code, request_id)

            # The token expired or was refused: get a new one and try once more.
            if (status == 401 or code in ("MOTH-FB-02", "MOTH-FB-04")) and not token_renewed:
                token_renewed = True
                refresh = True
                continue

            retryable = status >= 500 or (status == 429 and code != "MOTH-RL-01")
            if retryable and attempt < MAX_RETRIES:
                wait = _retry_after(headers)
                time.sleep(min(wait if wait is not None else 2 ** attempt, MAX_RETRY_WAIT))
                continue

            raise MotApiError(describe_api_error(status, code, message), status, code, request_id)

        raise MotApiError("The API did not answer after several tries. Try again later.")


# =============================================================================
# Reading the API data
# =============================================================================

def normalise_registration(text: str) -> Optional[str]:
    """'ab12 cde' -> 'AB12CDE'. Return None if it cannot be a UK registration."""
    reg = re.sub(r"[\s\-]+", "", text or "").upper()
    return reg if re.fullmatch(r"[A-Z0-9]{1,8}", reg) else None


def split_registrations(words: List[str]) -> List[str]:
    """Turn command-line words into plates.

    'AB12 CDE' (typed without quotes) is one plate. 'AB12CDE XY34ZZZ' is two.
    Commas always separate plates: 'AB12 CDE, XY34 ZZZ'.
    """
    plates: List[str] = []
    for chunk in " ".join(words).split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if normalise_registration(chunk):
            plates.append(chunk)
        else:
            plates.extend(chunk.split())
    return plates


def parse_date(value: Any) -> Optional[date]:
    """Read 'YYYY-MM-DD' (or the start of a date-time). Return None if it is not a date."""
    if not isinstance(value, str) or len(value.strip()) < 10:
        return None
    try:
        return date.fromisoformat(value.strip()[:10].replace(".", "-"))
    except ValueError:
        return None


def parse_datetime(value: Any) -> Optional[datetime]:
    """Read an ISO 8601 date-time such as '2023-02-17T09:17:46.000Z'."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    # Python 3.8-3.10 only accepts 3 or 6 digits for fractions of a second.
    text = re.sub(r"(\d{2}:\d{2}:\d{2})\.(\d+)",
                  lambda m: f"{m.group(1)}.{(m.group(2) + '000000')[:6]}", text)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        day = parse_date(value)
        if day is None:
            return None
        moment = datetime(day.year, day.month, day.day)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _to_int(value: Any) -> Optional[int]:
    """'98,231' -> 98231. Return None if there are no digits."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    digits = re.sub(r"\D", "", str(value))
    return int(digits) if digits else None


@dataclass
class MotTest:
    completed: Optional[datetime]
    result: str                # PASSED or FAILED
    expiry: Optional[date]
    odometer: Optional[int]    # only set when the reading was taken
    unit: str                  # "mi", "km" or ""
    odometer_type: str         # READ, UNREADABLE or NO_ODOMETER
    number: str
    source: str                # DVSA, DVA NI or CVS
    location: str
    plate_at_test: str
    defects: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def day(self) -> Optional[date]:
        """Test date in local time (UK time on a UK computer)."""
        return self.completed.astimezone().date() if self.completed else None

    @property
    def miles(self) -> Optional[float]:
        if self.odometer is None:
            return None
        return self.odometer * KM_TO_MILES if self.unit == "km" else float(self.odometer)

    @classmethod
    def from_api(cls, raw: Dict[str, Any]) -> "MotTest":
        odometer_type = str(raw.get("odometerResultType") or "").upper()
        reading = _to_int(raw.get("odometerValue")) if odometer_type in ("READ", "") else None
        unit = {"MI": "mi", "KM": "km"}.get(str(raw.get("odometerUnit") or "").upper(),
                                           "mi" if reading is not None else "")
        defects = [d for d in (raw.get("defects") or []) if isinstance(d, dict)]
        return cls(
            completed=parse_datetime(raw.get("completedDate")),
            result=str(raw.get("testResult") or "").upper(),
            expiry=parse_date(raw.get("expiryDate")),
            odometer=reading,
            unit=unit,
            odometer_type=odometer_type,
            number=str(raw.get("motTestNumber") or ""),
            source=str(raw.get("dataSource") or ""),
            location=str(raw.get("location") or ""),
            plate_at_test=str(raw.get("registrationAtTimeOfTest") or ""),
            defects=defects,
        )


def _test_sort_key(test: MotTest) -> datetime:
    return test.completed or datetime.min.replace(tzinfo=timezone.utc)


# =============================================================================
# Checks on the data
# =============================================================================

def fmt_date(value: Optional[date]) -> str:
    return f"{value.day} {value.strftime('%b %Y')}" if value else "unknown date"


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def _years_months(months: int) -> str:
    years, months = divmod(max(months, 0), 12)
    parts = []
    if years:
        parts.append(plural(years, "year"))
    if months or not years:
        parts.append(plural(months, "month"))
    return " ".join(parts)


def describe_age(start: date, today: date) -> Optional[str]:
    if start > today:
        return None
    months = (today.year - start.year) * 12 + (today.month - start.month)
    if today.day < start.day:
        months -= 1
    return _years_months(months)


def fmt_reading(test: MotTest) -> str:
    return f"{test.odometer:,} {test.unit}" if test.odometer is not None else "no reading"


def analyse_mileage(tests: List[MotTest]) -> Tuple[List[Optional[int]], List[str], List[str]]:
    """Check the mileage history. `tests` must be oldest first.

    Returns:
      changes  - mileage change since the previous reading, for each test (in that test's unit)
      warnings - readings that are lower than an earlier reading
      notes    - other things worth knowing (unit changes, long gaps between tests)
    """
    changes: List[Optional[int]] = []
    warnings: List[str] = []
    notes: List[str] = []
    previous: Optional[MotTest] = None   # last test with a reading
    highest: Optional[MotTest] = None    # test with the highest reading so far

    for test in tests:
        change = None
        if test.odometer is not None and test.miles is not None:
            if previous is not None and previous.odometer is not None and previous.miles is not None:
                if previous.unit == test.unit:
                    change = test.odometer - previous.odometer
                else:
                    in_miles = test.miles - previous.miles
                    change = round(in_miles / KM_TO_MILES) if test.unit == "km" else round(in_miles)
                    notes.append(f"The odometer unit changed from {previous.unit} to {test.unit} "
                                 f"on {fmt_date(test.day)}.")
            if highest is not None and highest.miles is not None and test.miles < highest.miles - 0.5:
                warnings.append(f"{fmt_date(test.day)}: {fmt_reading(test)} is lower than "
                                f"{fmt_reading(highest)} on {fmt_date(highest.day)}.")
            if highest is None or highest.miles is None or test.miles > highest.miles:
                highest = test
            previous = test
        changes.append(change)

    dated = [t for t in tests if t.day]
    for older, newer in zip(dated, dated[1:]):
        if older.day and newer.day and (newer.day - older.day).days > LONG_GAP_DAYS:
            gap = _years_months(round((newer.day - older.day).days / 30.44))
            notes.append(f"No MOT test for {gap}, between {fmt_date(older.day)} and "
                         f"{fmt_date(newer.day)}. The vehicle may have been off the road.")
    return changes, warnings, notes


def average_miles_per_year(start: Optional[date], tests: List[MotTest]) -> Optional[int]:
    """Average yearly mileage, from the first-use date (or the first reading) to the latest reading."""
    readings = [t for t in tests if t.miles is not None and t.day]
    if not readings:
        return None
    latest = readings[-1]
    if start and latest.day and latest.miles is not None:
        years = (latest.day - start).days / 365.25
        if years >= 1:
            return round(latest.miles / years)
    first = readings[0]
    if len(readings) >= 2 and first.day and latest.day and first.miles is not None and latest.miles is not None:
        years = (latest.day - first.day).days / 365.25
        if years >= 1 and latest.miles >= first.miles:
            return round((latest.miles - first.miles) / years)
    return None


def mot_status(data: Dict[str, Any], tests: List[MotTest], today: date) -> Tuple[str, str]:
    """Return (level, text). Level is ok, warn, bad or info."""
    if not tests:
        due = parse_date(data.get("motTestDueDate"))
        if due is None:
            return "info", "No MOT tests on record."
        days = (due - today).days
        if days >= 0:
            level = "warn" if days <= DUE_SOON_DAYS else "ok"
            return level, f"No MOT needed yet. First MOT due {fmt_date(due)} (in {plural(days, 'day')})."
        return "bad", f"First MOT was due {fmt_date(due)} ({plural(-days, 'day')} ago). No test on record."

    expiries = [t.expiry for t in tests if t.result == "PASSED" and t.expiry]
    if not expiries:
        return "bad", "No passed MOT on record."
    expiry = max(expiries)
    days = (expiry - today).days
    if days < 0:
        return "bad", f"EXPIRED on {fmt_date(expiry)} ({plural(-days, 'day')} ago)."
    if days == 0:
        return "warn", f"Valid, but it runs out TODAY ({fmt_date(expiry)})."
    if days <= DUE_SOON_DAYS:
        return "warn", f"Valid until {fmt_date(expiry)}. Due soon: {plural(days, 'day')} left."
    return "ok", f"Valid until {fmt_date(expiry)} ({plural(days, 'day')} left)."


# =============================================================================
# Output
# =============================================================================

class Style:
    """Adds ANSI colours to text when colours are on."""

    _CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33",
              "blue": "34", "magenta": "35", "cyan": "36"}

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def __call__(self, text: str, *names: str) -> str:
        if not self.enabled or not names:
            return text
        codes = ";".join(self._CODES[name] for name in names)
        return f"\033[{codes}m{text}\033[0m"


def colours_supported(stream: Any) -> bool:
    """True if the stream is a terminal that can show ANSI colours."""
    if os.environ.get("NO_COLOR") or not hasattr(stream, "isatty") or not stream.isatty():
        return False
    if os.name != "nt":
        return True
    try:  # Turn on ANSI colours in the Windows console.
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11 if stream is sys.stdout else -12)
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def _can_encode(text: str) -> bool:
    try:
        text.encode(sys.stdout.encoding or "ascii")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


LEVEL_STYLES = {"ok": ("green",), "warn": ("yellow", "bold"), "bad": ("red", "bold"), "info": ("dim",)}
RESULT_STYLES = {"PASSED": ("green", "bold"), "FAILED": ("red", "bold")}
DEFECT_ORDER = ["DANGEROUS", "MAJOR", "FAIL", "PRS", "MINOR", "ADVISORY",
                "NON SPECIFIC", "USER ENTERED", "SYSTEM GENERATED"]
DEFECT_STYLES = {"DANGEROUS": ("red", "bold"), "MAJOR": ("red",), "FAIL": ("red",),
                 "PRS": ("magenta",), "MINOR": ("yellow",), "ADVISORY": ("cyan",)}


def _is_dangerous(defect: Dict[str, Any]) -> bool:
    return bool(defect.get("dangerous")) or str(defect.get("type") or "").upper() == "DANGEROUS"


def _defect_rank(defect: Dict[str, Any]) -> int:
    if _is_dangerous(defect):
        return -1
    kind = str(defect.get("type") or "").upper()
    return DEFECT_ORDER.index(kind) if kind in DEFECT_ORDER else len(DEFECT_ORDER)


def format_engine_size(value: Any) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    if text.isdigit():
        return f"{int(text):,} cc" if int(text) > 0 else None
    return text or None


def format_recall(value: Any, style: Style) -> str:
    text = str(value or "Unknown")
    if text.lower() == "yes":
        return style("YES - a safety recall is open. A dealer can fix it free of charge.", "red", "bold")
    if text.lower() == "no":
        return style("No", "green")
    return style(text, "dim")


def format_result(result: str, style: Style, pad: int = 0) -> str:
    text = result or "UNKNOWN"
    return style(f"{text:<{pad}}", *RESULT_STYLES.get(text, ()))


def format_test_mileage(test: MotTest, change: Optional[int]) -> str:
    if test.odometer is not None:
        text = fmt_reading(test)
        return f"{text} ({change:+,})" if change is not None else text
    return {"UNREADABLE": "mileage unreadable", "NO_ODOMETER": "no odometer"}.get(
        test.odometer_type, "no mileage")


def summarise_defects(defects: List[Dict[str, Any]]) -> str:
    counts = Counter(str(d.get("type") or "other").lower() for d in defects)
    return ", ".join(f"{count} {kind}" for kind, count in counts.items())


class _Writer:
    """Collects report lines."""

    def __init__(self, style: Style, width: int) -> None:
        self.style = style
        self.width = width
        self.lines: List[str] = []

    def add(self, line: str = "") -> None:
        self.lines.append(line)

    def heading(self, text: str) -> None:
        self.lines.append("")
        self.lines.append(self.style(text, "bold"))

    def row(self, label: str, value: Optional[str]) -> None:
        if value:
            self.lines.append(f"  {label:<14} {value}")

    def wrapped(self, text: str, indent: int, *styles: str) -> None:
        """Add word-wrapped text with a hanging indent of 2 spaces."""
        lines = textwrap.wrap(text, width=max(self.width - indent - 2, 30)) or [""]
        for index, line in enumerate(lines):
            pad = indent if index == 0 else indent + 2
            self.lines.append(" " * pad + self.style(line, *styles))

    def defect(self, defect: Dict[str, Any]) -> None:
        kind = str(defect.get("type") or "NOTE").upper()
        dangerous = _is_dangerous(defect)
        label = f"{kind} (DANGEROUS)" if dangerous and kind != "DANGEROUS" else kind
        label = f"{label:<12}"
        styles = ("red", "bold") if dangerous else DEFECT_STYLES.get(kind, ("dim",))
        text = " ".join(str(defect.get("text") or "(no description)").split())
        indent = 6 + len(label) + 1
        lines = textwrap.wrap(text, width=max(self.width - indent, 30)) or [""]
        self.lines.append(" " * 6 + self.style(label, *styles) + " " + lines[0])
        self.lines.extend(" " * indent + line for line in lines[1:])


def render_report(data: Dict[str, Any], style: Style, *, show_defects: bool = True,
                  today: Optional[date] = None, width: Optional[int] = None) -> str:
    """Build the text report for one vehicle."""
    today = today or date.today()
    if width is None:
        width = max(60, min(shutil.get_terminal_size((100, 24)).columns, 110))
    heavy = "═" if _can_encode("═") else "="
    light = "─" if _can_encode("─") else "-"

    raw_tests = [t for t in (data.get("motTests") or []) if isinstance(t, dict)]
    tests = sorted((MotTest.from_api(t) for t in raw_tests), key=_test_sort_key)  # oldest first
    changes, warnings, notes = analyse_mileage(tests)

    out = _Writer(style, width)
    reg = str(data.get("registration") or "").upper()
    name = " ".join(str(part) for part in (data.get("make"), data.get("model")) if part)

    out.add(style(heavy * width, "dim"))
    out.add(" " + style(reg or "UNKNOWN REGISTRATION", "bold") + (f"   {name}" if name else ""))
    out.add(style(heavy * width, "dim"))

    # Vehicle details --------------------------------------------------------
    first_used = parse_date(data.get("firstUsedDate"))
    registered = parse_date(data.get("registrationDate"))
    manufactured = parse_date(data.get("manufactureDate"))
    start = first_used or registered or manufactured

    out.heading("VEHICLE")
    out.row("Make", data.get("make"))
    out.row("Model", data.get("model"))
    out.row("Colour", data.get("primaryColour"))
    out.row("Fuel", data.get("fuelType"))
    out.row("Engine size", format_engine_size(data.get("engineSize")))
    if first_used:
        out.row("First used", fmt_date(first_used))
    if registered and registered != first_used:
        out.row("Registered", fmt_date(registered))
    if manufactured:
        out.row("Manufactured", fmt_date(manufactured))
    elif data.get("manufactureYear"):
        out.row("Manufactured", str(data["manufactureYear"]))
    if start:
        out.row("Age", describe_age(start, today))
    out.row("Open recall", format_recall(data.get("hasOutstandingRecall"), style))

    # MOT summary ------------------------------------------------------------
    out.heading("MOT")
    level, status_text = mot_status(data, tests, today)
    out.row("Status", style(status_text, *LEVEL_STYLES[level]))

    if tests:
        latest = tests[-1]
        out.row("Latest test", f"{fmt_date(latest.day)}  {format_result(latest.result, style)}")
        if latest.result == "FAILED" and any(_is_dangerous(d) for d in latest.defects):
            out.row("", style("The latest test found DANGEROUS defects.", "red", "bold"))

        readings = [t for t in tests if t.odometer is not None]
        reading = readings[-1] if readings else None
        if reading:
            out.row("Mileage", f"{fmt_reading(reading)} on {fmt_date(reading.day)}")
        average = average_miles_per_year(start, tests)
        if average and reading and reading.unit == "km":
            out.row("Average", f"about {round(average / KM_TO_MILES):,} km a year")
        elif average:
            out.row("Average", f"about {average:,} miles a year")

        passed = sum(1 for t in tests if t.result == "PASSED")
        failed = sum(1 for t in tests if t.result == "FAILED")
        out.row("Tests", f"{plural(len(tests), 'test')}: {passed} passed, {failed} failed")

        if warnings:
            out.row("Mileage check", style(
                f"WARNING - the mileage went down {plural(len(warnings), 'time')}", "red", "bold"))
            for warning in warnings:
                out.wrapped("! " + warning, 4, "red")
        elif len(readings) >= 2:
            out.row("Mileage check", style("OK - the mileage never goes down", "green"))
        for note in notes:
            out.wrapped("Note: " + note, 2, "yellow")

    # MOT history ------------------------------------------------------------
    if tests:
        out.heading("MOT HISTORY (newest first)")
    else:
        out.heading("MOT HISTORY")
        out.add("  No MOT tests on record yet.")

    for index in range(len(tests) - 1, -1, -1):
        test = tests[index]
        out.add(style(light * width, "dim"))
        mileage = format_test_mileage(test, changes[index])
        expiry = f"expires {fmt_date(test.expiry)}" if test.expiry else ""
        line = f"  {fmt_date(test.day):<11}  {format_result(test.result, style, pad=6)}  {mileage:<24}  {expiry}"
        out.add(line.rstrip())

        details = []
        if test.number:
            details.append(f"Test no. {test.number}")
        if test.source and test.source != "DVSA":
            details.append(f"Source: {test.source}")
        if test.location:
            details.append(f"At: {test.location}")
        if test.plate_at_test and normalise_registration(test.plate_at_test) != reg:
            details.append(f"Plate at test: {test.plate_at_test}")
        if details:
            out.add(" " * 15 + style("   ".join(details), "dim"))

        defects = sorted(test.defects, key=_defect_rank)
        if show_defects:
            for defect in defects:
                out.defect(defect)
        elif defects:
            out.add(" " * 15 + summarise_defects(defects))

    out.add(style(heavy * width, "dim"))
    return "\n".join(out.lines)


# =============================================================================
# Command line
# =============================================================================

def config_help(missing: List[str]) -> str:
    return textwrap.dedent(f"""\
        Missing settings: {", ".join(missing)}

        This tool needs DVSA MOT History API credentials.
          1. Register (free): {REGISTER_URL}
          2. Put the values from DVSA's email in a file called .env
             next to this script (or set them as environment variables):

             MOT_CLIENT_ID=your-client-id
             MOT_CLIENT_SECRET=your-client-secret
             MOT_API_KEY=your-api-key
             MOT_TOKEN_URL=https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token
        """)


def lookup(client: MotHistoryClient, text: str, args: argparse.Namespace,
           style: Style, err_style: Style) -> bool:
    """Look up one registration and print the result. Return True on success."""
    reg = normalise_registration(text)
    if reg is None:
        print(err_style(f"'{text.strip()}' is not a valid registration. "
                        "Use letters and numbers only (up to 8).", "red"), file=sys.stderr)
        return False

    try:
        data = client.vehicle_by_registration(reg)
    except VehicleNotFound:
        print(err_style(f"No MOT record found for {reg}.", "yellow", "bold"), file=sys.stderr)
        print("  Check the registration. The API covers vehicles registered in Great Britain "
              "and Northern Ireland.", file=sys.stderr)
        return False
    except MotApiError as exc:
        print(err_style(f"Error: {exc}", "red"), file=sys.stderr)
        if exc.request_id:
            print(f"  Request ID: {exc.request_id} (give this to DVSA if you ask for support)",
                  file=sys.stderr)
        return False

    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(render_report(data, style, show_defects=not args.no_defects))
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mot_check",
        description="Show the MOT history and details of a UK vehicle (DVSA MOT History API).",
        epilog="Without a registration, the tool asks for one. Settings come from environment "
               "variables or a .env file (see the top of this script).",
    )
    parser.add_argument("registrations", nargs="*", metavar="REG",
                        help="registration plate(s), for example AB12CDE or AB12 CDE. "
                             "Separate several plates with commas.")
    parser.add_argument("--json", action="store_true",
                        help="print the raw API response as JSON")
    parser.add_argument("--no-defects", action="store_true",
                        help="hide the defect and advisory text (show counts only)")
    parser.add_argument("--no-colour", "--no-color", dest="no_colour", action="store_true",
                        help="turn off colours")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:  # Never crash on characters that the console cannot show.
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass

    style = Style(not args.no_colour and not args.json and colours_supported(sys.stdout))
    err_style = Style(not args.no_colour and colours_supported(sys.stderr))

    try:
        config = load_config()
    except ConfigError as exc:
        print(config_help(exc.missing), file=sys.stderr)
        return 2

    client = MotHistoryClient(config)

    try:
        if args.registrations:
            plates = split_registrations(args.registrations)
            results = [lookup(client, reg, args, style, err_style) for reg in plates]
            return 0 if results and all(results) else 1

        print(style("MOT history check", "bold") + " - type a registration and press Enter. "
              "Press Enter on an empty line to quit.")
        while True:
            try:
                text = input("\nRegistration: ")
            except EOFError:
                print()
                break
            if text.strip().lower() in ("", "q", "quit", "exit"):
                break
            lookup(client, text, args, style, err_style)
        return 0
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())