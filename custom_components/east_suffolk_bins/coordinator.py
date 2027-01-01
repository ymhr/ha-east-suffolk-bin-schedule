"""DataUpdateCoordinator for East Suffolk Bins."""
from __future__ import annotations

import http.cookiejar
import json
import re
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DEFAULT_DAYS, DOMAIN, STALE_MAX_AGE, UPDATE_INTERVAL

_BASE = "https://my.eastsuffolk.gov.uk"
_APIBROKER = _BASE + "/apibroker/runLookup"
_IFRAME_URL = _BASE + "/fillform/?iframe_id=fillform-frame-1&db_id="
_CONTEXT_TOKEN_URL = _BASE + "/apibroker/issueContextToken"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ha-east-suffolk-bins)",
    "Content-Type": "application/json",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": _IFRAME_URL,
}


def _fetch_context_token(get, service_page: str, sid: str) -> str:
    """Swap the load ticket embedded in the form page for a lookup token.

    The council's apibroker rejects lookups without one (403
    missing_context_token).
    """
    values = {}
    for key in ("form_uri", "lookupLoadTicket"):
        match = re.search(rf'"{key}":("(?:[^"\\]|\\.)*")', service_page)
        if not match:
            raise RuntimeError(f"Council form page has no {key}")
        values[key] = json.loads(match.group(1))

    query = urllib.parse.urlencode({
        "ctxType": "form",
        "uri": values["form_uri"],
        "lookupLoadTicket": values["lookupLoadTicket"],
        "sid": sid,
    })
    payload = json.loads(get(f"{_CONTEXT_TOKEN_URL}?{query}"))
    token = payload.get("lookupContextToken") or (
        payload.get("data") or {}
    ).get("lookupContextToken")
    if not token:
        raise RuntimeError("Council did not issue a lookup context token")
    return token


def _fetch_raw(uprn: str, days: int) -> list[dict]:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def _get(url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": _HEADERS["User-Agent"]})
        with opener.open(req) as resp:
            return resp.read().decode("utf-8")

    service_page = _get(_BASE + "/service/Bin_collection_dates_finder")
    _get(_IFRAME_URL)

    sid = next((c.value for c in jar if c.name == "PHPSESSID"), "")
    context_token = _fetch_context_token(_get, service_page, sid)

    def _post(lookup_id: str, body: bytes, extra_params: str = "") -> dict:
        ts = int(datetime.now().timestamp() * 1000)
        url = (
            f"{_APIBROKER}?id={lookup_id}&repeat_against=&noRetry=false"
            f"&getOnlyTokens=undefined&log_id=&app_name=AF-Renderer::Self"
            f"&_={ts}&sid={sid}{extra_params}"
            f"&lookupContextToken={urllib.parse.quote(context_token, safe='')}"
        )
        req = urllib.request.Request(url, data=body, headers=_HEADERS)
        with opener.open(req) as resp:
            raw = resp.read().decode("utf-8")
        return json.JSONDecoder(strict=False).decode(raw)

    auth_payload = _post("59e73f8bd860c", b"{}", extra_params="&noRetry=true")
    auth_token = (
        auth_payload
        .get("integration", {})
        .get("transformed", {})
        .get("rows_data", {})
        .get("0", {})
        .get("AuthenticateResponse", "")
    )
    if not auth_token:
        raise RuntimeError("Empty Bartec auth token — session may not have initialised")

    today = date.today()
    end = today + timedelta(days=days)
    body = json.dumps({
        "formValues": {
            "Details": {
                "AuthenticateResponse": {"value": auth_token},
                "finalUPRN":            {"value": uprn},
                "minimum_date":         {"value": today.strftime("%Y-%m-%dT00:00:00")},
                "maximum_date":         {"value": end.strftime("%Y-%m-%dT00:00:00")},
            }
        }
    }).encode()

    bins_payload = _post("68f900a32e7a4", body)
    rows_data = (
        bins_payload
        .get("integration", {})
        .get("transformed", {})
        .get("rows_data", {})
    )

    if not rows_data:
        return []

    return [rows_data[k] for k in sorted(rows_data, key=lambda x: int(x))]


def _parse_date(iso_datetime: str) -> date | None:
    try:
        return datetime.strptime(iso_datetime[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _parse_rows(raw_rows: list[dict], days: int) -> list[dict]:
    today = date.today()
    cutoff = today + timedelta(days=days)
    result = []

    for row in raw_rows:
        d = _parse_date(row.get("CollectionDate", ""))
        if d is None or d < today or d > cutoff:
            continue

        descriptive = row.get("CollectionTypeDescriptive", "").strip()

        if " - " in descriptive:
            parts = descriptive.split(" - ", 1)
            label_part = parts[0].strip()
            container = parts[1].strip()
        else:
            label_part = descriptive
            container = ""

        words = label_part.split()
        if words:
            first = words[0]
            if any(ord(c) > 127 for c in first):
                emoji = first
                bin_type = " ".join(words[1:])
            else:
                emoji = "🗑️"
                bin_type = label_part
        else:
            emoji = "🗑️"
            bin_type = descriptive

        result.append({
            "date": d.isoformat(),
            "date_label": d.strftime("%a %d/%m/%Y"),
            "bin_type": bin_type,
            "container": container,
            "emoji": emoji,
            "label": f"{emoji} {bin_type}",
        })

    return sorted(result, key=lambda x: x["date"])


class BinCollectionCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, uprn: str) -> None:
        super().__init__(
            hass,
            logger=__import__("logging").getLogger(__name__),
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.uprn = uprn
        self.collections: list[dict] = []
        self.today: str = ""
        self.tomorrow: str = ""
        self.error: str | None = None
        # When the council API last answered successfully. Survives failed
        # fetches (but not an HA restart) so we can keep serving known dates.
        self.last_success: datetime | None = None

    def _should_serve_stale(self) -> bool:
        """Decide whether to keep showing cached collections after a failed fetch.

        Called only when a fetch has just failed. Returning True keeps the
        sensors available with the last good data (and `error` set); returning
        False makes them go `unavailable`, which silences the reminder.

        Available state:
          self.last_success  - datetime of the last good fetch, or None
          self.collections   - cached rows from that fetch (date strings, ISO)
          date.today()       - for comparing against the cached rows
        """
        if self.last_success is None:
            # Nothing has been fetched since startup: no cache to fall back on.
            return False
        if datetime.now() - self.last_success > STALE_MAX_AGE:
            # Too old: schedules (e.g. Christmas changes) may have moved.
            return False
        # Only worth serving if the cache still says something about the future.
        today = date.today().isoformat()
        return any(c["date"] >= today for c in self.collections)

    async def _async_update_data(self) -> dict:
        today = date.today()
        self.today = today.isoformat()
        self.tomorrow = (today + timedelta(days=1)).isoformat()
        try:
            raw = await self.hass.async_add_executor_job(
                _fetch_raw, self.uprn, DEFAULT_DAYS
            )
            self.collections = _parse_rows(raw, DEFAULT_DAYS)
            self.error = None
            self.last_success = datetime.now()
        except Exception as exc:
            self.error = str(exc)
            if not self._should_serve_stale():
                self.collections = []
                raise UpdateFailed(str(exc)) from exc
            self.logger.warning(
                "Council fetch failed (%s); serving collections cached at %s",
                exc,
                self.last_success,
            )
            # Drop rows that have passed since the cache was filled.
            self.collections = [c for c in self.collections if c["date"] >= self.today]

        return {
            "collections": self.collections,
            "today": self.today,
            "tomorrow": self.tomorrow,
            "error": self.error,
            "last_success": self.last_success.isoformat() if self.last_success else None,
        }
