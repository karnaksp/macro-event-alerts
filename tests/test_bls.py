"""Synthetic official-series API payloads; unit tests never use real sockets."""
import copy
from datetime import datetime, timezone
import socket

import pytest

import macro_event_alerts.bls as adapter
from macro_event_alerts.domain import sha256, subject_key
from macro_event_alerts.validation import get_contracts

NOW = datetime(2026, 10, 30, 13, tzinfo=timezone.utc)
SETTINGS = {"adapter": "bls_eci", "options": {"schedule": [
    {"reference_period": "2026-Q3", "scheduled_at": "2026-10-30T12:30:00Z"},
    {"reference_period": "2026-Q4", "scheduled_at": "2027-01-29T13:30:00Z"},
    {"reference_period": "2027-Q1", "scheduled_at": "2027-04-30T12:30:00Z"},
]}}
PAYLOAD = {"status": "REQUEST_SUCCEEDED", "message": [], "Results": {"series": [
    {"seriesID": "CIS1010000000000Q", "data": [
        {"year": "2026", "period": "Q03", "periodName": "3rd Quarter", "latest": "true", "value": "0.8", "footnotes": [{}]},
        {"year": "2026", "period": "Q02", "periodName": "2nd Quarter", "value": "0.9", "footnotes": [{}]},
        {"year": "2026", "period": "Q01", "value": "0.9", "footnotes": [{}]},
        {"year": "2025", "period": "Q04", "value": "0.7", "footnotes": [{}]},
    ]}
]}}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("BLS unit test attempted a real socket")
    monkeypatch.setattr(socket, "socket", reject)


def execute(monkeypatch, *, payload=None, settings=SETTINGS, now=NOW, status=200):
    calls = []
    def request(url, **kwargs):
        calls.append((url, kwargs))
        return copy.deepcopy(PAYLOAD if payload is None else payload), {}, status
    monkeypatch.setattr(adapter, "_request_json", request)
    return adapter.fetch("bls", settings, now=now), calls


def test_official_quarterly_series_preserves_values_periods_and_provenance(monkeypatch):
    batch, calls = execute(monkeypatch)
    assert len(calls) == 1
    assert calls[0][0] == adapter.API_URL
    assert calls[0][1]["headers"]["Cache-Control"] == "no-cache"
    assert len(batch.envelopes) == 3
    for envelope in batch.envelopes:
        observation = envelope["observation"]
        get_contracts().validate(observation, "observation.schema.json")
        assert sha256(envelope["raw"]) == observation["raw_sha256"]
        assert observation["subject"]["adjustment"] == "seasonally_adjusted"
        assert observation["subject"]["series_id"] == "US.ECI.QOQ"
        assert observation["values"]["forecast"] is None
        assert observation["values"]["published_at"] is None
        assert observation["source"]["source_updated_at"] is None
    result = batch.envelopes[0]["observation"]
    assert result["subject"]["reference_period"] == "2026-Q3"
    assert result["values"]["actual"] == "0.8"
    assert result["values"]["previous"] == "0.9"
    assert result["values"]["previous_reference_period"] == "2026-Q2"
    assert result["values"]["scheduled_at"] == "2026-10-30T12:30:00Z"
    assert result["source"]["source_url"] == adapter.API_URL


def test_explicit_calendar_clocks_keep_dst_and_identity_matches_later_result(monkeypatch):
    batch, _ = execute(monkeypatch)
    fourth, first = [item["observation"] for item in batch.envelopes[1:]]
    assert fourth["values"]["scheduled_at"] == "2027-01-29T13:30:00Z"
    assert first["values"]["scheduled_at"] == "2027-04-30T12:30:00Z"
    payload = copy.deepcopy(PAYLOAD)
    payload["Results"]["series"][0]["data"].insert(0, {"year": "2026", "period": "Q04", "value": "0.6"})
    later, _ = execute(monkeypatch, payload=payload, now=datetime(2027, 1, 29, 14, tzinfo=timezone.utc))
    assert subject_key(fourth) == subject_key(later.envelopes[0]["observation"])


def test_result_before_verified_release_clock_remains_scheduled(monkeypatch):
    before, _ = execute(monkeypatch, now=datetime(2026, 10, 30, 12, 29, 59, tzinfo=timezone.utc))
    value = before.envelopes[0]["observation"]["values"]
    assert value["publication_status"] == "scheduled"
    assert value["actual"] is None
    at, _ = execute(monkeypatch, now=datetime(2026, 10, 30, 12, 30, tzinfo=timezone.utc))
    assert at.envelopes[0]["observation"]["values"]["actual"] == "0.8"


def test_stale_api_keeps_overdue_calendar_entry_without_reusing_previous(monkeypatch):
    payload = copy.deepcopy(PAYLOAD)
    payload["Results"]["series"][0]["data"].pop(0)
    batch, _ = execute(monkeypatch, payload=payload)
    published, overdue = [item["observation"] for item in batch.envelopes[:2]]
    assert published["subject"]["reference_period"] == "2026-Q2"
    assert published["values"]["actual"] == "0.9"
    assert published["values"]["scheduled_at"] is None
    assert overdue["subject"]["reference_period"] == "2026-Q3"
    assert overdue["values"]["actual"] is None
    assert overdue["values"]["scheduled_at"] == "2026-10-30T12:30:00Z"


def test_previous_requires_immediately_preceding_quarter_and_zero_is_valid(monkeypatch):
    payload = copy.deepcopy(PAYLOAD)
    payload["Results"]["series"][0]["data"].pop(1)
    payload["Results"]["series"][0]["data"][0]["value"] = "0.0"
    batch, _ = execute(monkeypatch, payload=payload)
    value = batch.envelopes[0]["observation"]["values"]
    assert value["actual"] == "0"
    assert value["previous"] is None
    assert value["previous_reference_period"] is None


def test_does_not_depend_on_response_order_or_latest_flag(monkeypatch):
    payload = copy.deepcopy(PAYLOAD)
    payload["Results"]["series"][0]["data"].reverse()
    batch, _ = execute(monkeypatch, payload=payload)
    assert batch.envelopes[0]["observation"]["subject"]["reference_period"] == "2026-Q3"
    payload["Results"] = [payload["Results"]]
    batch, _ = execute(monkeypatch, payload=payload)
    assert batch.envelopes[0]["observation"]["values"]["actual"] == "0.8"


@pytest.mark.parametrize("change", [
    lambda p: p.update(status="REQUEST_FAILED"),
    lambda p: p.update(Results={}),
    lambda p: p["Results"]["series"][0].update(seriesID="CIS1020000000000Q"),
    lambda p: p["Results"]["series"][0].update(data=[]),
    lambda p: p["Results"]["series"].append(copy.deepcopy(p["Results"]["series"][0])),
    lambda p: p["Results"]["series"][0]["data"].append(copy.deepcopy(p["Results"]["series"][0]["data"][0])),
    lambda p: p["Results"]["series"][0]["data"][0].update(period="M09"),
    lambda p: p["Results"]["series"][0]["data"][0].update(period="Q05"),
    lambda p: p["Results"]["series"][0]["data"][0].update(year="2027"),
    lambda p: p["Results"]["series"][0]["data"][0].update(value="NaN"),
    lambda p: p["Results"]["series"][0]["data"][0].update(value="-"),
    lambda p: p["Results"]["series"][0]["data"][0].update(value=0.8),
])
def test_wrong_measure_period_bad_values_duplicate_or_future_data_fail_closed(monkeypatch, change):
    payload = copy.deepcopy(PAYLOAD)
    change(payload)
    with pytest.raises(RuntimeError, match="^bls_data_invalid$"):
        execute(monkeypatch, payload=payload)


@pytest.mark.parametrize("rows", [
    [{"reference_period": "2026-Q5", "scheduled_at": "2026-10-30T12:30:00Z"}],
    [{"reference_period": "2026-Q3", "scheduled_at": "2026-10-30T12:30:00"}],
    [{"reference_period": "2026-Q3", "scheduled_at": None}],
    [{"reference_period": "2026-Q3", "scheduled_at": "2026-08-30T12:30:00Z"}],
    [SETTINGS["options"]["schedule"][0], SETTINGS["options"]["schedule"][0]],
    [{"reference_period": "2026-Q3"}],
])
def test_invalid_calendar_rejected_before_network(monkeypatch, rows):
    def request(url, **kwargs):
        pytest.fail("invalid provider config attempted a request")
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(ValueError, match="^invalid_eci_schedule$"):
        adapter.fetch("bls", {"options": {"schedule": rows}}, now=NOW)


def test_transport_failure_does_not_leak_exception(monkeypatch):
    def request(url, **kwargs):
        raise RuntimeError("unexpected private diagnostic")
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(RuntimeError, match="^bls_fetch_failed$"):
        adapter.fetch("bls", SETTINGS, now=NOW)


def test_naive_clock_rejected_before_network(monkeypatch):
    def request(url, **kwargs):
        pytest.fail("invalid provider clock attempted a request")
    monkeypatch.setattr(adapter, "_request_json", request)
    with pytest.raises(ValueError, match="timezone"):
        adapter.fetch("bls", SETTINGS, now=NOW.replace(tzinfo=None))


def test_unexpected_http_status_fails_closed(monkeypatch):
    with pytest.raises(RuntimeError, match="^bls_data_invalid$"):
        execute(monkeypatch, status=304)
