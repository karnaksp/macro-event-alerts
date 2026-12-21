"""Synthetic batch API fixtures; no live sockets or real source responses."""
import copy
from datetime import datetime, timezone
import json
import socket

import pytest

import macro_event_alerts.bls as adapter
from macro_event_alerts.domain import sha256, subject_key
from macro_event_alerts.validation import get_contracts

NOW = datetime(2026, 10, 30, 13, tzinfo=timezone.utc)
SETTINGS = {"adapter": "bls_macro", "options": {
    "series": [
        "US.ECI.QOQ", "US.CPI.HEADLINE.MOM", "US.CPI.HEADLINE.YOY", "US.CPI.CORE.MOM", "US.CPI.CORE.YOY",
        "US.PPI.HEADLINE.MOM", "US.PPI.HEADLINE.YOY", "US.PPI.CORE.MOM", "US.PPI.CORE.YOY",
        "US.NFP.CHANGE", "US.UNEMPLOYMENT.RATE",
    ],
    "schedule": [
        {"reference_period": "2026-Q3", "scheduled_at": "2026-10-30T12:30:00Z"},
        {"reference_period": "2026-Q4", "scheduled_at": "2027-01-29T13:30:00Z"},
        {"series_ids": ["US.CPI.HEADLINE.MOM", "US.CPI.HEADLINE.YOY", "US.CPI.CORE.MOM", "US.CPI.CORE.YOY"],
         "reference_period": "2026-10", "scheduled_at": "2026-11-10T13:30:00Z"},
        {"series_ids": ["US.PPI.HEADLINE.MOM", "US.PPI.HEADLINE.YOY", "US.PPI.CORE.MOM", "US.PPI.CORE.YOY"],
         "reference_period": "2026-10", "scheduled_at": "2026-11-13T13:30:00Z"},
        {"series_ids": ["US.NFP.CHANGE", "US.UNEMPLOYMENT.RATE"],
         "reference_period": "2026-10", "scheduled_at": "2026-11-06T13:30:00Z"},
    ],
}}


def monthly(values):
    periods = [(2026, "M09"), (2026, "M08"), (2026, "M07"), (2025, "M09"), (2025, "M08")]
    return [{"year": str(year), "period": period, "value": value, "footnotes": [{}]}
            for (year, period), value in zip(periods, values)]


def payload():
    data = {
        "CIS1010000000000Q": [{"year": "2026", "period": "Q03", "value": "0.8"},
                              {"year": "2026", "period": "Q02", "value": "0.9"}],
        "CUSR0000SA0": monthly(["100.65", "100", "99.5", "98", "97"]),
        "CUUR0000SA0": monthly(["330", "320", "310", "300", "290"]),
        "CUSR0000SA0L1E": monthly(["200", "199.6", "199", "190", "189"]),
        "CUUR0000SA0L1E": monthly(["310", "309", "308", "300", "299"]),
        "WPSFD4": monthly(["150", "149", "148", "140", "139"]),
        "WPUFD4": monthly(["155", "154", "153", "150", "149"]),
        "WPSFD49104": monthly(["130", "131", "130", "125", "124"]),
        "WPUFD49104": monthly(["138", "137", "136", "132", "131"]),
        "CES0000000001": monthly(["160100", "160071", "160050", "159000", "158900"]),
        "LNS14000000": monthly(["4.2", "4.1", "4.1", "4.3", "4.2"]),
    }
    return {"status": "REQUEST_SUCCEEDED", "message": [], "Results": {"series": [
        {"seriesID": key, "data": value} for key, value in data.items()]}}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("BLS batch unit test attempted a real socket")
    monkeypatch.setattr(socket, "socket", reject)


def execute(monkeypatch, *, response=None, settings=None, now=NOW, status=200):
    calls = []
    def request(url, **kwargs):
        calls.append((url, kwargs))
        return copy.deepcopy(payload() if response is None else response), {}, status
    monkeypatch.setattr(adapter, "_request_json", request)
    result = adapter.fetch("bls", SETTINGS if settings is None else settings, now=now)
    return result, calls


def observations(batch):
    return {item["observation"]["subject"]["series_id"]: item["observation"]
            for item in batch.envelopes if item["observation"]["values"]["actual"] is not None}


def test_all_official_metrics_share_one_unregistered_batch_with_honest_provenance(monkeypatch):
    batch, calls = execute(monkeypatch)
    assert len(calls) == 1
    assert calls[0][0] == adapter.BATCH_API_URL
    body = json.loads(calls[0][1]["data"])
    assert len(body["seriesid"]) == 11
    assert body["startyear"] == "2024" and body["endyear"] == "2026"
    assert "registrationkey" not in body and "calculations" not in body
    assert calls[0][1]["headers"]["Content-Type"] == "application/json"
    actuals = observations(batch)
    assert len(actuals) == 11
    for envelope in batch.envelopes:
        observation = envelope["observation"]
        get_contracts().validate(observation, "observation.schema.json")
        assert sha256(envelope["raw"]) == observation["raw_sha256"]
        assert observation["source"]["provider_id"] == "bls"
        assert observation["source"]["source_updated_at"] is None
        assert observation["values"]["published_at"] is None
        assert observation["values"]["forecast"] is None
    assert actuals["US.CPI.HEADLINE.MOM"]["values"]["actual"] == "0.7"  # Half-up, not half-even.
    assert actuals["US.CPI.HEADLINE.MOM"]["values"]["previous"] == "0.5"
    assert actuals["US.CPI.HEADLINE.YOY"]["values"]["actual"] == "10"
    assert actuals["US.CPI.HEADLINE.YOY"]["subject"]["adjustment"] == "not_adjusted"
    assert actuals["US.CPI.HEADLINE.YOY"]["subject"]["transformation"] == "index_to_yoy"
    assert actuals["US.CPI.CORE.MOM"]["values"]["actual"] == "0.2"
    assert actuals["US.PPI.CORE.MOM"]["values"]["actual"] == "-0.8"
    assert actuals["US.PPI.CORE.MOM"]["subject"]["adjustment"] == "seasonally_adjusted"
    assert actuals["US.NFP.CHANGE"]["values"]["actual"] == "29000"
    assert actuals["US.NFP.CHANGE"]["values"]["previous"] == "21000"
    assert actuals["US.NFP.CHANGE"]["subject"]["unit"] == "persons"
    assert actuals["US.NFP.CHANGE"]["subject"]["scale"] == "units"
    assert actuals["US.NFP.CHANGE"]["subject"]["transformation"] == "level_to_change"
    assert actuals["US.UNEMPLOYMENT.RATE"]["values"]["actual"] == "4.2"
    assert actuals["US.UNEMPLOYMENT.RATE"]["subject"]["transformation"] == "reported"
    core = next(item["raw"] for item in batch.envelopes if item["raw"]["series_id"] == "WPSFD49104")
    assert core["calculation"]["base_months"] == 1
    assert "WPSFD49116" not in body["seriesid"]


def test_batch_eci_keeps_existing_subject_identity(monkeypatch):
    batch, _ = execute(monkeypatch)
    settings = {"adapter": "bls_eci", "options": {"schedule": SETTINGS["options"]["schedule"][:2]}}
    response = payload()
    response["Results"]["series"] = response["Results"]["series"][:1]
    legacy, _ = execute(monkeypatch, response=response, settings=settings)
    assert subject_key(batch.envelopes[0]["observation"]) == subject_key(legacy.envelopes[0]["observation"])
    assert batch.envelopes[0]["observation"]["values"] == legacy.envelopes[0]["observation"]["values"]


def test_calendar_release_identity_and_embargo_survive_month_and_year_boundary(monkeypatch):
    settings = {"adapter": "bls_macro", "options": {"series": ["US.CPI.HEADLINE.MOM"], "schedule": [
        {"series_ids": ["US.CPI.HEADLINE.MOM"], "reference_period": "2027-01", "scheduled_at": "2027-02-11T13:30:00Z"}]}}
    response = {"status": "REQUEST_SUCCEEDED", "Results": {"series": [{"seriesID": "CUSR0000SA0", "data": [
        {"year": "2026", "period": "M12", "value": "100"},
        {"year": "2026", "period": "M11", "value": "100"}]}]}}
    now = datetime(2027, 2, 11, 13, 29, 59, tzinfo=timezone.utc)
    batch, _ = execute(monkeypatch, response=response, settings=settings, now=now)
    scheduled = batch.envelopes[-1]["observation"]
    response["Results"]["series"][0]["data"].insert(0, {"year": "2027", "period": "M01", "value": "100.1"})
    before, _ = execute(monkeypatch, response=response, settings=settings, now=now)
    assert before.envelopes[0]["observation"]["values"]["actual"] is None
    at, _ = execute(monkeypatch, response=response, settings=settings, now=now.replace(minute=30, second=0))
    current = at.envelopes[0]["observation"]
    assert current["values"]["actual"] == "0.1"
    assert current["values"]["previous"] == "0"
    assert current["values"]["previous_reference_period"] == "2026-12"
    assert subject_key(scheduled) == subject_key(current)


def test_explicit_unavailable_base_is_not_bridged_and_does_not_break_other_metrics(monkeypatch):
    response = payload()
    row = response["Results"]["series"][2]["data"][3]
    row.update(value="-", footnotes=[{"code": "X", "text": "Data unavailable due to a survey interruption"}])
    batch, _ = execute(monkeypatch, response=response)
    current = next(item for item in batch.envelopes if item["observation"]["subject"]["series_id"] == "US.CPI.HEADLINE.YOY")
    assert current["observation"]["subject"]["reference_period"] == "2026-09"
    assert current["observation"]["values"]["actual"] is None
    assert current["raw"]["input_rows"][-1]["value"] == "-"
    assert observations(batch)["US.PPI.HEADLINE.MOM"]["values"]["actual"] == "0.7"


def test_missing_exact_prior_or_year_ago_month_does_not_use_nearest(monkeypatch):
    response = payload()
    response["Results"]["series"][1]["data"].pop(1)  # MoM missing August, still has July.
    response["Results"]["series"][2]["data"].pop(3)  # YoY missing September of last year.
    batch, _ = execute(monkeypatch, response=response)
    for item in batch.envelopes:
        obs = item["observation"]
        if obs["subject"]["series_id"] in {"US.CPI.HEADLINE.MOM", "US.CPI.HEADLINE.YOY"}:
            assert obs["values"]["actual"] is None


def test_annual_averages_and_response_order_cannot_change_latest_month(monkeypatch):
    response = payload()
    response["Results"]["series"][1]["data"].append({"year": "2026", "period": "M13", "value": "99999"})
    response["Results"]["series"][1]["data"].reverse()
    response["Results"]["series"].reverse()
    response["Results"] = [response["Results"]]
    batch, _ = execute(monkeypatch, response=response)
    assert observations(batch)["US.CPI.HEADLINE.MOM"]["values"]["actual"] == "0.7"


@pytest.mark.parametrize("change", [
    lambda p: p.update(status="REQUEST_NOT_PROCESSED"),
    lambda p: p["Results"]["series"].pop(),
    lambda p: p["Results"]["series"][1].update(seriesID="WPSFD49116"),
    lambda p: p["Results"]["series"].append(p["Results"]["series"][0]),
    lambda p: p["Results"]["series"][1].update(data=[]),
    lambda p: p["Results"]["series"][1]["data"].append(p["Results"]["series"][1]["data"][0]),
    lambda p: p["Results"]["series"][1]["data"][0].update(period="M00"),
    lambda p: p["Results"]["series"][1]["data"][0].update(period="Q03"),
    lambda p: p["Results"]["series"][1]["data"][0].update(period="M10"),
    lambda p: p["Results"]["series"][1]["data"][0].update(value="NaN"),
    lambda p: p["Results"]["series"][1]["data"][0].update(value=100),
    lambda p: p["Results"]["series"][1]["data"][0].update(value="-"),
    lambda p: p["Results"]["series"][1]["data"][0].update(value="-1"),
    lambda p: p["Results"]["series"][1]["data"][1].update(value="0"),
])
def test_bad_source_series_period_and_numeric_inputs_fail_closed(monkeypatch, change):
    response = payload()
    change(response)
    with pytest.raises(RuntimeError, match="^bls_data_invalid$"):
        execute(monkeypatch, response=response)


@pytest.mark.parametrize("change", [
    lambda o: o.update(series=[]),
    lambda o: o.update(series=["unknown"]),
    lambda o: o.update(series=["US.ECI.QOQ", "US.ECI.QOQ"]),
    lambda o: o.update(series=[{}]),
    lambda o: o.update(schedule=None),
    lambda o: o["schedule"][2].update(series_ids=["US.PPI.CORE.YOY", "unknown"]),
    lambda o: o["schedule"][2].update(series_ids=[]),
    lambda o: o["schedule"][2].update(reference_period="2026-Q4"),
    lambda o: o["schedule"][2].update(scheduled_at="2026-09-10T13:30:00Z"),
    lambda o: o["schedule"][2].update(scheduled_at="2026-11-10T13:30:00"),
    lambda o: o["schedule"].append(copy.deepcopy(o["schedule"][2])),
])
def test_invalid_config_rejected_before_network(monkeypatch, change):
    settings = copy.deepcopy(SETTINGS)
    change(settings["options"])
    def request(*args, **kwargs):
        pytest.fail("invalid config attempted a request")
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(ValueError, match="^invalid_bls_macro_settings$"):
        adapter.fetch("bls", settings, now=NOW)


def test_transport_failure_and_wrong_status_are_sanitized(monkeypatch):
    def request(*args, **kwargs):
        raise RuntimeError("private network diagnostics")
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(RuntimeError, match="^bls_fetch_failed$"):
        adapter.fetch("bls", SETTINGS, now=NOW)
    with pytest.raises(RuntimeError, match="^bls_data_invalid$"):
        execute(monkeypatch, status=304)
