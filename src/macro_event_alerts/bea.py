"""Official BEA public release HTML: real GDP SAAR and PCE price changes.

Three requests per fetch (index, latest GDP, latest personal income/outlays).
No API key, consensus, inferred calendar or source-update clock is used.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from urllib.parse import urljoin

from .official_us import MONTHS, Page, clock, envelope, number, request_text, scheduled_envelopes, space
from .providers import FetchBatch

INDEX_URL = "https://www.bea.gov/news/current-releases"
REQUEST_COST = 3
SCHEDULE_URL = "https://www.bea.gov/news/schedule"
DEFINITIONS = {"US.GDP.QOQ.ANNUALIZED": ("Real GDP q/q annualized", "quarterly", "seasonally_adjusted", "percent", "reported")}
DEFINITIONS.update({f"US.PCE.{stem}.{change}": (f"PCE {stem.lower()} price index {change.lower()}", "monthly", "seasonally_adjusted", "percent", "reported")
                    for stem in ("HEADLINE", "CORE") for change in ("MOM", "YOY")})
_CLOCK = r"(\d{1,2}):([0-5]\d) (a\.m\.|p\.m\.) (EST|EDT)"
_DATE = r"([A-Z][a-z]+ \d{1,2}, \d{4})"


def _release_clock(page: Page, now: datetime) -> datetime:
    text = space(" ".join(page.visible))
    matches = list(re.finditer(r"EMBARGOED UNTIL RELEASE AT " + _CLOCK + r", [A-Z][a-z]+, " + _DATE, text))
    if len(matches) != 1:
        raise ValueError("missing_bea_release_clock")
    m = matches[0]
    at = clock(m[5], m[1], m[2], m[3], m[4])
    if at > now:
        raise ValueError("future_bea_release")
    return at


def _monthly_period(month: str, year: str) -> str:
    return f"{int(year):04}-{MONTHS[month]:02}"


def _previous_month(period: str) -> str:
    year, month = map(int, period.split("-"))
    return f"{year if month > 1 else year - 1:04}-{month - 1 if month > 1 else 12:02}"


def _next_pce(page: Page, now: datetime) -> tuple[str, datetime, str] | None:
    rows = [p for p in page.paragraphs if p.startswith("Next release:")]
    if not rows:
        return None
    if len(rows) != 1:
        raise ValueError("ambiguous_bea_next_release")
    match = re.fullmatch(r"Next release: " + _DATE + r", at " + _CLOCK
                         + r" Personal Income and Outlays, ([A-Z][a-z]+) (\d{4})", rows[0])
    if not match:
        raise ValueError("invalid_bea_next_pce")
    at = clock(match[1], match[2], match[3], match[4], match[5])
    return (_monthly_period(match[6], match[7]), at, rows[0]) if at > now else None


def parse_pce(provider_id: str, document: str, url: str, now: datetime) -> list[dict]:
    page = Page(document)
    titles = [re.fullmatch(r"Personal Income and Outlays, ([A-Z][a-z]+) (\d{4})", h) for h in page.headings]
    titles = [m for m in titles if m]
    if len(titles) != 1:
        raise ValueError("missing_bea_pce_title")
    title = titles[0]
    period = _monthly_period(title[1], title[2])
    at = _release_clock(page, now)
    if period >= at.strftime("%Y-%m"):
        raise ValueError("invalid_bea_pce_period")
    tables = [t for t in page.tables if t and t[0] == ["Personal Income and Related Measures [Percent change from preceding month]"]]
    if len(tables) != 1:
        raise ValueError("missing_bea_pce_table")
    table = tables[0]
    prior_period = _previous_month(period)
    prior_month = list(MONTHS)[int(prior_period[-2:]) - 1]
    if len(table) < 3 or table[1] != ["", prior_month, title[1]]:
        raise ValueError("invalid_bea_pce_columns")
    result = []
    for label, stem in (("PCE price index", "HEADLINE"), ("PCE price index excluding food and energy", "CORE")):
        rows = [r for r in table[2:] if r and r[0] == label]
        if len(rows) != 1 or len(rows[0]) != 3:
            raise ValueError("missing_bea_pce_row")
        row = rows[0]
        raw = {"source_url": url, "title": title[0], "table_header": table[:2], "row": row}
        result.append(envelope(provider_id, raw, now=now, series_id=f"US.PCE.{stem}.MOM",
            label=label + " m/m", period=period, frequency="monthly", scheduled=at,
            actual=number(row[2]), previous=number(row[1]), previous_period=prior_period))
    paragraphs = [p for p in page.paragraphs if p.startswith("From the same month one year ago,")]
    if len(paragraphs) != 1:
        raise ValueError("missing_bea_pce_yoy")
    pattern = (r"From the same month one year ago, the PCE price index for " + title[1]
        + r" (increased|decreased) (\d+(?:\.\d+)?) percent\s*\. Excluding food and energy, "
          r"the PCE price index (increased|decreased) (\d+(?:\.\d+)?) percent from one year ago\.")
    match = re.fullmatch(pattern, paragraphs[0])
    if not match:
        raise ValueError("invalid_bea_pce_yoy")
    for stem, direction, value in (("HEADLINE", match[1], match[2]), ("CORE", match[3], match[4])):
        raw = {"source_url": url, "title": title[0], "paragraph": paragraphs[0]}
        result.append(envelope(provider_id, raw, now=now, series_id=f"US.PCE.{stem}.YOY",
            label=f"PCE {stem.lower()} price index y/y", period=period, frequency="monthly", scheduled=at,
            actual=number(("-" if direction == "decreased" else "") + value)))
    next_release = _next_pce(page, now)
    if next_release:
        next_period, scheduled, paragraph = next_release
        if _previous_month(next_period) != period:
            raise ValueError("invalid_bea_next_period")
        for current in list(result):
            subject, values = current["observation"]["subject"], current["observation"]["values"]
            result.append(envelope(provider_id, {"source_url": url, "calendar_entry": paragraph}, now=now,
                series_id=subject["series_id"], label=subject["label"], period=next_period, frequency="monthly",
                actual=None, previous=values["actual"], previous_period=period, scheduled=scheduled))
    return result


def parse_gdp(provider_id: str, document: str, url: str, now: datetime) -> list[dict]:
    page = Page(document)
    at = _release_clock(page, now)
    tables = [(t, re.fullmatch(r"Real GDP and Related Measures \[Percent change \(SAAR\) from (\d{4}):Q([1-4]) to (\d{4}):Q([1-4])\]", t[0][0]))
              for t in page.tables if t and len(t[0]) == 1]
    tables = [(t, m) for t, m in tables if m]
    if len(tables) != 1:
        raise ValueError("missing_bea_gdp_saar_table")
    table, match = tables[0]
    period = f"{match[3]}-Q{match[4]}"
    if (int(match[3]) * 4 + int(match[4]) != int(match[1]) * 4 + int(match[2]) + 1
            or int(match[3]) * 12 + int(match[4]) * 3 >= at.year * 12 + at.month):
        raise ValueError("invalid_bea_gdp_period")
    if (len(table) < 3 or len(table[1]) < 2 or table[1][0] != ""
            or not all(isinstance(col, str) and col.endswith("Estimate") for col in table[1][1:])):
        raise ValueError("invalid_bea_gdp_columns")
    rows = [r for r in table[2:] if r and r[0] == "Real GDP"]
    if len(rows) != 1 or len(rows[0]) != len(table[1]):
        raise ValueError("invalid_bea_gdp_row")
    raw = {"source_url": url, "table_header": table[:2], "row": rows[0]}
    return [envelope(provider_id, raw, now=now, series_id="US.GDP.QOQ.ANNUALIZED",
        label="Real GDP q/q annualized", period=period, frequency="quarterly", scheduled=at,
        actual=number(rows[0][-1]))]


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None) -> FetchBatch:
    if now.tzinfo is None:
        raise ValueError("provider clock requires timezone")
    now = now.astimezone(timezone.utc)
    try:
        index = Page(request_text(INDEX_URL))
        links = {}
        for path, label in index.links:
            kind = ("pce" if re.fullmatch(r"Personal Income and Outlays, [A-Z][a-z]+ \d{4}", label)
                    else "gdp" if re.fullmatch(r"(?:Gross Domestic Product|GDP).*Quarter.*\d{4}", label) else None)
            if kind:
                url = urljoin(INDEX_URL, path)
                if not re.fullmatch(r"https://www\.bea\.gov/news/\d{4}/[a-z0-9-]+", url) or kind in links:
                    raise ValueError("invalid_bea_release_link")
                links[kind] = url
        if set(links) != {"pce", "gdp"}:
            raise ValueError("missing_bea_release_links")
        pce = request_text(links["pce"])
        gdp = request_text(links["gdp"])
    except (RuntimeError, ValueError):
        raise RuntimeError("bea_fetch_failed") from None
    try:
        envelopes = parse_pce(provider_id, pce, links["pce"], now) + parse_gdp(provider_id, gdp, links["gdp"], now)
        envelopes += scheduled_envelopes(provider_id, settings, now=now, definitions=DEFINITIONS,
                                        source_url=SCHEDULE_URL, existing=envelopes)
        return FetchBatch(envelopes)
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("bea_data_invalid") from None


def request_count(settings: dict) -> int:
    return REQUEST_COST
