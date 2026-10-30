"""Official Eurostat JSON-stat series, with explicit verified release clocks.

EA21 is the euro area composition from 2026. HICP uses the ECOICOP2 dataset,
not the archived pre-2026 datasets. No publication clock or forecast is inferred
from a dataset update timestamp. API availability is not a timeliness SLA.
"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import math
import re
from urllib.parse import urlencode
from uuid import uuid4

from .domain import decimal_text, instant, sha256, utc
from .providers import FetchBatch, _request_json

API_ROOT = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/"
SCHEDULE_URL = "https://ec.europa.eu/eurostat/news/euro-indicators/release-calendar"
GEO = "EA21"


@dataclass(frozen=True)
class Series:
    dataset: str
    dimensions: dict[str, str]
    label: str
    frequency: str = "monthly"
    adjustment: str = "seasonally_adjusted"


def _hicp(category: str, unit: str, label: str) -> Series:
    return Series("prc_hicp_minr", {"freq": "M", "unit": unit, "coicop18": category},
                  label, adjustment="not_adjusted")


SERIES = {
    "EA.HICP.HEADLINE.MOM": _hicp("TOTAL", "RCH_M", "Euro area HICP m/m"),
    "EA.HICP.HEADLINE.YOY": _hicp("TOTAL", "RCH_A", "Euro area HICP y/y"),
    "EA.HICP.CORE.MOM": _hicp("TOT_X_NRG_FOOD", "RCH_M", "Euro area HICP excluding energy, food, alcohol and tobacco m/m"),
    "EA.HICP.CORE.YOY": _hicp("TOT_X_NRG_FOOD", "RCH_A", "Euro area HICP excluding energy, food, alcohol and tobacco y/y"),
    "EA.GDP.QOQ": Series("namq_10_gdp", {"freq": "Q", "unit": "CLV_PCH_PRE", "s_adj": "SCA", "na_item": "B1GQ"},
                         "Euro area GDP q/q", frequency="quarterly"),
    "EA.GDP.YOY": Series("namq_10_gdp", {"freq": "Q", "unit": "CLV_PCH_SM", "s_adj": "SCA", "na_item": "B1GQ"},
                         "Euro area GDP y/y", frequency="quarterly"),
    "EA.UNEMPLOYMENT.RATE": Series("une_rt_m", {"freq": "M", "s_adj": "SA", "age": "TOTAL", "unit": "PC_ACT", "sex": "T"},
                                   "Euro area unemployment rate"),
    "EA.RETAIL.HEADLINE.MOM": Series("sts_trtu_m", {"freq": "M", "indic_bt": "VOL_SLS", "nace_r2": "G47", "s_adj": "SCA", "unit": "PCH_PRE"},
                                     "Euro area retail trade volume m/m"),
    "EA.INDUSTRIAL.PRODUCTION.MOM": Series("sts_inpr_m", {"freq": "M", "indic_bt": "PRD", "nace_r2": "B-D", "s_adj": "SCA", "unit": "PCH_PRE"},
                                           "Euro area industrial production m/m"),
}


def _selected(settings: dict) -> list[str]:
    selected = settings.get("options", {}).get("series_ids", list(SERIES))
    if (not isinstance(selected, list) or not selected or len(selected) != len(set(selected))
            or any(not isinstance(item, str) or item not in SERIES for item in selected)):
        raise ValueError("invalid_eurostat_series")
    return selected


def request_count(settings: dict) -> int:
    """Maximum requests per fetch: one per selected dataset, at most five."""
    return len({SERIES[item].dataset for item in _selected(settings)})


def _period_bounds(period: str, frequency: str):
    if not isinstance(period, str):
        raise ValueError("invalid_eurostat_period")
    pattern = r"(\d{4})-Q([1-4])" if frequency == "quarterly" else r"(\d{4})-(0[1-9]|1[0-2])"
    match = re.fullmatch(pattern, period)
    if not match:
        raise ValueError("invalid_eurostat_period")
    year, number = map(int, match.groups())
    first = number * 3 - 2 if frequency == "quarterly" else number
    last = number * 3 if frequency == "quarterly" else number
    return (datetime(year, first, 1).date(),
            datetime(year, last, monthrange(year, last)[1]).date())


def _previous(period: str, frequency: str) -> str:
    year, number = int(period[:4]), int(period[-1:] if frequency == "quarterly" else period[-2:])
    if frequency == "quarterly":
        return f"{year}-Q{number - 1}" if number > 1 else f"{year - 1}-Q4"
    return f"{year}-{number - 1:02}" if number > 1 else f"{year - 1}-12"


def _schedule(settings: dict) -> dict[tuple[str, str], tuple[datetime, dict]]:
    rows = settings.get("options", {}).get("schedule", [])
    if not isinstance(rows, list):
        raise ValueError("invalid_eurostat_schedule")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"series_ids", "reference_period", "scheduled_at"}:
            raise ValueError("invalid_eurostat_schedule")
        selected = _selected({"options": {"series_ids": row["series_ids"]}})
        if not isinstance(row["scheduled_at"], str):
            raise ValueError("invalid_eurostat_schedule")
        at = instant(row["scheduled_at"]).astimezone(timezone.utc)
        for item in selected:
            period = row["reference_period"]
            start, end = _period_bounds(period, SERIES[item].frequency)
            if at.date() < start or (SERIES[item].frequency == "quarterly" and at.date() <= end):
                raise ValueError("invalid_eurostat_schedule")
            key = item, period
            if key in result:
                raise ValueError("duplicate_eurostat_schedule")
            result[key] = at, row
    return result


def _query(items: list[str]) -> tuple[str, dict[str, set[str]]]:
    dataset = SERIES[items[0]].dataset
    dimensions: dict[str, set[str]] = {"geo": {GEO}}
    for item in items:
        for key, value in SERIES[item].dimensions.items():
            dimensions.setdefault(key, set()).add(value)
    pairs = [("lang", "en"), ("lastTimePeriod", "6")]
    pairs.extend((key, value) for key in sorted(dimensions) for value in sorted(dimensions[key]))
    return API_ROOT + dataset + "?" + urlencode(pairs), dimensions


def _index(dimension: dict, size: int) -> dict[str, int]:
    index = dimension["category"]["index"]
    if (not isinstance(index, dict) or len(index) != size
            or any(not isinstance(code, str) or type(position) is not int for code, position in index.items())
            or set(index.values()) != set(range(size))):
        raise ValueError("invalid_eurostat_dimension")
    return index


def _extract(data: dict, dimensions: dict[str, set[str]], items: list[str], now: datetime) -> dict[str, dict[str, dict]]:
    if not isinstance(data, dict) or data.get("class") != "dataset" or data.get("error"):
        raise ValueError("invalid_eurostat_dataset")
    ids, sizes = data["id"], data["size"]
    if (not isinstance(ids, list) or len(ids) != len(set(ids)) or set(ids) != set(dimensions) | {"time"}
            or not isinstance(sizes, list) or len(sizes) != len(ids)
            or any(type(size) is not int or size <= 0 for size in sizes)):
        raise ValueError("invalid_eurostat_shape")
    indices = {key: _index(data["dimension"][key], size) for key, size in zip(ids, sizes)}
    for key, expected in dimensions.items():
        if set(indices[key]) != expected:
            raise ValueError("wrong_eurostat_dimension")
    values = data.get("value")
    if not isinstance(values, dict):
        raise ValueError("invalid_eurostat_values")
    for key, value in values.items():
        if (not isinstance(key, str) or not re.fullmatch(r"0|[1-9]\d*", key)
                or int(key) >= math.prod(sizes)
                or (value is not None and (type(value) not in (int, float) or not math.isfinite(value)))):
            raise ValueError("invalid_eurostat_value")
    result = {}
    for item in items:
        spec = SERIES[item]
        rows = {}
        for period, position in indices["time"].items():
            start, _ = _period_bounds(period, spec.frequency)
            coordinate = {**spec.dimensions, "geo": GEO}
            flat = 0
            for key, size in zip(ids, sizes):
                flat = flat * size + (position if key == "time" else indices[key][coordinate[key]])
            value = values.get(str(flat))
            if value is None:
                continue
            if start > now.date():
                raise ValueError("future_eurostat_value")
            rows[period] = {"reference_period": period, "value": decimal_text(Decimal(str(value))),
                            "coordinates": coordinate, "status": data.get("status", {}).get(str(flat))}
        result[item] = rows
    return result


def _envelope(provider_id: str, item: str, raw: dict, *, now: datetime, period: str,
              scheduled: datetime | None, row: dict | None, previous: dict | None = None) -> dict:
    spec = SERIES[item]
    release_key = "eurostat:" + GEO + ":" + item + ":" + period
    actual = row["value"] if row and (scheduled is None or now >= scheduled) else None
    observation = {
        "schema_version": "1.0", "observation_id": str(uuid4()), "observed_at": utc(now),
        "source": {"provider_id": provider_id, "source_record_id": release_key,
                   "source_revision": None, "source_url": raw["source_url"],
                   "source_updated_at": None, "declared_delay_seconds": None},
        "raw_sha256": sha256(raw), "is_backfill": False,
        "subject": {"kind": "macro", "country": "EA", "currency": "EUR", "series_id": item,
                    "label": spec.label, "release_key": release_key, "reference_period": period,
                    "frequency": spec.frequency, "adjustment": spec.adjustment, "unit": "percent",
                    "scale": "units", "transformation": "reported"},
        "values": {"publication_status": "published" if actual is not None else "scheduled",
                   "scheduled_at": utc(scheduled) if scheduled else None, "published_at": None,
                   "actual": actual, "forecast": None, "previous": previous["value"] if previous else None,
                   "previous_reference_period": previous["reference_period"] if previous else None,
                   "forecast_origin": "unknown"},
    }
    return {"raw": raw, "observation": observation}


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None) -> FetchBatch:
    """Fetch at most five datasets once each; no retry, scrape or derived rates.

    Optional ``options.series_ids`` narrows coverage. ``options.schedule`` rows
    contain series_ids, reference_period and an explicitly verified scheduled_at.
    HICP flash/final and GDP estimate updates share the same period identity;
    configure the first release clock once, leaving later values as revisions.
    """
    if now.tzinfo is None:
        raise ValueError("provider clock requires timezone")
    now = now.astimezone(timezone.utc)
    try:
        selected, schedule = _selected(settings), _schedule(settings)
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid_eurostat_configuration") from None
    groups: dict[str, list[str]] = {}
    for item in selected:
        groups.setdefault(SERIES[item].dataset, []).append(item)
    envelopes = []
    for dataset, items in groups.items():
        url, dimensions = _query(items)
        try:
            data, _, status = _request_json(url, headers={"Cache-Control": "no-cache"})
        except (OSError, ValueError, RuntimeError):
            raise RuntimeError("eurostat_fetch_failed") from None
        try:
            if status != 200:
                raise ValueError("unexpected_eurostat_http_status")
            results = _extract(data, dimensions, items, now)
            for item, rows in results.items():
                latest = max(rows) if rows else None
                if latest:
                    previous = rows.get(_previous(latest, SERIES[item].frequency))
                    at, entry = schedule.get((item, latest), (None, None))
                    raw = {"source_url": url, "dataset": dataset, "row": rows[latest], "previous_row": previous,
                           "calendar_entry": entry, "calendar_source_url": SCHEDULE_URL}
                    envelopes.append(_envelope(provider_id, item, raw, now=now, period=latest,
                                               scheduled=at, row=rows[latest], previous=previous))
                for (scheduled_item, period), (at, entry) in sorted(schedule.items()):
                    if scheduled_item != item or (latest and period <= latest):
                        continue
                    raw = {"source_url": SCHEDULE_URL, "dataset": dataset, "calendar_entry": entry,
                           "calendar_origin": "verified_configuration"}
                    envelopes.append(_envelope(provider_id, item, raw, now=now, period=period, scheduled=at, row=None))
        except (KeyError, TypeError, ValueError, OverflowError):
            raise RuntimeError("eurostat_data_invalid") from None
    return FetchBatch(envelopes)
