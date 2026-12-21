"""Official BLS series, explicit release calendars and documented transformations."""
from __future__ import annotations

from calendar import monthrange
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import re
from uuid import uuid4

from .domain import decimal_text, instant, sha256, utc
from .providers import FetchBatch, _request_json

SERIES_ID = "CIS1010000000000Q"
API_URL = "https://data.bls.gov/publicAPI/v2/timeseries/data/" + SERIES_ID
SCHEDULE_URL = "https://www.bls.gov/schedule/news_release/eci.htm"
BATCH_API_URL = "https://data.bls.gov/publicAPI/v2/timeseries/data/"

# Canonical series -> (BLS series, label, adjustment, transformation, calendar).
# CPI-U U.S. city average, and PPI final demand. PPI core excludes food/energy;
# FD49116 also excludes trade services and is a different measure.
# https://www.bls.gov/ppi/fd-id/ppi-final-demand-intermediate-demand-aggregation-indexes-by-title-and-series-id.htm
# https://www.bls.gov/cpi/factsheets/calculating-percent-changes.htm
MACRO_SERIES = {
    "US.ECI.QOQ": (SERIES_ID, "Employment Cost Index q/q", "seasonally_adjusted", "reported", "eci"),
    "US.CPI.HEADLINE.MOM": ("CUSR0000SA0", "CPI all items m/m", "seasonally_adjusted", "index_to_mom", "cpi"),
    "US.CPI.HEADLINE.YOY": ("CUUR0000SA0", "CPI all items y/y", "not_adjusted", "index_to_yoy", "cpi"),
    "US.CPI.CORE.MOM": ("CUSR0000SA0L1E", "CPI less food and energy m/m", "seasonally_adjusted", "index_to_mom", "cpi"),
    "US.CPI.CORE.YOY": ("CUUR0000SA0L1E", "CPI less food and energy y/y", "not_adjusted", "index_to_yoy", "cpi"),
    "US.PPI.HEADLINE.MOM": ("WPSFD4", "PPI final demand m/m", "seasonally_adjusted", "index_to_mom", "ppi"),
    "US.PPI.HEADLINE.YOY": ("WPUFD4", "PPI final demand y/y", "not_adjusted", "index_to_yoy", "ppi"),
    "US.PPI.CORE.MOM": ("WPSFD49104", "PPI final demand less foods and energy m/m", "seasonally_adjusted", "index_to_mom", "ppi"),
    "US.PPI.CORE.YOY": ("WPUFD49104", "PPI final demand less foods and energy y/y", "not_adjusted", "index_to_yoy", "ppi"),
    "US.NFP.CHANGE": ("CES0000000001", "Total nonfarm payroll employment monthly change", "seasonally_adjusted", "level_to_change", "empsit"),
    "US.UNEMPLOYMENT.RATE": ("LNS14000000", "Unemployment rate, age 16 and over", "seasonally_adjusted", "reported", "empsit"),
    "US.AHE.MOM": ("CES0500000003", "Average hourly earnings, total private m/m", "seasonally_adjusted", "index_to_mom", "empsit"),
    "US.AHE.YOY": ("CES0500000003", "Average hourly earnings, total private y/y", "seasonally_adjusted", "index_to_yoy", "empsit"),
    "US.LFPR.RATE": ("LNS11300000", "Labor force participation rate", "seasonally_adjusted", "reported", "empsit"),
    "US.JOLTS.JOB_OPENINGS": ("JTS000000000000000JOL", "JOLTS job openings, total nonfarm", "seasonally_adjusted", "reported", "jolts"),
}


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
    if settings.get("adapter") == "bls_macro":
        return _fetch_macro(provider_id, settings, now=now)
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


def _month(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", value) if isinstance(value, str) else None
    if not match:
        raise ValueError("invalid_bls_month")
    return int(match[1]), int(match[2])


def _month_before(period: str, months: int = 1) -> str:
    year, month = _month(period)
    offset = year * 12 + month - 1 - months
    return f"{offset // 12:04d}-{offset % 12 + 1:02d}"


def _macro_schedule(settings: dict) -> tuple[list[str], dict]:
    options = settings.get("options", {})
    if not isinstance(options, dict):
        raise ValueError("invalid_bls_options")
    selected, rows = options.get("series"), options.get("schedule", [])
    if (not isinstance(selected, list) or not selected
            or any(not isinstance(item, str) or item not in MACRO_SERIES for item in selected)
            or len(set(selected)) != len(selected) or not isinstance(rows, list)):
        raise ValueError("invalid_bls_series")
    schedule = {item: {} for item in selected}
    for row in rows:
        if (not isinstance(row, dict) or set(row) not in (
                {"reference_period", "scheduled_at"},
                {"series_ids", "reference_period", "scheduled_at"})):
            raise ValueError("invalid_bls_schedule_row")
        # Legacy ECI entries survive switching the same provider to batch mode.
        ids = row.get("series_ids", ["US.ECI.QOQ"])
        if (not isinstance(ids, list) or not ids
                or any(not isinstance(item, str) or item not in selected for item in ids)
                or len(set(ids)) != len(ids) or not isinstance(row["scheduled_at"], str)):
            raise ValueError("invalid_bls_schedule_series")
        at = instant(row["scheduled_at"]).astimezone(timezone.utc)
        period = row["reference_period"]
        for metric in ids:
            if metric == "US.ECI.QOQ":
                end = _period_end(period)
            else:
                year, month = _month(period)
                end = datetime(year, month, monthrange(year, month)[1]).date()
            if at.date() < end or period in schedule[metric]:
                raise ValueError("invalid_bls_schedule_period")
            schedule[metric][period] = at, row
    return selected, schedule


def _monthly_rows(rows: list, now: datetime) -> dict[str, dict]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("missing_bls_data")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid_bls_row")
        year, month, value = row.get("year"), row.get("period"), row.get("value")
        if (not isinstance(year, str) or not re.fullmatch(r"\d{4}", year)
                or not isinstance(month, str) or not re.fullmatch(r"M(?:0[1-9]|1[0-3])", month)):
            raise ValueError("invalid_bls_row")
        # M13 is an annual average, never a monthly release or a change base.
        if month == "M13":
            continue
        period = year + "-" + month[1:]
        yy, mm = _month(period)
        if period in result or datetime(yy, mm, monthrange(yy, mm)[1]).date() > now.date():
            raise ValueError("duplicate_or_future_bls_period")
        numeric = isinstance(value, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.\d+)?", value)
        # BLS explicitly marks unavailable 2025-10 CPI/CPS observations. Keep
        # the gap and its footnotes, rather than dropping it and bridging it.
        notes = row.get("footnotes", [])
        unavailable = value == "-" and isinstance(notes, list) and any(
            isinstance(note, dict) and isinstance(note.get("text"), str)
            and note["text"].lower().startswith("data unavailable")
            for note in notes)
        if not numeric and not unavailable:
            raise ValueError("invalid_bls_value")
        if numeric and Decimal(value) < 0:
            raise ValueError("negative_bls_level")
        result[period] = row
    if not result:
        raise ValueError("missing_bls_months")
    return result


def _macro_rows(data: dict, requested: list[str], now: datetime) -> dict:
    if not isinstance(data, dict) or data.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError("bls_api_unsuccessful")
    results = data.get("Results")
    if isinstance(results, list) and len(results) == 1:
        results = results[0]
    series = results.get("series") if isinstance(results, dict) else None
    if not isinstance(series, list) or len(series) != len(requested):
        raise ValueError("missing_or_ambiguous_bls_series")
    parsed = {}
    for source in series:
        if (not isinstance(source, dict) or source.get("seriesID") not in requested
                or source["seriesID"] in parsed):
            raise ValueError("wrong_or_duplicate_bls_series")
        source_id = source["seriesID"]
        if source_id == SERIES_ID:
            parsed[source_id] = _rows({"status": "REQUEST_SUCCEEDED", "Results": {"series": [source]}}, now)
        else:
            parsed[source_id] = _monthly_rows(source.get("data"), now)
    return parsed


def _metric_value(metric: str, rows: dict, period: str) -> tuple[str | None, list[dict]]:
    transform = MACRO_SERIES[metric][3]
    row = rows.get(period)
    inputs = [row] if row else []
    if not row or row["value"] == "-":
        return None, inputs
    current = Decimal(row["value"])
    if transform == "reported":
        if metric == "US.JOLTS.JOB_OPENINGS":
            # JTS000000000000000JOL is reported in thousands of job openings.
            return decimal_text(current * 1000), inputs
        return decimal_text(current), inputs
    base_period = _month_before(period, 12 if transform == "index_to_yoy" else 1)
    base = rows.get(base_period)
    if base:
        inputs.append(base)
    if not base or base["value"] == "-":
        return None, inputs
    earlier = Decimal(base["value"])
    if transform == "level_to_change":
        # CES0000000001 is a level in thousands of employees. Canonical NFP
        # observations use persons, so retain the exact difference x 1000.
        return decimal_text((current - earlier) * 1000), inputs
    if earlier <= 0 or current <= 0:
        raise ValueError("invalid_bls_index_base")
    change = ((current - earlier) / earlier * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return decimal_text(change), inputs


def _macro_envelope(provider_id: str, metric: str, raw: dict, *, now: datetime,
                    period: str, scheduled: datetime | None, actual: str | None,
                    previous: str | None = None, previous_period: str | None = None) -> dict:
    envelope = _envelope(provider_id, raw, now=now, period=period, scheduled=scheduled,
                         actual=actual, previous=previous, previous_period=previous_period)
    source_id, label, adjustment, transformation, _ = MACRO_SERIES[metric]
    observation = envelope["observation"]
    release_key = "bls:eci:" + period if metric == "US.ECI.QOQ" else f"bls:{metric}:{period}"
    observation["source"]["source_record_id"] = release_key
    observation["subject"].update(series_id=metric, label=label, release_key=release_key,
        frequency="quarterly" if source_id == SERIES_ID else "monthly", adjustment=adjustment,
        transformation=transformation, unit="persons" if metric in {"US.NFP.CHANGE", "US.JOLTS.JOB_OPENINGS"} else "percent")
    return envelope


def _fetch_macro(provider_id: str, settings: dict, *, now: datetime) -> FetchBatch:
    """A single unregistered batch request shares one budget across all series.

    API-derived percent changes use the published indexes, one decimal place,
    with half-up rounding. They are identified as derived, not BLS-reported
    percent changes; missing denominator periods produce no actual.
    """
    try:
        selected, schedules = _macro_schedule(settings)
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid_bls_macro_settings") from None
    requested = list(dict.fromkeys(MACRO_SERIES[metric][0] for metric in selected))
    body = {"seriesid": requested, "startyear": str(now.year - 2), "endyear": str(now.year)}
    try:
        data, _, status = _request_json(BATCH_API_URL, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Cache-Control": "no-cache"})
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError("bls_fetch_failed") from None
    try:
        if status != 200:
            raise ValueError("unexpected_bls_http_status")
        sources = _macro_rows(data, requested, now)
        envelopes = []
        for metric in selected:
            source_id, _, _, transformation, calendar = MACRO_SERIES[metric]
            rows, schedule = sources[source_id], schedules[metric]
            latest = max(rows)
            if metric == "US.ECI.QOQ":
                year, quarter = _quarter(latest)
                prior_period = f"{year}-Q{quarter - 1}" if quarter > 1 else f"{year - 1}-Q4"
            else:
                prior_period = _month_before(latest)
            value, inputs = _metric_value(metric, rows, latest)
            previous, previous_inputs = _metric_value(metric, rows, prior_period)
            at, entry = schedule.get(latest, (None, None))
            calendar_url = f"https://www.bls.gov/schedule/news_release/{calendar}.htm"
            raw = {"source_url": BATCH_API_URL + source_id, "request_url": BATCH_API_URL,
                   "series_id": source_id, "input_rows": inputs, "previous_input_rows": previous_inputs,
                   "transformation": transformation, "calendar_entry": entry,
                   "calendar_source_url": calendar_url}
            if transformation in {"index_to_mom", "index_to_yoy"}:
                raw["calculation"] = {"formula": "(current-base)/base*100", "decimal_places": 1,
                                      "rounding": "ROUND_HALF_UP", "base_months": 12 if transformation == "index_to_yoy" else 1}
            elif transformation == "level_to_change":
                raw["calculation"] = {"formula": "(current-base)*1000", "source_unit": "thousands of employees",
                                      "result_unit": "persons", "base_months": 1}
            elif metric == "US.JOLTS.JOB_OPENINGS":
                raw["calculation"] = {"formula": "current*1000", "source_unit": "thousands of job openings",
                                      "result_unit": "persons"}
            envelopes.append(_macro_envelope(provider_id, metric, raw, now=now, period=latest,
                scheduled=at, actual=value if at is None or now >= at else None,
                previous=previous, previous_period=prior_period if previous is not None else None))
            for period, (scheduled, row) in sorted(schedule.items()):
                if period <= latest:
                    continue
                raw = {"source_url": calendar_url, "series_id": source_id, "calendar_entry": row,
                       "calendar_origin": "verified_configuration", "transformation": transformation}
                envelopes.append(_macro_envelope(provider_id, metric, raw, now=now, period=period,
                                                 scheduled=scheduled, actual=None))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise RuntimeError("bls_data_invalid") from None
    return FetchBatch(envelopes)
