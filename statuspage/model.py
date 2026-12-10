"""Pure status logic: judging a probe, classifying a component, rolling results up per day,
opening and resolving automatic incidents, and deciding when a run is worth publishing.

Nothing in here touches the network or the clock; callers pass `now` in. That keeps every rule
on this page testable without a single real request.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

from . import diagnosis, i18n
from .config import all_components

# Component statuses, least to most severe. "maintenance" ranks below "degraded" so that a real
# problem during a maintenance window still shows as the problem.
SEVERITY = ["operational", "maintenance", "degraded", "partial", "major"]
# Incident impact <-> component status.
IMPACT_FOR_STATUS = {"degraded": "minor", "partial": "major", "major": "critical"}
STATUS_FOR_IMPACT = {
    "none": "operational",
    "minor": "degraded",
    "major": "partial",
    "critical": "major",
    "maintenance": "maintenance",
}
IMPACTS = ["none", "maintenance", "minor", "major", "critical"]


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def worst(statuses) -> str:
    ranked = [s for s in statuses if s in SEVERITY]
    if not ranked:
        return "operational"
    return max(ranked, key=SEVERITY.index)


def worst_impact(impacts) -> str:
    ranked = [i for i in impacts if i in IMPACTS]
    if not ranked:
        return "none"
    return max(ranked, key=IMPACTS.index)


# --------------------------------------------------------------------------- single probe


def evaluate_check(check: dict, response: dict, settings: dict) -> dict:
    """Judge one HTTP response against a check's expectations.

    `response` keys: status (int or None when no response arrived), headers (lower-cased
    names), body (bytes), latency_ms, error (transport error text or None), tls_days_left.
    The probe adds stage, exception, answered and timings (where it failed and how long each
    step took) and, after a retry, `previous` (the first attempt's response); all optional.

    The result carries `diag` (the final attempt's diagnostic record, see diagnosis.py) and
    `attempts` (every attempt's record, oldest first).
    """
    result, failure = _judge(check, response, settings)
    if check.get("interval_minutes"):
        result["interval"] = True
    if check.get("report_json_fields"):
        result["report"] = report_fields(response, check["report_json_fields"])
    result["diag"] = _diagnose(failure, response, result["slow"])
    earlier = response.get("previous")
    earlier_diags = evaluate_check(check, earlier, settings)["attempts"] if earlier else []
    result["attempts"] = [*earlier_diags, result["diag"]]
    return result


def _diagnose(failure: str | None, response: dict, slow: bool) -> dict:
    phase = diagnosis.classify_phase(failure, response.get("stage"), response.get("exception"), slow)
    answered = response.get("answered", response.get("status") is not None)
    return diagnosis.diagnose(phase, response.get("timings"), response.get("headers"), answered)


def _judge(check: dict, response: dict, settings: dict) -> tuple[dict, str | None]:
    """The verdict on one response and, for a failed check, why it failed (diagnosis.FAIL_*)."""
    result = {
        "name": check.get("name") or check["url"],
        "ok": False,
        "slow": False,
        "tls_warning": False,
        "degraded": False,
        "degraded_note": None,
        "latency_ms": response.get("latency_ms"),
        "http_status": response.get("status"),
        "tls_days_left": response.get("tls_days_left"),
        "error": None,
    }
    if response.get("error"):
        result["error"] = response["error"]
        return result, diagnosis.FAIL_TRANSPORT

    if is_maintenance_response(check.get("maintenance_response"), response):
        result["ok"] = True
        return result, None

    expected = check.get("expect_status", 200)
    expected = [expected] if isinstance(expected, int) else expected
    if response.get("status") not in expected:
        result["error"] = f"HTTP {response.get('status')}"
        return result, diagnosis.FAIL_STATUS

    headers = response.get("headers") or {}
    for name, value in (check.get("expect_header") or {}).items():
        actual = headers.get(name.lower())
        if actual is None:
            result["error"] = f"missing header {name}"
            return result, diagnosis.FAIL_BODY
        if str(actual).strip() != str(value):
            result["error"] = f"header {name} is {actual!r}, expected {value!r}"
            return result, diagnosis.FAIL_BODY

    body = response.get("body") or b""
    text = body.decode("utf-8", errors="replace")
    needle = check.get("expect_body_contains")
    if needle and needle not in text:
        result["error"] = "expected content missing from the response"
        return result, diagnosis.FAIL_BODY

    expected_json = check.get("expect_json")
    degraded_json = check.get("degraded_json")
    unless_all = check.get("degraded_unless_all_json")
    doc = None
    if expected_json or degraded_json or unless_all:
        try:
            doc = json.loads(text)
        except ValueError:
            result["error"] = "response is not valid JSON"
            return result, diagnosis.FAIL_BODY
        if not isinstance(doc, dict):
            result["error"] = "JSON response is not an object"
            return result, diagnosis.FAIL_BODY
        for key, value in (expected_json or {}).items():
            if doc.get(key) != value:
                result["error"] = f"JSON field {key!r} is {doc.get(key)!r}, expected {value!r}"
                return result, diagnosis.FAIL_BODY

    result["ok"] = True
    if (degraded_json and all(doc.get(k) == v for k, v in degraded_json.items())) or (
        unless_all and not _all_members_equal(doc, unless_all)
    ):
        # Up, but the service says it is running on its fallback: shown like a slow answer.
        result["degraded"] = True
        result["degraded_note"] = check.get("degraded_note") or "reports a degraded state"
    latency = response.get("latency_ms")
    if latency is not None and latency > check.get("slow_ms", settings["slow_ms"]):
        result["slow"] = True
    days = response.get("tls_days_left")
    if days is not None and days < settings["tls_warn_days"]:
        result["tls_warning"] = True
    return result, None


def _all_members_equal(doc: dict, spec: dict) -> bool:
    """True when, for every `field: value` in `spec`, `doc[field]` is a non-empty object whose
    members all equal `value` (for example every region of `regions` reports "ok")."""
    for field, value in spec.items():
        members = doc.get(field)
        if not isinstance(members, dict) or not members or any(v != value for v in members.values()):
            return False
    return True


REPORT_VALUE_MAX = 80


def report_fields(response: dict, fields: list[str]) -> dict:
    """The named top-level fields of a JSON answer, for the workflow log only (never stored or
    published): scalars as they are, strings cut to REPORT_VALUE_MAX characters. Anything that is
    not a JSON object gives {}."""
    try:
        doc = json.loads((response.get("body") or b"").decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    if not isinstance(doc, dict):
        return {}
    out = {}
    for name in fields:
        value = doc.get(name)
        if isinstance(value, str):
            out[name] = value[:REPORT_VALUE_MAX]
        elif isinstance(value, (bool, int, float)) or value is None:
            if name in doc:
                out[name] = value
    return out


def is_maintenance_response(spec: dict | None, response: dict) -> bool:
    """True when the response is the check's known planned-maintenance answer (for example the
    MowDeck demo's 503 reset page). Every configured part must match; anything else, including
    other 503s, is judged by the normal expectations."""
    if not spec or response.get("status") != spec["status"]:
        return False
    headers = response.get("headers") or {}
    for name, value in (spec.get("header") or {}).items():
        if str(headers.get(name.lower(), "")).strip() != str(value):
            return False
    needle = spec.get("body_contains")
    if needle and needle not in (response.get("body") or b"").decode("utf-8", errors="replace"):
        return False
    return True


# --------------------------------------------------------------------------- component


def classify_component(checks: list[dict], fail_streak: int, threshold: int, slow_active: bool = False) -> str:
    """Component status from this run's check results and its consecutive failed runs
    (including this one). A single failed run is reported as degraded, not as an outage:
    runners and networks blip, and one blip should not paint the page red. A slow answer is
    only a problem once it has persisted (`slow_active`, see slow_run_streak); until then it
    counts as fully operational."""
    failed = [c for c in checks if not c["ok"]]
    if failed:
        if fail_streak < threshold:
            return "degraded"
        return "major" if len(failed) == len(checks) else "partial"
    if any((slow_active and c["slow"]) or c["tls_warning"] or c.get("degraded") for c in checks):
        return "degraded"
    return "operational"


def slow_run_streak(checks: list[dict], previous: int, failed_run: bool) -> int:
    """Consecutive runs whose answer was correct but slow, including this one. A failed run or a
    run without a slow answer resets it. A check with its own interval that was only carried
    forward was not measured in this run, so it neither extends nor resets the streak."""
    if failed_run:
        return 0
    fresh = [c for c in checks if not c.get("carried_from")]
    if not fresh:
        return previous
    return previous + 1 if any(c["slow"] for c in fresh) else 0


def check_problem(c: dict, slow_active: bool = False) -> str | None:
    """One line about what is wrong with a check (None when nothing is). A slow answer is only
    a problem once the slow streak is active."""
    if not c["ok"]:
        return f"{c['name']}: {c['error']}"
    if c["slow"] and slow_active:
        return f"{c['name']}: slow response ({c['latency_ms']} ms)"
    if c.get("degraded"):
        return f"{c['name']}: {c.get('degraded_note') or 'reports a degraded state'}"
    if c["tls_warning"]:
        return f"{c['name']}: TLS certificate expires in {c['tls_days_left']} days"
    return None


def component_message(checks: list[dict], slow_active: bool = False) -> str:
    return "; ".join(p for p in (check_problem(c, slow_active) for c in checks) if p)


def check_phase(c: dict) -> str | None:
    return (c.get("diag") or {}).get("phase")


def where_parts(checks: list[dict]) -> list[list[str]]:
    """[check name, phase] for each failed check whose phase is known: the data behind the
    public "where it failed" sentence, which is worded per language (i18n.where_sentence). Only
    the phase, never a request id, address or timing."""
    return [[c["name"], check_phase(c)] for c in checks if not c["ok"] and check_phase(c) in diagnosis.PHASE_TEXT]


def where_failed(checks: list[dict]) -> str:
    return i18n.where_sentence("en", where_parts(checks))


# --------------------------------------------------------------------------- data files


def empty_data() -> dict:
    return {
        "status": {"generated_at": None, "published_at": None, "components": {}},
        "history": {"days": {}},
        "incidents": {"incidents": []},
    }


def downtime_share(checks: list[dict]) -> float:
    """The share of a run that counts as down: the fraction of failed checks (0 for a clean run)."""
    return 1 - sum(1 for c in checks if c["ok"]) / len(checks)


def settle_downtime(
    pending: list[dict], day: str, checks: list[dict], fail_streak: int, threshold: int
) -> tuple[list[dict], list[dict], bool]:
    """Only confirmed outages cost uptime. A failed run is held back as pending downtime until the
    component has failed `threshold` runs in a row (the threshold that opens an automatic
    incident); then the whole streak counts, the held-back runs retroactively. A streak that
    recovers earlier was a blip and costs nothing. A run without a failure clears the list.

    Returns (pending to keep, pending to book as downtime now, whether this run counts as down)."""
    if downtime_share(checks) == 0:
        return [], [], False
    if fail_streak >= threshold:
        return [], pending, True
    return [*pending, {"day": day, "down": round(downtime_share(checks), 4)}], [], False


def book_pending_downtime(history: dict, component_id: str, pending: list[dict]) -> None:
    """Move confirmed pending downtime into the history of the days it happened on. A day that was
    trimmed meanwhile is skipped."""
    days = history["days"].get(component_id, {})
    for item in pending:
        entry = days.get(item["day"])
        if entry:
            entry["up"] = round(max(0.0, entry["up"] - item["down"]), 4)
            entry["fail"] += 1


def record_day(history: dict, component_id: str, day: str, checks: list[dict], counts_as_down: bool = True) -> None:
    """Add one run to the day. A failed run that does not count as down yet (`counts_as_down` is
    False, see settle_downtime) is recorded as up."""
    days = history["days"].setdefault(component_id, {})
    entry = days.setdefault(day, {"n": 0, "up": 0.0, "fail": 0, "lat_sum": 0, "lat_n": 0, "lat_max": 0})
    down = downtime_share(checks) if counts_as_down else 0.0
    entry["n"] += 1
    entry["up"] = round(entry["up"] + 1 - down, 4)
    if down > 0:
        entry["fail"] += 1
    primary = checks[0]
    if primary["ok"] and primary["latency_ms"] is not None:
        entry["lat_sum"] += int(primary["latency_ms"])
        entry["lat_n"] += 1
        entry["lat_max"] = max(entry["lat_max"], int(primary["latency_ms"]))


def apply_uptime_resets(history: dict, days: list[str]) -> None:
    """One-off corrections from `uptime_resets` in the config: mark every run of that day as up
    for all components. Each day is applied once and remembered in `history["resets_applied"]`,
    so runs after the correction count normally again, whichever copy (repository or Actions
    cache) the checker continues from."""
    applied = history.setdefault("resets_applied", [])
    for day in days:
        if day in applied:
            continue
        for entries in history["days"].values():
            entry = entries.get(day)
            if entry:
                entry["up"] = float(entry["n"])
                entry["fail"] = 0
        applied.append(day)


CONFIRMED_OUTAGES_CORRECTION = "confirmed-outages"


def incident_overlaps_day(incident: dict, day: str) -> bool:
    """Whether an incident was open at any moment of the UTC day (an open one has no end yet)."""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    began = parse_iso(incident["created_at"])
    ended = parse_iso(incident["resolved_at"]) if incident.get("resolved_at") else None
    return began < end and (ended is None or ended > start)


def apply_confirmed_outages_correction(history: dict, incidents: list[dict]) -> None:
    """One-off correction for the rule "only confirmed outages count": failed runs recorded
    before it, on a day without any automatic incident of that component, were blips, so the day
    becomes fully up. Days that overlap an automatic incident stay as they are. Applied once and
    remembered in `history["corrections"]`, so it is idempotent on whichever copy (repository or
    Actions cache) the checker continues from."""
    applied = history.setdefault("corrections", [])
    if CONFIRMED_OUTAGES_CORRECTION in applied:
        return
    for cid, days in history["days"].items():
        own = [i for i in incidents if i.get("auto") and cid in i.get("components", [])]
        for day, entry in days.items():
            if entry["fail"] > 0 and not any(incident_overlaps_day(i, day) for i in own):
                entry["up"] = float(entry["n"])
                entry["fail"] = 0
    applied.append(CONFIRMED_OUTAGES_CORRECTION)


def apply_false_alarms(incidents: list[dict], entries: list[dict], names: dict[str, str], stamp: str) -> tuple[list[str], list[str]]:
    """One-off corrections from `false_alarms` in the config: an automatic incident that the check
    itself caused (the service was fine) becomes a check-error notice. Its impact drops to "none",
    the misleading "affected for about N min" wording is replaced, and a closing update says that
    the service was available throughout. The incident stays on the page for transparency.

    Idempotent without any bookkeeping: a corrected incident carries `false_alarm: true`, so
    whichever copy (repository or Actions cache) the checker continues from, it is corrected
    exactly once. Only resolved incidents are corrected. Returns (ids corrected now, ids that match no stored incident - for example
    because the incident aged out of the retention window)."""
    by_id = {i["id"]: i for i in incidents if i.get("auto")}
    applied: list[str] = []
    unknown: list[str] = []
    for entry in entries:
        incident = by_id.get(entry["incident"])
        if incident is None:
            unknown.append(entry["incident"])
            continue
        if incident.get("false_alarm") or not incident.get("resolved_at"):
            continue  # already corrected, or still open: the correction waits until the checker closes it
        cid = incident["components"][0] if incident.get("components") else ""
        title_tpl = {"key": "false_alarm_title", "component": cid}
        incident["tpl"] = title_tpl
        incident["title"] = i18n.render_tpl("en", title_tpl, lambda c: names.get(c, c))
        incident["impact"] = "none"
        incident["false_alarm"] = True
        for update in incident["updates"]:
            if (update.get("tpl") or {}).get("key") == "auto_resolved":
                update["tpl"] = {"key": "auto_recovered", "component": cid}
                update["body"] = i18n.render_tpl("en", update["tpl"], lambda c: names.get(c, c))
        note_tpl = {"key": "false_alarm_note", **{k: entry[k] for k in ("note", "note_de") if k in entry}}
        incident["updates"].append(
            {"status": "false_alarm", "at": stamp, "body": i18n.render_tpl("en", note_tpl, str), "tpl": note_tpl}
        )
        applied.append(incident["id"])
    return applied, unknown


def day_uptime(entry: dict | None) -> float | None:
    if not entry or not entry.get("n"):
        return None
    return 100.0 * entry["up"] / entry["n"]


def range_uptime(days: dict, day_keys: list[str]) -> float | None:
    n = sum(days[d]["n"] for d in day_keys if d in days)
    if not n:
        return None
    up = sum(days[d]["up"] for d in day_keys if d in days)
    return 100.0 * up / n


def trim(data: dict, now: datetime, retention_days: int, known_ids: set[str]) -> None:
    """Bound the repository: drop days and resolved automatic incidents older than the
    retention window, and history of components that were removed from the config."""
    cutoff = (now - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    days = data["history"]["days"]
    for cid in list(days):
        if cid not in known_ids:
            del days[cid]
            continue
        for day in list(days[cid]):
            if day < cutoff:
                del days[cid][day]
    if "resets_applied" in data["history"]:
        data["history"]["resets_applied"] = [d for d in data["history"]["resets_applied"] if d >= cutoff]
    for cid in list(data["status"]["components"]):
        if cid not in known_ids:
            del data["status"]["components"][cid]
    cutoff_iso = iso(now - timedelta(days=retention_days))
    data["incidents"]["incidents"] = [
        i
        for i in data["incidents"]["incidents"]
        if not i.get("resolved_at") or i["resolved_at"] >= cutoff_iso
    ]


# --------------------------------------------------------------------------- one run


def apply_run(data: dict, config: dict, results: dict[str, list[dict]], now: datetime) -> tuple[dict, dict]:
    """Fold one checker run into the data files.

    `results` maps component id -> evaluated check results (planned components are absent).
    Returns the new data and a summary {"changed": [...ids whose status changed],
    "opened": [...incident ids], "resolved": [...incident ids],
    "false_alarms": [...incident ids corrected in this run], "unknown_false_alarms": [...ids not found]}.
    """
    data = copy.deepcopy(data)
    settings = config["settings"]
    threshold = int(settings["failure_threshold"])
    recovery = int(settings["recovery_threshold"])
    stamp = iso(now)
    day = now.strftime("%Y-%m-%d")
    events = {"changed": [], "opened": [], "resolved": []}
    incidents = data["incidents"]["incidents"]
    by_id = {i["id"]: i for i in incidents}
    apply_uptime_resets(data["history"], config.get("uptime_resets") or [])
    apply_confirmed_outages_correction(data["history"], incidents)
    names = {c["id"]: c["name"] for c in all_components(config)}
    events["false_alarms"], events["unknown_false_alarms"] = apply_false_alarms(
        incidents, config.get("false_alarms") or [], names, stamp
    )

    for group in config["groups"]:
        for comp in group["components"]:
            cid = comp["id"]
            prev = data["status"]["components"].get(cid, {})
            if comp.get("planned"):
                state = {"status": "planned", "checked_at": None, "checks": []}
                if prev.get("status") != "planned":
                    events["changed"].append(cid)
                data["status"]["components"][cid] = state
                continue
            checks = results.get(cid)
            if not checks:
                continue
            failed_run = any(not c["ok"] for c in checks)
            fail_streak = prev.get("fail_streak", 0) + 1 if failed_run else 0
            ok_streak = 0 if failed_run else prev.get("ok_streak", 0) + 1
            first_fail_at = (prev.get("first_fail_at") or stamp) if failed_run else None
            slow_streak = slow_run_streak(checks, prev.get("slow_streak", 0), failed_run)
            slow_active = slow_streak >= int(comp.get("slow_threshold", settings["slow_threshold"]))
            status = classify_component(checks, fail_streak, threshold, slow_active)
            pending, confirmed, counts_as_down = settle_downtime(
                prev.get("pending_down") or [], day, checks, fail_streak, threshold
            )
            message = component_message(checks, slow_active)
            open_id = prev.get("open_incident")
            if open_id and open_id not in by_id:
                open_id = None

            if failed_run and fail_streak >= threshold and not open_id:
                incident = _open_auto_incident(comp, status, message, where_parts(checks), first_fail_at, stamp)
                incidents.append(incident)
                by_id[incident["id"]] = incident
                open_id = incident["id"]
                events["opened"].append(open_id)
            elif open_id and failed_run:
                _escalate_auto_incident(by_id[open_id], comp, status, message, stamp)
            elif open_id and ok_streak >= recovery:
                _resolve_auto_incident(by_id[open_id], comp, stamp)
                events["resolved"].append(open_id)
                open_id = None

            if prev.get("status") != status:
                events["changed"].append(cid)
            data["status"]["components"][cid] = {
                "status": status,
                "checked_at": stamp,
                "latency_ms": checks[0]["latency_ms"] if checks[0]["ok"] else None,
                "message": message,
                "fail_streak": fail_streak,
                "ok_streak": ok_streak,
                "slow_streak": slow_streak,
                "first_fail_at": first_fail_at,
                "pending_down": pending,
                "open_incident": open_id,
                "checks": [stored_check(c, stamp) for c in checks],
            }
            book_pending_downtime(data["history"], cid, confirmed)
            record_day(data["history"], cid, day, checks, counts_as_down)

    data["status"]["generated_at"] = stamp
    trim(data, now, int(settings["retention_days"]), {c["id"] for c in all_components(config)})
    return data, events


def stored_check(c: dict, stamp: str) -> dict:
    """What data/status.json keeps of a check. A check with its own interval also keeps when it
    was probed and its flags, so that later runs can carry the result forward (schedule.py)."""
    entry = {
        **{k: c[k] for k in ("name", "ok", "latency_ms", "http_status", "tls_days_left", "error")},
        "phase": check_phase(c),
    }
    if c.get("interval"):
        entry["checked_at"] = c.get("carried_from") or stamp
        entry["slow"] = bool(c.get("slow"))
        entry["tls_warning"] = bool(c.get("tls_warning"))
        entry["degraded"] = bool(c.get("degraded"))
        entry["degraded_note"] = c.get("degraded_note")
    return entry


def _open_auto_incident(comp: dict, status: str, message: str, where: list, started: str, stamp: str) -> dict:
    """The stored `title` and `body` are English; `tpl` lets the renderer word them in either
    language (i18n.render_tpl)."""
    compact = started.replace("-", "").replace(":", "").replace("T", "-")[:13]
    title_tpl = {"key": "auto_title", "kind": "major" if status == "major" else "partial", "component": comp["id"]}
    body_tpl = {"key": "auto_opened", "component": comp["id"], "message": message, "where": where}
    return {
        "id": f"auto-{comp['id']}-{compact}",
        "title": _english(title_tpl, comp),
        "tpl": title_tpl,
        "components": [comp["id"]],
        "impact": IMPACT_FOR_STATUS.get(status, "major"),
        "auto": True,
        "created_at": started,
        "resolved_at": None,
        "updates": [_update("investigating", stamp, body_tpl, comp)],
    }


def _english(tpl: dict, comp: dict) -> str:
    return i18n.render_tpl("en", tpl, lambda _cid: comp["name"])


def _update(status: str, stamp: str, tpl: dict, comp: dict) -> dict:
    return {"status": status, "at": stamp, "body": _english(tpl, comp), "tpl": tpl}


def _escalate_auto_incident(incident: dict, comp: dict, status: str, message: str, stamp: str) -> None:
    impact = IMPACT_FOR_STATUS.get(status)
    if impact and IMPACTS.index(impact) > IMPACTS.index(incident["impact"]):
        incident["impact"] = impact
        incident["updates"].append(_update("investigating", stamp, {"key": "auto_worse", "message": message}, comp))


def _resolve_auto_incident(incident: dict, comp: dict, stamp: str) -> None:
    minutes = int((parse_iso(stamp) - parse_iso(incident["created_at"])).total_seconds() // 60)
    incident["resolved_at"] = stamp
    tpl = {"key": "auto_resolved", "component": comp["id"], "minutes": minutes}
    incident["updates"].append(_update("resolved", stamp, tpl, comp))


def format_duration(minutes: int) -> str:
    return i18n.fmt_duration(minutes, "en")


def should_publish(events: dict, published_at: str | None, now: datetime, interval_minutes: float) -> bool:
    """Commit and deploy when something visible changed, otherwise at most once per interval.
    Runs in between only update the cached working copy (see the check workflow)."""
    if events["changed"] or events["opened"] or events["resolved"] or events.get("false_alarms"):
        return True
    if not published_at:
        return True
    return now - parse_iso(published_at) >= timedelta(minutes=interval_minutes)
