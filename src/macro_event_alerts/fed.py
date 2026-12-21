"""Official FOMC statement discovered through the Federal Reserve RSS feed."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import re
from xml.etree import ElementTree

from .domain import decimal_text
from .official_us import Page, clock, envelope, request_text, scheduled_envelopes, space
from .providers import FetchBatch

RSS_URL = "https://www.federalreserve.gov/feeds/press_monetary.xml"
REQUEST_COST = 2
SCHEDULE_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
DEFINITIONS = {
    "US.FED.TARGET.UPPER": ("Federal funds target range upper bound", "meeting", "not_adjusted", "percent", "reported"),
    "US.FED.TARGET.MIDPOINT": ("Federal funds target range midpoint", "meeting", "not_adjusted", "percent", "range_to_midpoint"),
}


def _rate(value: str) -> Decimal:
    match = re.fullmatch(r"(\d+)(?:-(\d+)/(\d+))?|(?:(\d+)/(\d+))", value)
    if not match:
        # Decimal targets are also possible; scientific notation is not accepted.
        if not re.fullmatch(r"\d+\.\d+", value):
            raise ValueError("invalid_fed_target")
        return Decimal(value)
    if match[4]:
        return Decimal(match[4]) / Decimal(match[5])
    return Decimal(match[1]) + (Decimal(match[2]) / Decimal(match[3]) if match[2] else 0)


def statement_url(document: str) -> str:
    if "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
        raise ValueError("invalid_fed_rss")
    root = ElementTree.fromstring(document)
    candidates = []
    for item in root.findall("./channel/item"):
        if item.findtext("title") == "Federal Reserve issues FOMC statement":
            link = item.findtext("link") or ""
            if not re.fullmatch(r"https://www\.federalreserve\.gov/newsevents/pressreleases/monetary\d{8}a\.htm", link):
                raise ValueError("invalid_fed_statement_link")
            candidates.append(link)
    if not candidates or len(set(candidates)) != len(candidates):
        raise ValueError("missing_or_duplicate_fed_statement")
    return max(candidates)


def parse(provider_id: str, document: str, url: str, now: datetime) -> list[dict]:
    page = Page(document)
    if "Federal Reserve issues FOMC statement" not in page.headings:
        raise ValueError("wrong_fed_statement")
    dates = [p for p in page.paragraphs if re.fullmatch(r"[A-Z][a-z]+ \d{1,2}, \d{4}", p)]
    clocks = list(re.finditer(r"For release at (\d{1,2}):([0-5]\d) (a\.m\.|p\.m\.) (EST|EDT)(?: |$)",
                             space(" ".join(page.visible))))
    if len(dates) != 1 or len(clocks) != 1:
        raise ValueError("missing_fed_release_clock")
    match = clocks[0]
    at = clock(dates[0], match[1], match[2], match[3], match[4])
    date_suffix = at.strftime("%Y%m%d")
    if at > now or not url.endswith("monetary" + date_suffix + "a.htm"):
        raise ValueError("future_or_mismatched_fed_statement")
    rows = []
    for paragraph in page.paragraphs:
        match = re.search(r"(?:maintain|lower|raise) the target range for the federal funds rate (?:at|(?:by [\d./-]+ percentage points? )?to) ([\d./-]+) to ([\d./-]+) percent", paragraph)
        if match:
            rows.append((paragraph, match))
    if len(rows) != 1:
        raise ValueError("missing_fed_target_range")
    paragraph, match = rows[0]
    lower, upper = _rate(match[1]), _rate(match[2])
    if not 0 <= lower < upper <= 100:
        raise ValueError("invalid_fed_target_range")
    raw = {"source_url": url, "discovery_url": RSS_URL, "statement_date": dates[0],
           "paragraph": paragraph, "lower_percent": decimal_text(lower), "upper_percent": decimal_text(upper)}
    result = [envelope(provider_id, raw, now=now, series_id="US.FED.TARGET.UPPER",
        label="Federal funds target range upper bound", period=at.date().isoformat(), frequency="meeting",
        actual=decimal_text(upper), scheduled=at, adjustment="not_adjusted")]
    midpoint_raw = dict(raw, derivation="(reported lower bound + reported upper bound) / 2")
    result.append(envelope(provider_id, midpoint_raw, now=now, series_id="US.FED.TARGET.MIDPOINT",
        label="Federal funds target range midpoint", period=at.date().isoformat(), frequency="meeting",
        actual=decimal_text((lower + upper) / 2), scheduled=at, adjustment="not_adjusted", transformation="range_to_midpoint"))
    return result


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None) -> FetchBatch:
    if now.tzinfo is None:
        raise ValueError("provider clock requires timezone")
    now = now.astimezone(timezone.utc)
    try:
        url = statement_url(request_text(RSS_URL))
        document = request_text(url)
    except (RuntimeError, ValueError, ElementTree.ParseError):
        raise RuntimeError("fed_fetch_failed") from None
    try:
        envelopes = parse(provider_id, document, url, now)
        envelopes += scheduled_envelopes(provider_id, settings, now=now, definitions=DEFINITIONS,
                                        source_url=SCHEDULE_URL, existing=envelopes)
        return FetchBatch(envelopes)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise RuntimeError("fed_data_invalid") from None


def request_count(settings: dict) -> int:
    return REQUEST_COST
