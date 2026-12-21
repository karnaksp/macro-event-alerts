"""Small shared helpers for public US agency release adapters."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html.parser import HTMLParser
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from .domain import decimal_text, instant, sha256, utc

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MONTHS = {name: index for index, name in enumerate((
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December"), 1)}


def space(value: str) -> str:
    return " ".join(value.split())


class Page(HTMLParser):
    """Visible paragraphs/headings, simple release tables and anchor links."""
    def __init__(self, document: str):
        super().__init__(convert_charrefs=True)
        self.paragraphs, self.headings, self.tables, self.links, self.visible = [], [], [], [], []
        self._ignored = 0
        self._paragraph = self._heading = self._table = self._row = self._cell = self._link = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self._ignored += 1
        if self._ignored:
            return
        if tag == "p":
            self._paragraph = []
        elif tag in {"h1", "h2", "h3"}:
            self._heading = []
        elif tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []
        elif tag == "a":
            self._link = (dict(attrs).get("href", ""), [])

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self._ignored:
            self._ignored -= 1
            return
        if self._ignored:
            return
        if tag == "p" and self._paragraph is not None:
            self.paragraphs.append(space(" ".join(self._paragraph)))
            self._paragraph = None
        elif tag in {"h1", "h2", "h3"} and self._heading is not None:
            self.headings.append(space(" ".join(self._heading)))
            self._heading = None
        elif tag in {"td", "th"} and self._cell is not None:
            self._row.append(space(" ".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None
        elif tag == "a" and self._link is not None:
            self.links.append((self._link[0], space(" ".join(self._link[1]))))
            self._link = None

    def handle_data(self, value):
        if self._ignored:
            return
        self.visible.append(value)
        for container in (self._paragraph, self._heading, self._cell):
            if container is not None:
                container.append(value)
        if self._link is not None:
            self._link[1].append(value)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_text(url: str, *, data: bytes | None = None) -> str:
    headers = {"User-Agent": "macro-event-alerts/0.2", "Cache-Control": "no-cache"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        with build_opener(_NoRedirect()).open(Request(url, data=data, headers=headers), timeout=20) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("response_limit")
        return body.decode("utf-8-sig")
    except HTTPError as exc:
        raise RuntimeError(f"official_us_http_{exc.code}") from None
    except (URLError, OSError, ValueError):
        raise RuntimeError("official_us_request_failed") from None


def number(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value):
        raise ValueError("invalid_number")
    return decimal_text(Decimal(value))


def clock(date_text: str, hour: str, minute: str, meridiem: str, zone: str) -> datetime:
    match = re.fullmatch(r"([A-Z][a-z]+) (\d{1,2}), (\d{4})", date_text)
    if not match or zone not in {"EST", "EDT"}:
        raise ValueError("invalid_release_clock")
    h = int(hour)
    if not 1 <= h <= 12 or not 0 <= int(minute) <= 59:
        raise ValueError("invalid_release_clock")
    h = h % 12 + (12 if meridiem == "p.m." else 0)
    return datetime(int(match[3]), MONTHS[match[1]], int(match[2]), h, int(minute),
                    tzinfo=timezone(timedelta(hours=-5 if zone == "EST" else -4))).astimezone(timezone.utc)


def envelope(provider_id: str, raw: dict, *, now: datetime, series_id: str, label: str,
             period: str, frequency: str, actual: str | None, previous: str | None = None,
             previous_period: str | None = None, scheduled: datetime | None = None,
             adjustment: str = "seasonally_adjusted", unit: str = "percent",
             transformation: str = "reported", country: str = "US", currency: str = "USD") -> dict:
    key = series_id + ":" + period
    observation = {
        "schema_version": "1.0", "observation_id": str(uuid4()), "observed_at": utc(now),
        "source": {"provider_id": provider_id, "source_record_id": key, "source_revision": None,
                   "source_url": raw["source_url"], "source_updated_at": None,
                   "declared_delay_seconds": None},
        "raw_sha256": sha256(raw), "is_backfill": False,
        "subject": {"kind": "macro", "country": country, "currency": currency, "series_id": series_id,
                    "label": label, "release_key": key, "reference_period": period,
                    "frequency": frequency, "adjustment": adjustment, "unit": unit,
                    "scale": "units", "transformation": transformation},
        "values": {"publication_status": "published" if actual is not None else "scheduled",
                   "scheduled_at": utc(scheduled) if scheduled else None, "published_at": None,
                   "actual": actual, "forecast": None, "previous": previous,
                   "previous_reference_period": previous_period, "forecast_origin": "unknown"},
    }
    return {"raw": raw, "observation": observation}


def scheduled_envelopes(provider_id: str, settings: dict, *, now: datetime,
                        definitions: dict, source_url: str, existing: list[dict],
                        country: str = "US", currency: str = "USD") -> list[dict]:
    """Explicitly verified operator calendar; never extrapolate future dates.

    Published reference periods stay published even when a later estimate of
    the same GDP quarter is scheduled. That update is a revision, not a release.
    """
    rows = settings.get("options", {}).get("schedule", [])
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("invalid_official_schedule")
    keys = set()
    existing_keys = {(e["observation"]["subject"]["series_id"], e["observation"]["subject"]["reference_period"])
                     for e in existing}
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"series_ids", "reference_period", "scheduled_at"}:
            raise ValueError("invalid_official_schedule_row")
        series_ids, period = row["series_ids"], row["reference_period"]
        if (not isinstance(series_ids, list) or not series_ids or len(series_ids) > len(definitions)
                or not isinstance(period, str) or not isinstance(row["scheduled_at"], str)):
            raise ValueError("invalid_official_schedule_row")
        at = instant(row["scheduled_at"]).astimezone(timezone.utc)
        for series_id in series_ids:
            if not isinstance(series_id, str) or series_id not in definitions:
                raise ValueError("unknown_official_schedule_series")
            label, frequency, adjustment, unit, transformation = definitions[series_id]
            pattern = {"monthly": r"(\d{4})-(0[1-9]|1[0-2])", "quarterly": r"(\d{4})-Q([1-4])",
                       "meeting": r"(\d{4})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])"}[frequency]
            match = re.fullmatch(pattern, period)
            if not match:
                raise ValueError("invalid_official_schedule_period")
            if frequency == "quarterly":
                year, quarter = int(match[1]), int(match[2])
                start = datetime(year + (quarter == 4), quarter * 3 % 12 + 1, 1, tzinfo=timezone.utc)
            elif frequency == "monthly":
                start = datetime(int(match[1]), int(match[2]), 1, tzinfo=timezone.utc)
            else:
                start = datetime.fromisoformat(period).replace(tzinfo=timezone.utc)
                if start.date() != at.date():
                    raise ValueError("invalid_official_schedule_meeting")
            key = (series_id, period)
            if at < start or key in keys:
                raise ValueError("invalid_or_duplicate_official_schedule")
            keys.add(key)
            if at <= now or key in existing_keys:
                continue
            result.append(envelope(provider_id, {"source_url": source_url, "calendar_entry": row,
                "calendar_origin": "verified_configuration"}, now=now, series_id=series_id, label=label,
                period=period, frequency=frequency, actual=None, scheduled=at,
                adjustment=adjustment, unit=unit, transformation=transformation,
                country=country, currency=currency))
    return result


def _adapter(settings: dict):
    # Lazy imports keep shared helpers free of provider import cycles.
    from . import bea, dol, fed
    adapters = {"bea": bea, "fed": fed, "dol_claims": dol}
    name = settings.get("adapter")
    if name not in adapters:
        raise ValueError("unknown_official_us_adapter")
    return adapters[name]


def request_count(settings: dict) -> int:
    """Maximum HTTP calls in one fetch, reserved by the worker before I/O."""
    return _adapter(settings).request_count(settings)


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None):
    return _adapter(settings).fetch(provider_id, settings, now=now, checkpoint=checkpoint)
