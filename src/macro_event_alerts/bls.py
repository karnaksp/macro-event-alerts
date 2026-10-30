"""Official BLS ECI API and explicitly verified release-calendar entries."""
from __future__ import annotations

from calendar import monthrange
from datetime import datetime, timezone
from decimal import Decimal
import re
from uuid import uuid4

from .domain import decimal_text, instant, sha256, utc
from .providers import FetchBatch, _request_json

SERIES_ID = "CIS1010000000000Q"
API_URL = "https://data.bls.gov/publicAPI/v2/timeseries/data/" + SERIES_ID
SCHEDULE_URL = "https://www.bls.gov/schedule/news_release/eci.htm"


def _quarter(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{4})-Q([1-4])", value) if isinstance(value, str) else None
    if not match:
        raise ValueError("invalid_eci_period")
    return int(match[1]), int(match[2])


def _period_end(period: str):
    year, quarter = _quarter(period)
    month = quarter * 3
    return datetime(year, month, monthrange(year, month)[1]).date()


def _schedule(settings: dict) -> dict[str, tuple[datetime, dict]]:
    rows = settings.get("options", {}).get("schedule", [])
    if not isinstance(rows, list):
        raise ValueError("invalid_eci_schedule")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"reference_period", "scheduled_at"}:
            raise ValueError("invalid_eci_schedule_row")
        period = row["reference_period"]
        _quarter(period)
        if not isinstance(row["scheduled_at"], str):
            raise ValueError("invalid_eci_schedule_clock")
        at = instant(row["scheduled_at"]).astimezone(timezone.utc)
        if period in result or at.date() < _period_end(period):
            raise ValueError("invalid_eci_schedule_period")
        result[period] = at, row
    return result


def _rows(data: dict, now: datetime) -> dict[str, dict]:
    if not isinstance(data, dict) or data.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError("bls_api_unsuccessful")
    results = data.get("Results")
    # Current API uses an object; its published signature also shows a list.
    if isinstance(results, list) and len(results) == 1:
        results = results[0]
    series = results.get("series") if isinstance(results, dict) else None
    if not isinstance(series, list) or len(series) != 1 or not isinstance(series[0], dict):
        raise ValueError("missing_or_ambiguous_bls_series")
    if series[0].get("seriesID") != SERIES_ID:
        raise ValueError("wrong_bls_series")
    rows = series[0].get("data")
    if not isinstance(rows, list) or not rows:
        raise ValueError("missing_bls_data")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid_bls_row")
        year, quarter, value = row.get("year"), row.get("period"), row.get("value")
        if (not isinstance(year, str) or not re.fullmatch(r"\d{4}", year)
                or not isinstance(quarter, str) or not re.fullmatch(r"Q0[1-4]", quarter)
                or not isinstance(value, str) or not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.\d+)?", value)):
            raise ValueError("invalid_bls_row")
        period = year + "-Q" + quarter[-1]
        if period in result or _period_end(period) > now.date():
            raise ValueError("duplicate_or_future_bls_period")
        result[period] = row
    return result


def _envelope(provider_id: str, raw: dict, *, now: datetime, period: str,
              scheduled: datetime | None, actual: str | None,
              previous: str | None = None, previous_period: str | None = None) -> dict:
    release_key = "bls:eci:" + period
    observation = {
        "schema_version": "1.0", "observation_id": str(uuid4()), "observed_at": utc(now),
        "source": {"provider_id": provider_id, "source_record_id": release_key,
                   "source_revision": None, "source_url": raw["source_url"],
                   "source_updated_at": None, "declared_delay_seconds": None},
        "raw_sha256": sha256(raw), "is_backfill": False,
        "subject": {"kind": "macro", "country": "US", "currency": "USD", "series_id": "US.ECI.QOQ",
                    "label": "Employment Cost Index q/q", "release_key": release_key, "reference_period": period,
                    "frequency": "quarterly", "adjustment": "seasonally_adjusted", "unit": "percent",
                    "scale": "units", "transformation": "reported"},
        "values": {"publication_status": "published" if actual is not None else "scheduled",
                   "scheduled_at": utc(scheduled) if scheduled else None, "published_at": None,
                   "actual": actual, "forecast": None, "previous": previous,
                   "previous_reference_period": previous_period, "forecast_origin": "unknown"},
    }
    return {"raw": raw, "observation": observation}


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None) -> FetchBatch:
    """One API request, no implicit retries; missing quarters remain scheduled.

    ``options.schedule`` contains dates explicitly checked against the official
    calendar. Reference periods come from API quarters, not publication dates.
    The API has no publication/update timestamp and no forecast field.
    """
    if now.tzinfo is None:
        raise ValueError("provider clock requires timezone")
    now = now.astimezone(timezone.utc)
    try:
        schedule = _schedule(settings)
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid_eci_schedule") from None
    try:
        data, _, status = _request_json(API_URL, headers={"Cache-Control": "no-cache"})
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError("bls_fetch_failed") from None
    try:
        if status != 200:
            raise ValueError("unexpected_bls_http_status")
        rows = _rows(data, now)
        latest = max(rows)
        year, quarter = _quarter(latest)
        prior_period = f"{year}-Q{quarter - 1}" if quarter > 1 else f"{year - 1}-Q4"
        prior = rows.get(prior_period)
        at = schedule.get(latest, (None, None))[0]
        published = at is None or now >= at
        raw = {"source_url": API_URL, "series_id": SERIES_ID, "row": rows[latest],
               "previous_row": prior, "calendar_entry": schedule.get(latest, (None, None))[1],
               "calendar_source_url": SCHEDULE_URL}
        current = _envelope(provider_id, raw, now=now, period=latest, scheduled=at,
            actual=decimal_text(Decimal(rows[latest]["value"])) if published else None,
            previous=decimal_text(Decimal(prior["value"])) if prior else None,
            previous_period=prior_period if prior else None)
        envelopes = [current]
        for period, (scheduled, row) in sorted(schedule.items()):
            if period <= latest:
                continue
            raw = {"source_url": SCHEDULE_URL, "series_id": SERIES_ID,
                   "calendar_entry": row, "calendar_origin": "verified_configuration"}
            envelopes.append(_envelope(provider_id, raw, now=now, period=period, scheduled=scheduled, actual=None))
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("bls_data_invalid") from None
    return FetchBatch(envelopes)
