"""Synthetic source documents; live access is verified separately."""
from datetime import datetime, timezone
from urllib.parse import parse_qs

import pytest

from macro_event_alerts import bea, dol, fed, official_us
from macro_event_alerts.domain import sha256
from macro_event_alerts.official_us import Page, scheduled_envelopes

NOW = datetime(2026, 10, 30, 20, tzinfo=timezone.utc)
PCE_URL = "https://www.bea.gov/news/2026/personal-income-and-outlays-september-2026"
GDP_URL = "https://www.bea.gov/news/2026/gdp-advance-estimate-3rd-quarter-2026"
FED_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
PCE = """<h1>News Release</h1><h1>Personal Income and Outlays, September 2026</h1>
<div>EMBARGOED UNTIL RELEASE AT 8:30 a.m. EDT, Thursday, October 29, 2026</div>
<p>From the same month one year ago, the PCE price index for September increased 2.7 percent.
Excluding food and energy, the PCE price index increased 2.9 percent from one year ago.</p>
<table><tr><th>Personal Income and Related Measures [Percent change from preceding month]</th></tr>
<tr><th></th><th>August</th><th>September</th></tr>
<tr><td>Current-dollar PCE</td><td>0.7</td><td>0.8</td></tr>
<tr><td>PCE price index</td><td>0.1</td><td>0.2</td></tr>
<tr><td>PCE price index excluding food and energy</td><td>0.2</td><td>0.3</td></tr></table>
<p>Next release: November 25, 2026, at 8:30 a.m. EST<br>Personal Income and Outlays, October 2026</p>"""
GDP = """<h1>GDP (Advance Estimate), 3rd Quarter 2026</h1>
<div>EMBARGOED UNTIL RELEASE AT 8:30 a.m. EDT, Thursday, October 29, 2026</div>
<table><tr><th>Real GDP and Related Measures [Percent change (SAAR) from 2026:Q2 to 2026:Q3]</th></tr>
<tr><th></th><th>Advance Estimate</th></tr><tr><td>Real GDP</td><td>2.5</td></tr>
<tr><td>PCE price index</td><td>2.3</td></tr></table>
<p>Next release: November 25, 2026, at 8:30 a.m. EST GDP (Second Estimate), 3rd Quarter 2026</p>"""
FED = """<p>October 28, 2026</p><h3>Federal Reserve issues FOMC statement</h3>
<p class='releaseTime'>For release at 2:00 p.m. EDT <ul><li>share</li></ul>
<p>The Committee decided to maintain the target range for the federal funds rate at 3-1/2 to 3-3/4 percent.</p>
<p>Voting against this decision was a member who preferred to raise the target range by 1/4 percentage point.</p>"""
RSS = f"""<rss><channel><item><title>Minutes of the FOMC meeting</title><link>bad</link></item>
<item><title>Federal Reserve issues FOMC statement</title><link>{FED_URL}</link></item></channel></rss>"""
DOL = """<r539cyNational rundate="10/30/2026">
<week><weekEnded>10/17/2026</weekEnded><InitialClaims><NSA>900,000</NSA><SA>219,000</SA></InitialClaims></week>
<week><weekEnded>10/24/2026</weekEnded><InitialClaims><NSA>800,000</NSA><SA>215,000</SA></InitialClaims></week>
<week><weekEnded>10/31/2026</weekEnded><InitialClaims><SA>&#160;</SA></InitialClaims></week>
</r539cyNational>"""


def test_pce_reported_price_changes_periods_and_explicit_next_release():
    rows = bea.parse_pce("bea", PCE, PCE_URL, NOW)
    assert len(rows) == 8
    actuals = {r["observation"]["subject"]["series_id"]: r["observation"] for r in rows[:4]}
    assert actuals["US.PCE.HEADLINE.MOM"]["values"]["actual"] == "0.2"
    assert actuals["US.PCE.CORE.MOM"]["values"]["previous"] == "0.2"
    assert actuals["US.PCE.HEADLINE.YOY"]["values"]["actual"] == "2.7"
    assert actuals["US.PCE.CORE.YOY"]["values"]["previous"] is None
    for row in rows:
        obs = row["observation"]
        assert obs["raw_sha256"] == sha256(row["raw"])
        assert obs["values"]["forecast"] is None
        assert obs["values"]["published_at"] is None
        assert obs["source"]["source_updated_at"] is None
        assert obs["subject"]["adjustment"] == "seasonally_adjusted"
    assert rows[0]["observation"]["subject"]["reference_period"] == "2026-09"
    assert rows[0]["observation"]["values"]["scheduled_at"] == "2026-10-29T12:30:00Z"
    assert rows[4]["observation"]["subject"]["reference_period"] == "2026-10"
    assert rows[4]["observation"]["values"]["scheduled_at"] == "2026-11-25T13:30:00Z"


@pytest.mark.parametrize("document", [PCE.replace("September 2026</h1>", "October 2026</h1>"),
    PCE.replace("<td>0.2</td></tr>", "<td>N/D</td></tr>"),
    PCE.replace("<th>August</th>", "<th>July</th>"),
    PCE.replace("October 29, 2026", "October 31, 2026"),
    PCE.replace("<td>PCE price index</td>", "<td>PCE spending</td>")])
def test_pce_rejects_wrong_period_missing_values_and_future_clock(document):
    with pytest.raises((ValueError, KeyError)):
        bea.parse_pce("bea", document, PCE_URL, NOW)


def test_gdp_uses_real_saar_without_quarterly_price_data_or_fake_revision_schedule():
    rows = bea.parse_gdp("bea", GDP, GDP_URL, NOW)
    assert len(rows) == 1
    obs = rows[0]["observation"]
    assert obs["subject"]["series_id"] == "US.GDP.QOQ.ANNUALIZED"
    assert obs["subject"]["reference_period"] == "2026-Q3"
    assert obs["values"]["actual"] == "2.5"
    assert obs["values"]["previous"] is None
    with pytest.raises(ValueError):
        bea.parse_gdp("bea", GDP.replace("(SAAR)", "(quarterly)"), GDP_URL, NOW)
    with pytest.raises(ValueError):
        bea.parse_gdp("bea", GDP.replace("2026:Q2 to 2026:Q3", "2026:Q1 to 2026:Q3"), GDP_URL, NOW)


def test_gdp_supports_second_and_third_estimate_multi_column_tables():
    second = GDP.replace(
        "<tr><th></th><th>Advance Estimate</th></tr><tr><td>Real GDP</td><td>2.5</td></tr>",
        "<tr><th></th><th>Advance Estimate</th><th>Second Estimate</th></tr><tr><td>Real GDP</td><td>3.4</td><td>4.3</td></tr>",
    )
    rows = bea.parse_gdp("bea", second, GDP_URL, NOW)
    assert rows[0]["observation"]["values"]["actual"] == "4.3"
    assert rows[0]["raw"]["table_header"][1] == ["", "Advance Estimate", "Second Estimate"]
    third = GDP.replace(
        "<tr><th></th><th>Advance Estimate</th></tr><tr><td>Real GDP</td><td>2.5</td></tr>",
        "<tr><th></th><th>Advance Estimate</th><th>Second Estimate</th><th>Third Estimate</th></tr>"
        "<tr><td>Real GDP</td><td>3.4</td><td>4.3</td><td>4.4</td></tr>",
    )
    assert bea.parse_gdp("bea", third, GDP_URL, NOW)[0]["observation"]["values"]["actual"] == "4.4"
    bad_count = GDP.replace(
        "<tr><th></th><th>Advance Estimate</th></tr><tr><td>Real GDP</td><td>2.5</td></tr>",
        "<tr><th></th><th>Advance Estimate</th><th>Second Estimate</th></tr><tr><td>Real GDP</td><td>3.4</td></tr>",
    )
    bad_header = GDP.replace("Advance Estimate", "Preliminary Value")
    for doc in (bad_count, bad_header):
        with pytest.raises(ValueError):
            bea.parse_gdp("bea", doc, GDP_URL, NOW)


def test_bea_fetch_is_three_bounded_official_requests(monkeypatch):
    calls = []
    index = f'<a href="{PCE_URL}">Personal Income and Outlays, September 2026</a><a href="{GDP_URL}">GDP (Advance Estimate), 3rd Quarter 2026</a>'
    documents = {bea.INDEX_URL: index, PCE_URL: PCE, GDP_URL: GDP}
    monkeypatch.setattr(bea, "request_text", lambda url: calls.append(url) or documents[url])
    assert len(bea.fetch("bea", {}, now=NOW).envelopes) == 9
    assert len(calls) == bea.request_count({}) == 3
    documents[bea.INDEX_URL] = index.replace(PCE_URL, "https://example.com/fake")
    with pytest.raises(RuntimeError, match="bea_fetch_failed"):
        bea.fetch("bea", {}, now=NOW)
    assert len(calls) == 4  # Rejected before following an untrusted link.


def test_fed_rss_statement_fractional_bounds_and_derived_midpoint(monkeypatch):
    assert fed.statement_url(RSS) == FED_URL
    calls = []
    monkeypatch.setattr(fed, "request_text", lambda url: calls.append(url) or (RSS if url == fed.RSS_URL else FED))
    rows = fed.fetch("fed", {}, now=NOW).envelopes
    assert len(calls) == fed.request_count({}) == 2
    upper, midpoint = [r["observation"] for r in rows]
    assert upper["values"]["actual"] == "3.75"
    assert midpoint["values"]["actual"] == "3.625"
    assert midpoint["subject"]["transformation"] == "range_to_midpoint"
    assert upper["values"]["scheduled_at"] == "2026-10-28T18:00:00Z"
    assert midpoint["subject"]["reference_period"] == "2026-10-28"
    assert rows[1]["raw"]["derivation"]


@pytest.mark.parametrize("document", [FED.replace("3-1/2 to 3-3/4", "4 to 3"),
    FED.replace("3-1/2 to 3-3/4", "N/D to 4"), FED.replace("EDT", "GMT"),
    FED.replace("October 28, 2026", "October 31, 2026")])
def test_fed_rejects_bad_bounds_clocks_and_future_release(document):
    with pytest.raises(ValueError):
        fed.parse("fed", document, FED_URL, NOW)


@pytest.mark.parametrize("phrase,expected_upper,expected_mid", [
    ("raise the target range for the federal funds rate by 1/4 percentage point to 4 to 4-1/4 percent", "4.25", "4.125"),
    ("lower the target range for the federal funds rate by 1/2 percentage point to 3-1/2 to 3-3/4 percent", "3.75", "3.625"),
    ("raise the target range for the federal funds rate by 1.5 percentage points to 4-1/2 to 4-3/4 percent", "4.75", "4.625"),
])
def test_fed_accepts_step_phrase_before_target_range(phrase, expected_upper, expected_mid):
    doc = FED.replace(
        "maintain the target range for the federal funds rate at 3-1/2 to 3-3/4 percent",
        phrase,
    )
    upper, midpoint = [r["observation"] for r in fed.parse("fed", doc, FED_URL, NOW)]
    assert upper["values"]["actual"] == expected_upper
    assert midpoint["values"]["actual"] == expected_mid


def test_dol_sa_counts_are_not_thousands_or_nonadjusted_and_future_blanks_ignored(monkeypatch):
    calls = []
    def request(url, *, data):
        calls.append((url, parse_qs(data.decode())))
        return DOL
    monkeypatch.setattr(dol, "request_text", request)
    row = dol.fetch("dol", {}, now=NOW).envelopes[0]
    obs = row["observation"]
    assert len(calls) == dol.request_count({}) == 1
    assert calls[0][1]["strtdate"] == ["2025"]
    assert calls[0][1]["enddate"] == ["2026"]
    assert obs["subject"]["reference_period"] == "2026-10-24"
    assert obs["subject"]["scale"] == "units"
    assert obs["subject"]["unit"] == "persons"
    assert obs["values"]["actual"] == "215000"
    assert obs["values"]["previous"] == "219000"
    assert obs["values"]["scheduled_at"] is obs["values"]["published_at"] is None


@pytest.mark.parametrize("document", [DOL.replace("215,000", "215x"),
    DOL.replace("10/24/2026", "10/31/2026"), DOL.replace("10/24/2026", "10/17/2026"),
    DOL.replace("r539cyNational", "r539cyState"), DOL.replace("10/30/2026", "10/31/2026")])
def test_dol_rejects_malformed_future_duplicate_and_wrong_report(document):
    with pytest.raises(ValueError):
        dol.parse("dol", document, NOW)


def test_manual_verified_schedule_does_not_reset_published_same_quarter():
    existing = bea.parse_gdp("bea", GDP, GDP_URL, NOW)
    rows = [{"series_ids": ["US.GDP.QOQ.ANNUALIZED"], "reference_period": "2026-Q3", "scheduled_at": "2026-11-25T13:30:00Z"},
            {"series_ids": ["US.GDP.QOQ.ANNUALIZED"], "reference_period": "2026-Q4", "scheduled_at": "2027-01-28T13:30:00Z"}]
    emitted = scheduled_envelopes("bea", {"options": {"schedule": rows}}, now=NOW,
        definitions=bea.DEFINITIONS, source_url=bea.SCHEDULE_URL, existing=existing)
    assert len(emitted) == 1
    assert emitted[0]["observation"]["subject"]["reference_period"] == "2026-Q4"
    assert emitted[0]["observation"]["values"]["actual"] is None
    with pytest.raises(ValueError):
        scheduled_envelopes("bea", {"options": {"schedule": rows + rows}}, now=NOW,
            definitions=bea.DEFINITIONS, source_url=bea.SCHEDULE_URL, existing=existing)


def test_page_ignores_script_content():
    assert Page('<script><a href="bad">bad</a></script><p>visible</p>').links == []


def test_dispatch_reports_bounded_cost_and_passes_through_fetch(monkeypatch):
    assert official_us.request_count({"adapter": "bea"}) == 3
    assert official_us.request_count({"adapter": "fed"}) == 2
    assert official_us.request_count({"adapter": "dol_claims"}) == 1
    monkeypatch.setattr(bea, "fetch", lambda provider_id, settings, **kwargs: (provider_id, kwargs["now"]))
    assert official_us.fetch("a", {"adapter": "bea"}, now=NOW) == ("a", NOW)
    with pytest.raises(ValueError, match="unknown_official_us_adapter"):
        official_us.request_count({"adapter": "untrusted"})
