"""Synthetic Eurostat API data; no public data dump or live sockets in tests."""
import copy
from datetime import datetime, timezone
import socket
from urllib.parse import parse_qs, urlsplit

import pytest

import macro_event_alerts.eurostat as adapter
from macro_event_alerts.domain import sha256, subject_key
from macro_event_alerts.validation import get_contracts

NOW = datetime(2026, 10, 30, 17, tzinfo=timezone.utc)
HICP = ["EA.HICP.HEADLINE.MOM", "EA.HICP.HEADLINE.YOY", "EA.HICP.CORE.MOM", "EA.HICP.CORE.YOY"]
SETTINGS = {"options": {"schedule": [
    {"series_ids": HICP, "reference_period": "2026-10", "scheduled_at": "2026-11-04T10:00:00Z"},
    {"series_ids": ["EA.GDP.QOQ", "EA.GDP.YOY"], "reference_period": "2026-Q4", "scheduled_at": "2027-01-29T10:00:00Z"},
    {"series_ids": ["EA.RETAIL.HEADLINE.MOM"], "reference_period": "2026-09", "scheduled_at": "2026-11-06T10:00:00Z"},
]}}


def payload(dimensions, values):
    dimensions = {**dimensions, "geo": ["EA21"]}
    return {"class": "dataset", "id": list(dimensions), "size": [len(value) for value in dimensions.values()],
            "dimension": {key: {"category": {"index": {value: number for number, value in enumerate(values)}}}
                          for key, values in dimensions.items()}, "value": {str(i): value for i, value in enumerate(values) if value is not None}}


PAYLOADS = {
    # The time dimension deliberately precedes others to exercise JSON-stat's
    # row-major indexing, rather than assuming the usual time-last ordering.
    "prc_hicp_minr": payload({"time": ["2026-08", "2026-09"], "freq": ["M"], "unit": ["RCH_A", "RCH_M"],
                             "coicop18": ["TOTAL", "TOT_X_NRG_FOOD"]}, [3.2, 2.4, 0.4, 0.2, 3.8, 2.5, 0.6, 0]),
    "namq_10_gdp": payload({"freq": ["Q"], "unit": ["CLV_PCH_PRE", "CLV_PCH_SM"], "s_adj": ["SCA"],
                           "na_item": ["B1GQ"], "time": ["2026-Q2", "2026-Q3"]}, [0.6, 0.4, 1.2, 1.3]),
    "une_rt_m": payload({"freq": ["M"], "s_adj": ["SA"], "age": ["TOTAL"], "unit": ["PC_ACT"],
                        "sex": ["T"], "time": ["2026-08", "2026-09"]}, [6.5, 6.4]),
    "sts_trtu_m": payload({"freq": ["M"], "indic_bt": ["VOL_SLS"], "nace_r2": ["G47"], "s_adj": ["SCA"],
                          "unit": ["PCH_PRE"], "time": ["2026-07", "2026-08", "2026-09"]}, [-0.6, 0.1, None]),
    "sts_inpr_m": payload({"freq": ["M"], "indic_bt": ["PRD"], "nace_r2": ["B-D"], "s_adj": ["SCA"],
                          "unit": ["PCH_PRE"], "time": ["2026-07", "2026-08", "2026-09"]}, [-0.3, -0.5, None]),
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("Eurostat unit test attempted a real socket")
    monkeypatch.setattr(socket, "socket", reject)


def execute(monkeypatch, *, payloads=None, settings=SETTINGS, now=NOW, status=200):
    calls = []
    def request(url, **kwargs):
        calls.append((url, kwargs))
        dataset = urlsplit(url).path.rsplit("/", 1)[1]
        return copy.deepcopy((PAYLOADS if payloads is None else payloads)[dataset]), {}, status
    monkeypatch.setattr(adapter, "_request_json", request)
    return adapter.fetch("eurostat", settings, now=now), calls


def facts(batch):
    return {item["observation"]["subject"]["series_id"]: item["observation"] for item in batch.envelopes
            if item["observation"]["values"]["actual"] is not None}


def test_exact_ea21_definitions_units_periods_and_provenance(monkeypatch):
    batch, calls = execute(monkeypatch)
    assert len(calls) == adapter.request_count(SETTINGS) == 5
    expected = {"EA.HICP.HEADLINE.MOM": "0.6", "EA.HICP.HEADLINE.YOY": "3.8",
                "EA.HICP.CORE.MOM": "0", "EA.HICP.CORE.YOY": "2.5", "EA.GDP.QOQ": "0.4",
                "EA.GDP.YOY": "1.3", "EA.UNEMPLOYMENT.RATE": "6.4",
                "EA.RETAIL.HEADLINE.MOM": "0.1", "EA.INDUSTRIAL.PRODUCTION.MOM": "-0.5"}
    actual = facts(batch)
    assert {key: value["values"]["actual"] for key, value in actual.items()} == expected
    assert actual["EA.GDP.QOQ"]["values"]["actual"] == "0.4"  # Not annualized.
    assert actual["EA.GDP.YOY"]["values"]["previous_reference_period"] == "2026-Q2"
    assert actual["EA.RETAIL.HEADLINE.MOM"]["subject"]["reference_period"] == "2026-08"
    for envelope in batch.envelopes:
        observation = envelope["observation"]
        get_contracts().validate(observation, "observation.schema.json")
        assert sha256(envelope["raw"]) == observation["raw_sha256"]
        assert observation["values"]["forecast"] is None
        assert observation["values"]["published_at"] is None
        assert observation["source"]["source_updated_at"] is None
        assert observation["subject"]["transformation"] == "reported"
        assert observation["subject"]["unit"] == "percent"
    for url, kwargs in calls:
        assert parse_qs(urlsplit(url).query)["geo"] == ["EA21"]
        assert kwargs["headers"] == {"Cache-Control": "no-cache"}
    assert actual[HICP[0]]["subject"]["adjustment"] == "not_adjusted"
    assert actual["EA.GDP.YOY"]["subject"]["adjustment"] == "seasonally_adjusted"


def test_pending_clock_identity_matches_later_fact_and_remains_without_value(monkeypatch):
    batch, _ = execute(monkeypatch)
    scheduled = next(item["observation"] for item in batch.envelopes if item["observation"]["subject"]["series_id"] == "EA.RETAIL.HEADLINE.MOM"
                     and item["observation"]["subject"]["reference_period"] == "2026-09")
    assert scheduled["values"]["actual"] is None
    data = copy.deepcopy(PAYLOADS)
    data["sts_trtu_m"]["value"]["2"] = 0.2
    before, _ = execute(monkeypatch, payloads=data, now=datetime(2026, 11, 6, 9, 59, tzinfo=timezone.utc))
    assert "EA.RETAIL.HEADLINE.MOM" not in facts(before)
    after, _ = execute(monkeypatch, payloads=data, now=datetime(2026, 11, 6, 10, tzinfo=timezone.utc))
    result = facts(after)["EA.RETAIL.HEADLINE.MOM"]
    assert subject_key(result) == subject_key(scheduled)
    assert result["values"]["scheduled_at"] == "2026-11-06T10:00:00Z"
    assert result["values"]["previous"] == "0.1"


def test_previous_requires_adjacent_period_not_last_nonmissing(monkeypatch):
    data = copy.deepcopy(PAYLOADS)
    data["sts_trtu_m"]["value"] = {"0": -0.1, "2": 0}
    batch, _ = execute(monkeypatch, payloads=data, settings={})
    result = facts(batch)["EA.RETAIL.HEADLINE.MOM"]["values"]
    assert result["actual"] == "0"
    assert result["previous"] is None
    assert result["previous_reference_period"] is None


def test_subset_requests_one_dataset_and_only_explicit_selected_dimensions(monkeypatch):
    settings = {"options": {"series_ids": ["EA.GDP.QOQ", "EA.GDP.YOY"]}}
    batch, calls = execute(monkeypatch, settings=settings)
    assert len(calls) == adapter.request_count(settings) == 1
    assert set(facts(batch)) == {"EA.GDP.QOQ", "EA.GDP.YOY"}
    query = parse_qs(urlsplit(calls[0][0]).query)
    assert set(query["unit"]) == {"CLV_PCH_PRE", "CLV_PCH_SM"}


@pytest.mark.parametrize("mutation", [
    lambda data: data["dimension"]["geo"]["category"].update(index={"EU27_2020": 0}),
    lambda data: data["dimension"]["geo"]["category"].update(index={"EA20": 0}),
    lambda data: data["dimension"]["s_adj"]["category"].update(index={"NSA": 0}),
    lambda data: data["dimension"]["unit"]["category"].update(index={"CLV_PCH_PRE": 0, "CP_MEUR": 1}),
    lambda data: data["dimension"]["unit"]["category"].update(index={"CLV_PCH_PRE": 0, "CLV_PCH_SM": 0}),
    lambda data: data.update(size=[1, 2, 1]),
    lambda data: data["dimension"]["time"]["category"].update(index={"2026-Q2": 0, "2026-Q5": 1}),
    lambda data: data["dimension"]["time"]["category"].update(index={"2026-Q2": 0, "2027-Q1": 1}),
    lambda data: data["value"].update({"0": True}),
    lambda data: data["value"].update({"0": float("nan")}),
    lambda data: data["value"].update({"0": "0.6"}),
    lambda data: data["value"].update({"99": 0}),
])
def test_rejects_wrong_population_units_adjustment_indices_periods_and_values(monkeypatch, mutation):
    data = copy.deepcopy(PAYLOADS)
    mutation(data["namq_10_gdp"])
    with pytest.raises(RuntimeError, match="^eurostat_data_invalid$"):
        execute(monkeypatch, payloads=data)


@pytest.mark.parametrize("options", [
    {"series_ids": []}, {"series_ids": ["EA.ECB.DEPOSIT.RATE"]},
    {"series_ids": ["EA.GDP.QOQ", "EA.GDP.QOQ"]},
    {"schedule": [{"series_ids": ["EA.GDP.QOQ"], "reference_period": "2026-10", "scheduled_at": "2026-11-04T10:00:00Z"}]},
    {"schedule": [{"series_ids": ["EA.GDP.QOQ"], "reference_period": "2026-Q4", "scheduled_at": "2026-12-04T10:00:00Z"}]},
    {"schedule": [{"series_ids": HICP, "reference_period": "2026-10", "scheduled_at": "2026-11-04T10:00:00"}]},
    {"schedule": SETTINGS["options"]["schedule"] * 2},
])
def test_invalid_configuration_is_rejected_before_network(monkeypatch, options):
    def reject(*args, **kwargs):
        pytest.fail("Invalid configuration made a request")
    monkeypatch.setattr(adapter, "_request_json", reject)
    with pytest.raises(ValueError, match="^invalid_eurostat_configuration$"):
        adapter.fetch("eurostat", {"options": options}, now=NOW)


def test_transport_failure_and_non200_are_sanitized(monkeypatch):
    def request(*args, **kwargs):
        raise RuntimeError("private transport details")
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(RuntimeError, match="^eurostat_fetch_failed$"):
        adapter.fetch("eurostat", {}, now=NOW)
    with pytest.raises(RuntimeError, match="^eurostat_data_invalid$"):
        execute(monkeypatch, status=202)
