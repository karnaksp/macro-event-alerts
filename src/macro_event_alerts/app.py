"""Finite JSONL replay with a logical clock and durable dry-run outbox."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Callable, TextIO
from uuid import uuid4

from .config import load_config
from .domain import canonical, instant, sha256, subject_key, utc
from .engine import detect, evaluate_rule, release_event
from .render import render
from .release_watch import duplicate_release, first_watched_release, release_conflict
from .storage import Store
from .validation import Contracts, ContractError, get_contracts


def _stale(previous: dict, observation: dict) -> str | None:
    if instant(observation["observed_at"]) < instant(previous["observed_at"]):
        return "older_observation"
    old, new = previous["source"], observation["source"]
    a, b = old["source_revision"], new["source_revision"]
    changed = previous["values"] != observation["values"]
    revision_orders = a is not None and b is not None and a.isdecimal() and b.isdecimal()
    if revision_orders:
        if int(b) < int(a):
            return "older_source_revision"
        if int(a) == int(b) and changed:
            return "conflicting_source_revision"
    a, b = old["source_updated_at"], new["source_updated_at"]
    if not revision_orders and a is not None and b is not None and instant(b) < instant(a):
        return "older_source_timestamp"
    if changed and instant(observation["observed_at"]) <= instant(previous["observed_at"]):
        return "nonmonotonic_observation_change"
    if observation["subject"]["kind"] == "macro":
        if previous["values"]["actual"] is not None and observation["values"]["actual"] is None:
            return "published_actual_removed"
    return None


def _subscription(store: Store, rule: dict, config: dict, at: str) -> dict:
    version = sha256(rule)
    # P1 deliberately does not load .env or private destinations.
    if config["telegram"]["dry_run"]:
        destination = "dry-run:" + config["telegram"]["chat_id_env"] + ":" + (config["telegram"]["message_thread_id_env"] or "")
    else:
        from .config import telegram_environment
        _, chat, topic = telegram_environment(config)
        destination = "telegram:" + chat + ":" + (topic or "")
    identity = sha256({"rule_id": rule["id"], "version": version, "destination": destination})
    store.conn.execute("INSERT OR IGNORE INTO subscriptions VALUES(?,?,?,?,?)",
                       (identity, rule["id"], version, destination, at))
    return dict(store.conn.execute("SELECT * FROM subscriptions WHERE subscription_id=?", (identity,)).fetchone())


def _new_official_period(store: Store, observation: dict, provider: dict) -> bool:
    """A new explicit period after a live baseline is a release, even without a calendar.

    This does not turn a provider's first current value into a historical alert.
    Vendor calendars with unknown periods cannot use this path.
    """
    subject = observation["subject"]
    adapter = provider["adapter"]
    if (subject["kind"] != "macro" or observation["values"]["actual"] is None
            or adapter not in {"cbr_web", "bls_macro", "eurostat", "bea", "fed", "ecb", "boe"}):
        return False
    if adapter == "cbr_web" and subject["series_id"] != "RU.CPI.HEADLINE.YOY":
        return False
    period = subject["reference_period"]
    observed = instant(observation["observed_at"])
    if subject["frequency"] == "quarterly":
        match = re.fullmatch(r"(\d{4})-Q([1-4])", period)
        valid = bool(match and (int(match[1]), int(match[2])) <= (observed.year, (observed.month - 1) // 3 + 1))
    elif subject["frequency"] == "meeting":
        valid = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", period) and period <= observed.date().isoformat())
    else:
        valid = bool(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period) and period <= observation["observed_at"][:7])
    if not valid:
        return False
    fields = ("country", "currency", "series_id", "frequency", "adjustment", "unit", "scale", "transformation")
    prior = []
    for row in store.conn.execute("""SELECT o.body_json FROM subject_state s JOIN observations o
        ON o.observation_id=s.observation_id WHERE o.provider_id=? AND o.accepted=1""", (observation["source"]["provider_id"],)):
        item = json.loads(row[0])
        if (item["subject"]["kind"] == "macro" and all(item["subject"][key] == subject[key] for key in fields)
                and item["values"]["actual"] is not None):
            prior.append(item)
    return bool(prior) and period > max(item["subject"]["reference_period"] for item in prior)


def _ingest(store: Store, config: dict, contracts: Contracts, envelope: dict, *, now=None) -> tuple[list[dict], str | None]:
    observation = envelope["observation"]
    contracts.validate(observation, "observation.schema.json")
    raw = envelope["raw"]
    if sha256(raw) != observation["raw_sha256"]:
        raise ContractError("raw_sha256 does not match raw response")
    provider_id = observation["source"]["provider_id"]
    provider = config["providers"].get(provider_id)
    if not provider or not provider["enabled"]:
        raise ContractError("observation provider is disabled or absent")
    existing = store.conn.execute("SELECT body_json FROM observations WHERE observation_id=?", (observation["observation_id"],)).fetchone()
    if existing:
        if canonical(observation) != existing[0]:
            raise ContractError("observation_id conflicts with saved content")
        return [], "duplicate_observation"
    key = subject_key(observation)
    state = store.previous(key)
    previous = json.loads(state["body_json"]) if state else None
    reason = _stale(previous, observation) if previous and not observation["is_backfill"] else None
    if reason:
        raise ContractError(reason)
    accepted = not observation["is_backfill"]
    store.conn.execute("INSERT OR IGNORE INTO raw_responses VALUES(?,?)", (observation["raw_sha256"], canonical(raw)))
    store.conn.execute("INSERT INTO observations VALUES(?,?,?,?,?,?)", (
        observation["observation_id"], key, provider_id, observation["observed_at"], int(accepted), canonical(observation)))
    if not accepted:
        return [], "backfill"
    changed = previous is None or previous["values"] != observation["values"]
    version = (state["state_version"] if state else 0) + int(changed)
    original_id = state["original_release_event_id"] if state else None
    events = detect(previous, observation, state_version=version, original_release_event_id=original_id) if changed else []
    if previous is None and (_new_official_period(store, observation, provider)
                             or first_watched_release(store, config, observation)):
        events = [release_event(observation, version)]
    for event in events:
        try:
            contracts.validate(event, "event.schema.json")
        except ContractError as exc:
            raise RuntimeError("detector generated an invalid event; transaction rolled back") from exc
        store.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (
            event["event_id"], event["event_type"], key, version, event["observed_at"], canonical(event)))
        if event["event_type"] == "macro.release":
            original_id = event["event_id"]
    store.conn.execute("""INSERT INTO subject_state VALUES(?,?,?,?) ON CONFLICT(subject_key)
        DO UPDATE SET observation_id=excluded.observation_id,state_version=excluded.state_version,
        original_release_event_id=excluded.original_release_event_id""", (key, observation["observation_id"], version, original_id))
    diagnostics = []
    rule_events = events
    if observation["subject"]["kind"] == "scenario" and not events:
        # A fresh unchanged quote can complete a comparison window after the price moved.
        latest = store.conn.execute(
            "SELECT body_json FROM events WHERE subject_key=? AND event_type=? ORDER BY rowid DESC LIMIT 1",
            (key, "scenario.probability_changed"),
        ).fetchone()
        if latest:
            rule_events = [json.loads(latest[0])]
    eval_now = now or instant(observation["observed_at"])
    if rule_events and observation["subject"]["kind"] == "scenario":
        max_lookback = max(
            (r["comparison_window_seconds"] + r["max_observation_age_seconds"]
             for r in config["rules"]
             if r["enabled"] and observation["subject"]["contract_id"] in r["contract_ids"]),
            default=0,
        )
        history = (
            store.history(key, since=utc(eval_now - timedelta(seconds=max_lookback + 86400)))
            if max_lookback > 0
            else []
        )
    else:
        history = []
    for rule in config["rules"]:
        if not rule["enabled"]:
            continue
        subscription = _subscription(store, rule, config, observation["observed_at"])
        last = store.conn.execute("SELECT max(created_at) FROM outbox WHERE subscription_id=?", (subscription["subscription_id"],)).fetchone()[0]
        for event in rule_events:
            context, why = evaluate_rule(rule, event, observation, history, now=eval_now,
                                         last_alert_at=last, activated_at=subscription["activated_at"])
            if context is None:
                diagnostics.append({"rule_id": rule["id"], "event_id": event["event_id"], "reason": why})
                continue
            if duplicate_release(store, rule, event, subscription["destination"]):
                diagnostics.append({"rule_id": rule["id"], "event_id": event["event_id"], "reason": "release_already_queued"})
                continue
            context["rule_version"] = subscription["rule_version"]
            context["message_format"] = "HTML"
            context.update(release_conflict(store, rule, event, subscription["destination"]))
            inserted = store.conn.execute("INSERT OR IGNORE INTO outbox(outbox_id,event_id,subscription_id,destination,status,evaluation_json,message_text,created_at,delivery_mode) VALUES(?,?,?,?,?,?,?,?,?)", (
                str(uuid4()), event["event_id"], subscription["subscription_id"], subscription["destination"],
                "pending", canonical(context), render(event, context, dry_run=config["telegram"]["dry_run"]), observation["observed_at"],
                "dry_run" if config["telegram"]["dry_run"] else "telegram"))
            if inserted.rowcount:
                last = observation["observed_at"]
    return diagnostics, None


def drain_outbox(store: Store, output: TextIO) -> int:
    rows = store.conn.execute("SELECT outbox_id,event_id,message_text FROM outbox WHERE status='pending' AND delivery_mode='dry_run' ORDER BY rowid").fetchall()
    for row in rows:
        # Stdout can duplicate if interrupted after writing but before marking the row.
        output.write(json.dumps({"type": "dry_run", "event_id": row["event_id"], "message": row["message_text"]}, ensure_ascii=False) + "\n")
        output.flush()
        with store.transaction():
            store.conn.execute("UPDATE outbox SET status='dry_run' WHERE outbox_id=?", (row["outbox_id"],))
    return len(rows)


def replay_file(config_path: Path | str, fixture_path: Path | str, *, state_path: Path | str | None = None,
                stop_after: int | None = None, drain: bool = True, output: TextIO | None = None,
                before_commit: Callable[[], None] | None = None, _store: Store | None = None, _config: dict | None = None) -> dict:
    config = _config if _config is not None else load_config(config_path, state_path=state_path)
    if not config["telegram"]["dry_run"]:
        raise ContractError("replay requires dry_run=true")
    contracts = get_contracts()
    content = Path(fixture_path).read_bytes()
    fixture_key = hashlib.sha256(content).hexdigest()
    stream = output if output is not None else sys.stdout
    processed = skipped = quarantined = 0
    diagnostics = []
    with (nullcontext(_store) if _store is not None else Store(config["service"]["state_path"])) as store:
        for number, line in enumerate(content.decode("utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                envelope = json.loads(line)
                observation = envelope.get("observation", {})
                provider = observation.get("source", {}).get("provider_id", "_invalid")
                if not isinstance(provider, str):
                    provider = "_invalid"
            except (json.JSONDecodeError, AttributeError):
                envelope = {"invalid_line": number}
                observation, provider = {}, "_invalid"
            if store.checkpoint(provider, fixture_key) >= number:
                skipped += 1
                continue
            if stop_after is not None and processed >= stop_after:
                break
            with store.transaction():
                # Savepoint ensures malformed data cannot leave raw/observation/event fragments.
                store.conn.execute("SAVEPOINT ingest")
                try:
                    if "observation" not in envelope or "raw" not in envelope:
                        raise ContractError("fixture line requires raw and observation")
                    info, why = _ingest(store, config, contracts, envelope)
                    diagnostics.extend(info)
                    if why:
                        diagnostics.append({"line": number, "reason": why})
                    store.conn.execute("RELEASE ingest")
                except (ContractError, KeyError, TypeError, ValueError) as exc:
                    store.conn.execute("ROLLBACK TO ingest")
                    store.conn.execute("RELEASE ingest")
                    reason = str(exc) if isinstance(exc, ContractError) else "invalid_observation_structure"
                    store.conn.execute("INSERT INTO quarantine(reason,body_json,observed_at) VALUES(?,?,?)", (
                        reason, canonical(envelope), observation.get("observed_at") if isinstance(observation, dict) else None))
                    quarantined += 1
                    diagnostics.append({"line": number, "reason": reason})
                store.advance(provider, fixture_key, number)
                if before_commit is not None:
                    before_commit()
            processed += 1
        if drain:
            drain_outbox(store, stream)
        return {**store.status(), "processed": processed, "skipped": skipped, "quarantined": quarantined, "diagnostics": diagnostics}
