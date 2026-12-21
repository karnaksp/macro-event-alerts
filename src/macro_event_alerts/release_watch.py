"""Opt-in notification correlation and overdue-release checks; source facts stay separate."""
from __future__ import annotations

import json
from decimal import Decimal
from uuid import uuid4

from .domain import canonical, instant, subject_key, utc
from .engine import delayed_event
from .render import render


def equivalent_transformation(a: dict, b: dict) -> bool:
    if a["transformation"] == b["transformation"]:
        return True
    # These exact canonical metrics have the same meaning when computed from
    # their verified official levels. Never treat arbitrary transforms as peers.
    series = a["series_id"]
    derived = None
    if series in {f"US.{family}.{kind}.{change}" for family in ("CPI", "PPI")
                  for kind in ("HEADLINE", "CORE") for change in ("MOM", "YOY")}:
        derived = {"MOM": "index_to_mom", "YOY": "index_to_yoy"}.get(series.rsplit(".", 1)[-1])
    elif series == "US.AHE.MOM":
        derived = "index_to_mom"
    elif series == "US.AHE.YOY":
        derived = "index_to_yoy"
    elif series == "US.NFP.CHANGE":
        derived = "level_to_change"
    elif series == "US.FED.TARGET.MIDPOINT":
        derived = "range_to_midpoint"
    return derived is not None and {a["transformation"], b["transformation"]} == {"reported", derived}


def same_release(left: dict, right: dict) -> bool:
    """Correlate only explicitly configured peers with the same metric and release clock."""
    a, b = left["subject"], right["subject"]
    if a["kind"] != "macro" or b["kind"] != "macro":
        return False
    fields = ("country", "currency", "series_id", "frequency", "unit", "scale")
    if any(a[field] != b[field] for field in fields):
        return False
    if not equivalent_transformation(a, b):
        return False
    for field in ("reference_period", "adjustment"):
        if a[field] != "unknown" and b[field] != "unknown" and a[field] != b[field]:
            return False
    av = left.get("values", left.get("payload", {})).get("scheduled_at")
    bv = right.get("values", right.get("payload", {})).get("scheduled_at")
    return bool(av and bv and instant(av) == instant(bv))


def _notified_values(store, rule: dict, event: dict, destination: str):
    seen = set()
    rows = store.conn.execute("""SELECT v.body_json FROM outbox o JOIN events e ON e.event_id=o.event_id
        JOIN observations v ON v.observation_id=json_extract(e.body_json,'$.observation_id')
        WHERE o.destination=? AND e.event_type IN ('macro.release','macro.revised') ORDER BY o.rowid DESC""", (destination,))
    for row in rows:
        previous = json.loads(row[0])
        provider = previous["source"]["provider_id"]
        if provider not in seen and provider in rule["provider_ids"] and same_release(previous, event):
            seen.add(provider)
            yield previous


def duplicate_release(store, rule: dict, event: dict, destination: str) -> bool:
    if not rule.get("deduplicate_releases") or event["event_type"] != "macro.release":
        return False
    return any(Decimal(previous["values"]["actual"]) == Decimal(event["payload"]["actual"])
               for previous in _notified_values(store, rule, event, destination))


def release_conflict(store, rule: dict, event: dict, destination: str) -> dict:
    if not rule.get("deduplicate_releases") or event["event_type"] != "macro.release":
        return {}
    for previous in _notified_values(store, rule, event, destination):
        if Decimal(previous["values"]["actual"]) != Decimal(event["payload"]["actual"]):
            return {"conflicting_actual": previous["values"]["actual"], "conflicting_source": previous["source"]}
    return {}


def first_watched_release(store, config: dict, observation: dict) -> bool:
    """A provider's first success can complete a release already watched before its due time."""
    from .app import _subscription

    values = observation["values"]
    if observation["subject"]["kind"] != "macro" or values["actual"] is None or not values["scheduled_at"]:
        return False
    due = instant(values["scheduled_at"])
    if instant(observation["observed_at"]) < due:
        return False
    peers = [json.loads(row[0]) for row in store.conn.execute("""SELECT o.body_json FROM subject_state s
        JOIN observations o ON o.observation_id=s.observation_id WHERE o.accepted=1""")]
    for rule in config["rules"]:
        if (not rule["enabled"] or not rule.get("deduplicate_releases") or "macro.release" not in rule["event_types"]
                or observation["source"]["provider_id"] not in rule["provider_ids"]
                or observation["subject"]["series_id"] not in rule["series_ids"]):
            continue
        subscription = _subscription(store, rule, config, observation["observed_at"])
        if instant(subscription["activated_at"]) > due:
            continue
        matching = [peer for peer in peers if peer["source"]["provider_id"] in rule["provider_ids"] and same_release(peer, observation)]
        if any(peer["values"]["actual"] is not None and Decimal(peer["values"]["actual"]) == Decimal(values["actual"]) for peer in matching):
            continue
        for peer in matching:
            if store.has_observation_before(
                subject_key(peer),
                due,
                lambda item: item["values"]["publication_status"] == "scheduled" and same_release(item, observation),
            ):
                return True
    return False


def check_release_delays(store, config: dict, contracts, *, now) -> int:
    # Imported here to keep ingestion independent of the timer's persistence orchestration.
    from .app import _subscription

    queued = 0
    with store.transaction():
        rows = store.conn.execute("""SELECT s.state_version,o.body_json FROM subject_state s
            JOIN observations o ON o.observation_id=s.observation_id WHERE o.accepted=1""").fetchall()
        current = [(version, json.loads(body)) for version, body in rows]
        for rule in config["rules"]:
            threshold = rule.get("delay_alert_seconds")
            if not rule["enabled"] or threshold is None:
                continue
            subscription = _subscription(store, rule, config, utc(now))
            peers = [(v, o) for v, o in current if o["subject"]["kind"] == "macro"
                     and o["source"]["provider_id"] in rule["provider_ids"]
                     and o["subject"]["series_id"] in rule["series_ids"] and instant(o["observed_at"]) <= now]
            peers.sort(key=lambda pair: rule["provider_ids"].index(pair[1]["source"]["provider_id"]))
            prior_jobs = None
            for version, observation in peers:
                values = observation["values"]
                scheduled = values["scheduled_at"]
                if values["publication_status"] != "scheduled" or not scheduled:
                    continue
                due = instant(scheduled)
                if (now - due).total_seconds() < threshold or instant(subscription["activated_at"]) > due:
                    continue
                if any(other["values"]["actual"] is not None and other["values"]["publication_status"] == "published"
                       and same_release(observation, other) for _, other in peers):
                    continue
                if prior_jobs is None:
                    prior_jobs = [json.loads(row[0]) for row in store.conn.execute("""SELECT e.body_json FROM outbox o JOIN events e ON e.event_id=o.event_id
                        WHERE o.destination=? AND e.event_type IN ('macro.delayed','macro.release')""", (subscription["destination"],))]
                if any(same_release(observation, job) for job in prior_jobs):
                    continue
                # A stale schedule discovered at startup must not trigger historical warnings.
                if not store.has_observation_before(
                    subject_key(observation),
                    due,
                    lambda item: bool(item["values"].get("scheduled_at") and instant(item["values"]["scheduled_at"]) == due),
                ):
                    continue
                event = delayed_event(observation, version, now=now)
                contracts.validate(event, "event.schema.json")
                existing = store.conn.execute("SELECT body_json FROM events WHERE subject_key=? AND state_version=? AND event_type='macro.delayed'",
                                              (event["subject_key"], version)).fetchone()
                if existing:
                    event = json.loads(existing[0])
                else:
                    store.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (
                        event["event_id"], event["event_type"], event["subject_key"], version,
                        event["observed_at"], canonical(event)))
                context = {"rule_version": subscription["rule_version"], "message_format": "HTML"}
                inserted = store.conn.execute("""INSERT OR IGNORE INTO outbox(outbox_id,event_id,subscription_id,destination,status,
                    evaluation_json,message_text,created_at,delivery_mode) VALUES(?,?,?,?,?,?,?,?,?)""", (
                    str(uuid4()), event["event_id"], subscription["subscription_id"], subscription["destination"], "pending",
                    canonical(context), render(event, context, dry_run=config["telegram"]["dry_run"]), utc(now),
                    "dry_run" if config["telegram"]["dry_run"] else "telegram"))
                if inserted.rowcount:
                    prior_jobs.append(event)
                queued += inserted.rowcount
    return queued
