"""Offline JSON Schema validation shared by runtime and contract checks."""
from __future__ import annotations

import json
from functools import lru_cache
from urllib.parse import urlsplit
from pathlib import Path
from decimal import Decimal
from datetime import datetime, timezone
import re

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from .domain import subject_key, instant


FORMAT_CHECKER = FormatChecker()


@FORMAT_CHECKER.checks("uri", raises=ValueError)
def _uri(value):
    if not isinstance(value, str):
        return True
    parts = urlsplit(value)
    return bool(parts.scheme and parts.netloc) and not any(char.isspace() for char in value)


class ContractError(ValueError):
    pass


def semantics(data: dict) -> list[str]:
    """Only static invariants; no baseline, network, database or delivery checks."""
    errors = []
    observed = instant(data["observed_at"])
    source_time = data["source"]["source_updated_at"]
    if source_time is not None and instant(source_time) > observed:
        errors.append("source_updated_at cannot follow observed_at")
    publication = (data.get("payload", {}) if "event_type" in data else data.get("values", {})).get("published_at")
    if publication is not None and instant(publication) > observed:
        errors.append("published_at cannot follow observed_at")
    if "event_type" not in data:
        if data.get("subject", {}).get("kind") == "scenario":
            values = data["values"]
            if instant(values["sample_at"]) > instant(data["observed_at"]):
                errors.append("sample_at cannot follow observed_at")
            bid, ask = values["best_bid"], values["best_ask"]
            if bid is not None and ask is not None:
                if Decimal(bid) > Decimal(ask):
                    errors.append("best_bid cannot exceed best_ask")
                if data["subject"]["price_basis"] == "midpoint":
                    if Decimal(values["probability"]) != (Decimal(bid) + Decimal(ask)) / 2:
                        errors.append("midpoint observation must match current book")
            elif data["subject"]["price_basis"] == "midpoint":
                errors.append("midpoint observation requires both book sides")
        return errors
    if data["subject_key"] != subject_key(data):
        errors.append("subject_key does not match canonical identity")
    payload = data["payload"]
    event_type = data["event_type"]
    if event_type == "macro.delayed":
        if int((observed - instant(payload["scheduled_at"])).total_seconds()) != payload["delay_seconds"]:
            errors.append("delay_seconds must match observed_at minus scheduled_at")
    if event_type in ("macro.forecast_changed", "scenario.probability_changed"):
        if Decimal(payload["before"]) == Decimal(payload["after"]):
            errors.append("change event has equal before and after")
    if event_type == "macro.revised":
        if Decimal(payload["before_actual"]) == Decimal(payload["after_actual"]):
            errors.append("revision has equal before_actual and after_actual")
    if "before_observed_at" in payload:
        before = instant(payload["before_observed_at"])
        after = instant(payload["after_observed_at"])
        if before >= after:
            errors.append("before_observed_at must precede after_observed_at")
        if after != instant(data["observed_at"]):
            errors.append("event observed_at must match after_observed_at")
    if event_type == "scenario.probability_changed":
        expected_pp = (Decimal(payload["after"]) - Decimal(payload["before"])) * 100
        if Decimal(payload["delta_pp"]) != expected_pp:
            errors.append("delta_pp must equal (after - before) * 100")
        for prefix in ("before", "after"):
            if instant(payload[f"{prefix}_sample_at"]) > instant(payload[f"{prefix}_observed_at"]):
                errors.append(f"{prefix}_sample_at cannot follow observation")
        bid, ask = payload["best_bid"], payload["best_ask"]
        if bid is not None and ask is not None:
            if Decimal(bid) > Decimal(ask):
                errors.append("best_bid cannot exceed best_ask")
            if data["subject"]["price_basis"] == "midpoint":
                if Decimal(payload["after"]) != (Decimal(bid) + Decimal(ask)) / 2:
                    errors.append("midpoint must match current book")
        elif data["subject"]["price_basis"] == "midpoint":
            errors.append("midpoint requires both book sides")
    return errors


def config_semantics(config: dict) -> list[str]:
    errors = []
    known = set(config["providers"])
    seen = set()
    for provider_id, provider in config["providers"].items():
        if provider["adapter"] in {"mql5_web", "cbr_web"} and not provider["experimental"]:
            errors.append(f"{provider['adapter']} must be experimental: {provider_id}")
        if provider["adapter"] == "bls_eci":
            schedule = provider["options"].get("schedule")
            if (not isinstance(schedule, list) or not schedule
                    or any(not isinstance(item, dict) or set(item) != {"reference_period", "scheduled_at"}
                           or not isinstance(item["reference_period"], str)
                           or not re.fullmatch(r"\d{4}-Q[1-4]", item["reference_period"])
                           for item in schedule)):
                errors.append(f"BLS requires an explicit verified release schedule: {provider_id}")
            else:
                try:
                    from .bls import _schedule
                    _schedule(provider)
                    dates = [instant(item["scheduled_at"]) for item in schedule]
                    if len(set(item["reference_period"] for item in schedule)) != len(schedule) or len(set(dates)) != len(dates):
                        raise ValueError("duplicate schedule")
                except (ValueError, TypeError, AttributeError):
                    errors.append(f"invalid BLS release schedule: {provider_id}")
            if provider["daily_request_budget"] > 25:
                errors.append(f"unregistered BLS daily request budget must not exceed 25: {provider_id}")
        if provider["adapter"] == "bls_macro":
            try:
                from .bls import _macro_schedule
                _, schedule = _macro_schedule(provider)
                if not any(schedule.values()):
                    raise ValueError("missing schedule")
            except (ValueError, TypeError, KeyError, AttributeError):
                errors.append(f"invalid BLS macro series or release schedule: {provider_id}")
        if provider["adapter"] == "eurostat":
            try:
                from .eurostat import _schedule, request_count
                request_count(provider)
                _schedule(provider)
            except (ValueError, TypeError, KeyError, AttributeError):
                errors.append(f"invalid Eurostat series or release schedule: {provider_id}")
        if provider["adapter"] in {"bea", "fed", "ecb", "boe"}:
            try:
                from .official_us import scheduled_envelopes
                if provider["adapter"] == "ecb":
                    from . import ecb as module
                    country, currency = "EA", "EUR"
                elif provider["adapter"] == "boe":
                    from . import boe as module
                    country, currency = "GB", "GBP"
                else:
                    from .official_us import _adapter
                    module = _adapter(provider)
                    country, currency = "US", "USD"
                scheduled_envelopes(provider_id, provider, now=datetime(1970, 1, 1, tzinfo=timezone.utc),
                                    definitions=module.DEFINITIONS, source_url=module.SCHEDULE_URL,
                                    existing=[], country=country, currency=currency)
            except (ValueError, TypeError, KeyError, AttributeError):
                errors.append(f"invalid official release schedule: {provider_id}")
    if sum(p["daily_request_budget"] for p in config["providers"].values()
           if p["enabled"] and p["adapter"] in {"bls_eci", "bls_macro"}) > 25:
        errors.append("combined unregistered BLS daily request budget must not exceed 25")
    for rule in config["rules"]:
        if rule["id"] in seen:
            errors.append(f"duplicate rule ID: {rule['id']}")
        seen.add(rule["id"])
        if not set(rule["provider_ids"]) <= known:
            errors.append(f"unknown provider in rule: {rule['id']}")
        scenario = any(t.startswith("scenario.") for t in rule["event_types"])
        macro = any(t.startswith("macro.") for t in rule["event_types"])
        if scenario and macro:
            errors.append(f"mixed macro/scenario rule: {rule['id']}")
        if scenario and (not rule["contract_ids"] or rule["series_ids"]):
            errors.append(f"scenario rule requires only contract IDs: {rule['id']}")
        if macro and (not rule["series_ids"] or rule["contract_ids"]):
            errors.append(f"macro rule requires only series IDs: {rule['id']}")
        if scenario and (rule["min_change_pp"] is None or Decimal(rule["min_change_pp"]) <= 0):
            errors.append(f"scenario threshold must be positive: {rule['id']}")
        if macro and rule["min_change_pp"] is not None:
            errors.append(f"macro threshold in pp is unsupported: {rule['id']}")
        if rule.get("deduplicate_releases") and (not macro or "macro.release" not in rule["event_types"]):
            errors.append(f"release deduplication requires a macro.release rule: {rule['id']}")
        if ("macro.delayed" in rule["event_types"]) != (rule.get("delay_alert_seconds") is not None):
            errors.append(f"macro.delayed requires delay_alert_seconds and vice versa: {rule['id']}")
        if rule.get("delay_alert_seconds") is not None and not rule.get("deduplicate_releases"):
            errors.append(f"delay watch requires explicit release deduplication: {rule['id']}")
        if rule["enabled"]:
            if any(not config["providers"][p]["enabled"] for p in rule["provider_ids"] if p in known):
                errors.append(f"enabled rule uses disabled provider: {rule['id']}")
            if any("REPLACE_" in c for c in rule["contract_ids"]):
                errors.append(f"enabled rule uses placeholder contract: {rule['id']}")
    return errors



class Contracts:
    def __init__(self, directory: Path | None = None):
        if directory is None:
            packaged = Path(__file__).parent / "contracts/v1"
            directory = packaged if packaged.is_dir() else Path(__file__).resolve().parents[2] / "contracts/v1"
        self.schemas = {}
        registry = Registry()
        for path in sorted(directory.glob("*.schema.json")):
            schema = json.loads(path.read_text())
            self.schemas[path.name] = schema
            registry = registry.with_resource(schema["$id"], Resource.from_contents(schema))
        self.validators = {
            name: Draft202012Validator(schema, registry=registry, format_checker=FORMAT_CHECKER)
            for name, schema in self.schemas.items()
        }

    def validate(self, data: dict, schema_name: str) -> None:
        errors = list(self.validators[schema_name].iter_errors(data))
        if errors:
            # Values from inputs never appear in diagnostics (they may contain credentials).
            error = errors[0]
            location = ".".join(str(p) for p in error.absolute_path) or "root"
            raise ContractError(f"{schema_name}: {location} failed {error.validator}")
        details = config_semantics(data) if schema_name == "config.schema.json" else semantics(data)
        if details:
            raise ContractError("; ".join(details))


@lru_cache(maxsize=1)
def get_contracts() -> Contracts:
    """Compile bundled schemas once; schema correctness is checked by CI."""
    return Contracts()
