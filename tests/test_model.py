import unittest
from datetime import datetime, timedelta, timezone

from statuspage import model
from statuspage.config import ConfigError, validate_config

SETTINGS = {
    "timeout_seconds": 15,
    "retry_delay_seconds": 0,
    "failure_threshold": 2,
    "recovery_threshold": 2,
    "slow_ms": 5000,
    "slow_threshold": 5,
    "tls_warn_days": 7,
    "retention_days": 90,
    "publish_interval_minutes": 30,
}
T0 = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)


def config():
    return validate_config(
        {
            "site": {"title": "test status", "base_url": "https://status.example.org"},
            "settings": SETTINGS,
            "groups": [
                {
                    "name": "Demos",
                    "components": [
                        {"id": "web", "name": "Web", "checks": [{"url": "https://a.example.org"}]},
                        {
                            "id": "app",
                            "name": "App",
                            "checks": [{"url": "https://b.example.org"}, {"url": "https://b.example.org/api"}],
                        },
                        {"id": "soon", "name": "Soon", "planned": True, "checks": [{"url": "https://c.example.org"}]},
                    ],
                }
            ],
        }
    )


def ok(latency=100):
    return {"name": "x", "ok": True, "slow": latency > 5000, "tls_warning": False, "latency_ms": latency,
            "http_status": 200, "tls_days_left": 60, "error": None}


def fail(error="HTTP 503"):
    return {"name": "x", "ok": False, "slow": False, "tls_warning": False, "latency_ms": None,
            "http_status": 503, "tls_days_left": 60, "error": error}


def response(status=200, body=b"", headers=None, latency=120, tls=60, error=None):
    return {"status": status, "body": body, "headers": headers or {}, "latency_ms": latency,
            "tls_days_left": tls, "error": error}


class EvaluateCheckTest(unittest.TestCase):
    def test_plain_200_is_ok(self):
        self.assertTrue(model.evaluate_check({"url": "u"}, response(), SETTINGS)["ok"])

    def test_unexpected_status_fails(self):
        result = model.evaluate_check({"url": "u"}, response(status=502), SETTINGS)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "HTTP 502")

    def test_expect_status_list(self):
        check = {"url": "u", "expect_status": [200, 204]}
        self.assertTrue(model.evaluate_check(check, response(status=204), SETTINGS)["ok"])

    def test_transport_error_fails(self):
        result = model.evaluate_check({"url": "u"}, response(status=None, error="DNS lookup failed"), SETTINGS)
        self.assertEqual(result["error"], "DNS lookup failed")

    def test_header_expectation_is_case_insensitive_on_name(self):
        check = {"url": "u", "expect_header": {"X-MowDeck-Demo": "1"}}
        self.assertTrue(model.evaluate_check(check, response(headers={"x-mowdeck-demo": "1"}), SETTINGS)["ok"])
        self.assertIn("missing header", model.evaluate_check(check, response(), SETTINGS)["error"])
        self.assertFalse(model.evaluate_check(check, response(headers={"x-mowdeck-demo": "0"}), SETTINGS)["ok"])

    def test_body_contains(self):
        check = {"url": "u", "expect_body_contains": "Körber"}
        self.assertTrue(model.evaluate_check(check, response(body="Lukas Körber".encode()), SETTINGS)["ok"])
        self.assertFalse(model.evaluate_check(check, response(body=b"Cloudflare error"), SETTINGS)["ok"])

    def test_json_expectation(self):
        check = {"url": "u", "expect_json": {"demo": True}}
        self.assertTrue(model.evaluate_check(check, response(body=b'{"demo":true}'), SETTINGS)["ok"])
        self.assertFalse(model.evaluate_check(check, response(body=b'{"demo":false}'), SETTINGS)["ok"])
        self.assertEqual(model.evaluate_check(check, response(body=b"<html>"), SETTINGS)["error"],
                         "response is not valid JSON")
        self.assertFalse(model.evaluate_check(check, response(body=b"[1]"), SETTINGS)["ok"])

    def test_healthz_regions_degrade_unless_all_ok(self):
        check = {"url": "u", "expect_json": {"status": "ok"}, "degraded_unless_all_json": {"regions": "ok"},
                 "degraded_note": "a region is not healthy"}

        def run(body):
            return model.evaluate_check(check, response(body=body), SETTINGS)

        up = run(b'{"status":"ok","credential":"x","regions":{"eu-central-1":"ok","eu-west-1":"ok"}}')
        self.assertTrue(up["ok"] and not up["degraded"])
        part = run(b'{"status":"ok","regions":{"eu-central-1":"ok","eu-west-1":"error"}}')
        self.assertTrue(part["ok"] and part["degraded"])
        self.assertEqual(part["degraded_note"], "a region is not healthy")
        # missing, empty or malformed regions are not "all ok"
        for body in (b'{"status":"ok"}', b'{"status":"ok","regions":{}}', b'{"status":"ok","regions":"ok"}'):
            self.assertTrue(run(body)["degraded"], body)
        # a status other than ok, or no JSON at all, is a failure
        self.assertFalse(run(b'{"status":"down","regions":{"eu-west-1":"ok"}}')["ok"])
        self.assertFalse(run(b"<html>")["ok"])

    def test_known_maintenance_response_counts_as_up(self):
        check = {"url": "u", "expect_header": {"X-MowDeck-Demo": "1"},
                 "maintenance_response": {"status": 503, "header": {"Retry-After": "120"},
                                          "body_contains": "The MowDeck demo is being reset"}}
        reset = response(status=503, headers={"retry-after": "120"},
                         body=b"The MowDeck demo is being reset and will be back in a few minutes.")
        self.assertTrue(model.evaluate_check(check, reset, SETTINGS)["ok"])
        # any other 503, a missing header, a 502 or a timeout stays an outage
        other = [
            response(status=503, headers={"retry-after": "120"}, body=b"Service Unavailable"),
            response(status=503, body=b"The MowDeck demo is being reset"),
            response(status=502, headers={"retry-after": "120"}, body=b"The MowDeck demo is being reset"),
            response(status=None, error="timed out"),
        ]
        for resp in other:
            self.assertFalse(model.evaluate_check(check, resp, SETTINGS)["ok"])

    def test_slow_and_tls_warnings_keep_ok(self):
        slow = model.evaluate_check({"url": "u"}, response(latency=9000), SETTINGS)
        self.assertTrue(slow["ok"] and slow["slow"])
        tls = model.evaluate_check({"url": "u"}, response(tls=3), SETTINGS)
        self.assertTrue(tls["ok"] and tls["tls_warning"])


class SlowThresholdConfigTest(unittest.TestCase):
    def build(self, settings=None, component=None):
        comp = {"id": "web", "name": "Web", "checks": [{"url": "https://a.example.org"}], **(component or {})}
        return validate_config(
            {
                "site": {"title": "t", "base_url": "https://s.example.org"},
                "settings": settings or {},
                "groups": [{"name": "G", "components": [comp]}],
            }
        )

    def test_default_and_override(self):
        self.assertEqual(self.build()["settings"]["slow_threshold"], 5)
        self.assertEqual(self.build(component={"slow_threshold": 2})["groups"][0]["components"][0]["slow_threshold"], 2)

    def test_rejects_bad_values(self):
        for bad in ({"slow_threshold": 0}, ):
            with self.assertRaises(ConfigError):
                self.build(settings=bad)
        for bad in (0, 1.5, "5", True):
            with self.assertRaises(ConfigError):
                self.build(component={"slow_threshold": bad})

    def test_component_override_applies(self):
        cfg = self.build(component={"slow_threshold": 2})
        data = model.empty_data()
        for n in range(2):
            data, _ = model.apply_run(data, cfg, {"web": [ok(9000)]}, T0 + n * timedelta(minutes=5))
        self.assertEqual(data["status"]["components"]["web"]["status"], "degraded")


class ClassifyTest(unittest.TestCase):
    def test_all_ok(self):
        self.assertEqual(model.classify_component([ok()], 0, 2), "operational")

    def test_single_failure_is_only_degraded(self):
        self.assertEqual(model.classify_component([fail()], 1, 2), "degraded")

    def test_confirmed_full_failure_is_major(self):
        self.assertEqual(model.classify_component([fail()], 2, 2), "major")

    def test_confirmed_partial_failure_is_partial(self):
        self.assertEqual(model.classify_component([ok(), fail()], 2, 2), "partial")

    def test_slow_is_operational_until_the_streak_is_active(self):
        self.assertEqual(model.classify_component([ok(latency=9000)], 0, 2), "operational")
        self.assertEqual(model.classify_component([ok(latency=9000)], 0, 2, slow_active=True), "degraded")

    def test_slow_streak_counts_fresh_slow_runs_and_resets(self):
        slow, fast = [ok(9000)], [ok(100)]
        self.assertEqual(model.slow_run_streak(slow, 2, False), 3)
        self.assertEqual(model.slow_run_streak(fast, 4, False), 0)
        self.assertEqual(model.slow_run_streak(slow, 4, True), 0)  # a failed run resets
        carried = [{**ok(9000), "carried_from": "2026-10-30T11:00:00Z"}]
        self.assertEqual(model.slow_run_streak(carried, 3, False), 3)  # not measured in this run

    def test_worst(self):
        self.assertEqual(model.worst(["operational", "maintenance", "partial"]), "partial")
        self.assertEqual(model.worst([]), "operational")


class ApplyRunTest(unittest.TestCase):
    def run_sequence(self, sequence, start=T0, step=timedelta(minutes=5)):
        cfg = config()
        data = model.empty_data()
        all_events = []
        for n, web in enumerate(sequence):
            results = {"web": [web], "app": [ok(), ok()]}
            data, events = model.apply_run(data, cfg, results, start + n * step)
            all_events.append(events)
        return data, all_events

    def test_short_slow_streak_is_fully_operational(self):
        data, events = self.run_sequence([ok(9000)] * 4)
        comp = data["status"]["components"]["web"]
        self.assertEqual(comp["status"], "operational")
        self.assertEqual(comp["message"], "")
        self.assertEqual(comp["slow_streak"], 4)
        self.assertEqual(data["incidents"]["incidents"], [])
        self.assertEqual([e["changed"] for e in events[1:]], [[]] * 3)
        day = data["history"]["days"]["web"]["2026-10-30"]
        self.assertAlmostEqual(model.day_uptime(day), 100.0)
        self.assertEqual((day["lat_n"], day["lat_sum"], day["lat_max"]), (4, 36000, 9000))

    def test_fifth_slow_run_in_a_row_is_degraded_without_incident_or_alert(self):
        from statuspage import notify

        data, events = self.run_sequence([ok(9000)] * 5)
        comp = data["status"]["components"]["web"]
        self.assertEqual(comp["status"], "degraded")
        self.assertIn("slow response", comp["message"])
        self.assertEqual(events[4]["changed"], ["web"])
        self.assertEqual(data["incidents"]["incidents"], [])
        self.assertAlmostEqual(model.day_uptime(data["history"]["days"]["web"]["2026-10-30"]), 100.0)
        self.assertEqual(notify.pending_alerts(data, {"web": "Web"}, "https://status.example.org"), [])

    def test_a_fast_run_resets_the_slow_streak(self):
        data, _ = self.run_sequence([ok(9000)] * 4 + [ok(100)] + [ok(9000)] * 4)
        comp = data["status"]["components"]["web"]
        self.assertEqual((comp["status"], comp["slow_streak"]), ("operational", 4))

    def test_real_failures_are_unchanged_by_slowness(self):
        data, _ = self.run_sequence([ok(9000), fail(), fail()])
        day = data["history"]["days"]["web"]["2026-10-30"]
        self.assertEqual((day["n"], day["fail"]), (3, 2))
        self.assertEqual(data["status"]["components"]["web"]["status"], "major")
        self.assertEqual(data["status"]["components"]["web"]["slow_streak"], 0)
        self.assertEqual(len(data["incidents"]["incidents"]), 1)

    def test_rollup_counts_and_uptime(self):
        data, _ = self.run_sequence([ok(100), ok(300), fail(), fail(), ok(200)])
        day = data["history"]["days"]["web"]["2026-10-30"]
        self.assertEqual(day["n"], 5)
        self.assertEqual(day["fail"], 2)
        self.assertEqual(day["lat_n"], 3)
        self.assertEqual(day["lat_sum"], 600)
        self.assertEqual(day["lat_max"], 300)
        self.assertAlmostEqual(model.day_uptime(day), 60.0)

    def test_partial_component_failure_counts_fractionally(self):
        cfg = config()
        results = {"web": [ok()], "app": [ok(), fail()]}
        data, _ = model.apply_run(model.empty_data(), cfg, results, T0)
        data, _ = model.apply_run(data, cfg, results, T0 + timedelta(minutes=5))
        self.assertAlmostEqual(model.day_uptime(data["history"]["days"]["app"]["2026-10-30"]), 50.0)

    def test_an_isolated_failed_run_costs_no_uptime(self):
        data, _ = self.run_sequence([ok(), fail(), ok(), ok()])
        day = data["history"]["days"]["web"]["2026-10-30"]
        self.assertEqual((day["n"], day["fail"]), (4, 0))
        self.assertAlmostEqual(model.day_uptime(day), 100.0)
        self.assertEqual(data["status"]["components"]["web"]["pending_down"], [])

    def test_a_failed_run_is_held_back_until_the_threshold(self):
        data, _ = self.run_sequence([ok(), fail()])
        day = data["history"]["days"]["web"]["2026-10-30"]
        self.assertAlmostEqual(model.day_uptime(day), 100.0)
        self.assertEqual(data["status"]["components"]["web"]["pending_down"], [{"day": "2026-10-30", "down": 1.0}])

    def test_a_confirmed_outage_counts_every_run_of_the_streak(self):
        data, _ = self.run_sequence([ok(), fail(), fail(), fail(), ok()])
        day = data["history"]["days"]["web"]["2026-10-30"]
        self.assertEqual((day["n"], day["fail"]), (5, 3))
        self.assertAlmostEqual(model.day_uptime(day), 40.0)
        self.assertEqual(data["status"]["components"]["web"]["pending_down"], [])

    def test_a_confirmed_outage_across_midnight_books_each_day(self):
        start = datetime(2026, 10, 30, 23, 50, tzinfo=timezone.utc)
        data, _ = self.run_sequence([ok(), fail(), fail(), ok()], start=start)
        days = data["history"]["days"]["web"]
        self.assertEqual((days["2026-10-30"]["n"], days["2026-10-30"]["fail"]), (2, 1))
        self.assertAlmostEqual(model.day_uptime(days["2026-10-30"]), 50.0)
        self.assertEqual((days["2026-10-31"]["n"], days["2026-10-31"]["fail"]), (2, 1))
        self.assertAlmostEqual(model.day_uptime(days["2026-10-31"]), 50.0)

    def test_a_blip_across_midnight_costs_nothing(self):
        start = datetime(2026, 10, 30, 23, 55, tzinfo=timezone.utc)
        data, _ = self.run_sequence([ok(), fail(), ok()], start=start)
        for entry in data["history"]["days"]["web"].values():
            self.assertEqual(entry["fail"], 0)
            self.assertAlmostEqual(model.day_uptime(entry), 100.0)

    def test_pending_downtime_of_a_trimmed_day_is_skipped(self):
        history = {"days": {"web": {"2026-10-31": {"n": 1, "up": 1.0, "fail": 0}}}}
        model.book_pending_downtime(
            history, "web", [{"day": "2026-01-01", "down": 1.0}, {"day": "2026-10-31", "down": 0.5}]
        )
        self.assertEqual(history["days"]["web"], {"2026-10-31": {"n": 1, "up": 0.5, "fail": 1}})

    def test_status_without_pending_down_still_loads(self):
        data, _ = self.run_sequence([ok(), fail()])
        del data["status"]["components"]["web"]["pending_down"]
        data, _ = model.apply_run(data, config(), {"web": [fail()], "app": [ok(), ok()]}, T0 + timedelta(hours=1))
        self.assertEqual(data["history"]["days"]["web"]["2026-10-30"]["fail"], 1)

    def test_settle_downtime_rule(self):
        self.assertEqual(model.settle_downtime([{"day": "d", "down": 1.0}], "d", [ok()], 0, 2), ([], [], False))
        self.assertEqual(model.settle_downtime([], "d", [ok(), fail()], 1, 2), ([{"day": "d", "down": 0.5}], [], False))
        pending = [{"day": "d", "down": 1.0}]
        self.assertEqual(model.settle_downtime(pending, "e", [fail()], 2, 2), ([], pending, True))
        self.assertEqual(model.settle_downtime([], "e", [fail()], 1, 1), ([], [], True))

    def test_maintenance_responses_stay_up(self):
        check = {"url": "https://a.example.org", "maintenance_response": {"status": 503}}
        result = model.evaluate_check(check, response(status=503), SETTINGS)
        data, _ = model.apply_run(model.empty_data(), config(), {"web": [result], "app": [ok(), ok()]}, T0)
        day = data["history"]["days"]["web"]["2026-10-30"]
        self.assertEqual(day["fail"], 0)
        self.assertEqual(data["status"]["components"]["web"]["pending_down"], [])

    def test_planned_component_is_not_recorded(self):
        data, _ = self.run_sequence([ok()])
        self.assertEqual(data["status"]["components"]["soon"]["status"], "planned")
        self.assertNotIn("soon", data["history"]["days"])

    def test_one_blip_opens_no_incident(self):
        data, events = self.run_sequence([ok(), fail(), ok(), ok()])
        self.assertEqual(data["incidents"]["incidents"], [])
        self.assertEqual(events[1]["changed"], ["web"])  # operational -> degraded is still shown

    def test_incident_opens_after_threshold_and_resolves_after_recovery(self):
        data, events = self.run_sequence([ok(), fail(), fail(), fail(), ok(), ok(), ok()])
        incidents = data["incidents"]["incidents"]
        self.assertEqual(len(incidents), 1)
        incident = incidents[0]
        self.assertEqual(events[2]["opened"], [incident["id"]])
        self.assertEqual(events[5]["resolved"], [incident["id"]])  # second success in a row
        self.assertEqual(events[4]["resolved"], [])
        self.assertTrue(incident["auto"])
        self.assertEqual(incident["impact"], "critical")
        self.assertEqual(incident["created_at"], "2026-10-30T12:05:00Z")  # first failed run
        self.assertEqual(incident["resolved_at"], "2026-10-30T12:25:00Z")
        self.assertEqual([u["status"] for u in incident["updates"]], ["investigating", "resolved"])
        self.assertIn("20 min", incident["updates"][-1]["body"])
        self.assertIsNone(data["status"]["components"]["web"]["open_incident"])

    def test_flapping_during_recovery_keeps_incident_open(self):
        data, _ = self.run_sequence([fail(), fail(), ok(), fail(), ok()])
        self.assertIsNone(data["incidents"]["incidents"][0]["resolved_at"])

    def test_a_new_outage_opens_a_new_incident(self):
        data, _ = self.run_sequence([fail(), fail(), ok(), ok(), fail(), fail()])
        self.assertEqual(len(data["incidents"]["incidents"]), 2)

    def test_retention_drops_old_days_and_old_resolved_incidents(self):
        data, _ = self.run_sequence([fail(), fail(), ok(), ok()])
        cfg = config()
        later = T0 + timedelta(days=91)
        data, _ = model.apply_run(data, cfg, {"web": [ok()], "app": [ok(), ok()]}, later)
        self.assertNotIn("2026-10-30", data["history"]["days"]["web"])
        self.assertIn(later.strftime("%Y-%m-%d"), data["history"]["days"]["web"])
        self.assertEqual(data["incidents"]["incidents"], [])

    def test_uptime_reset_clears_a_day_once(self):
        data, _ = self.run_sequence([ok(), fail(), fail(), ok()])
        cfg = dict(config(), uptime_resets=["2026-10-30"])
        later = T0 + timedelta(hours=1)
        data, _ = model.apply_run(data, cfg, {"web": [ok()], "app": [ok(), fail()]}, later)
        web = data["history"]["days"]["web"]["2026-10-30"]
        self.assertEqual((web["n"], web["fail"]), (5, 0))
        self.assertAlmostEqual(model.day_uptime(web), 100.0)
        # the run that applied the reset was recorded after it and counts normally
        self.assertAlmostEqual(model.day_uptime(data["history"]["days"]["app"]["2026-10-30"]), 100.0)
        self.assertEqual(data["history"]["resets_applied"], ["2026-10-30"])
        # later failures on the same day are not wiped again
        for minutes in (5, 10):
            data, _ = model.apply_run(data, cfg, {"web": [fail()], "app": [ok(), ok()]}, later + timedelta(minutes=minutes))
        self.assertEqual(data["history"]["days"]["web"]["2026-10-30"]["fail"], 2)

    def history_with_blips(self):
        def day(fail):
            return {"n": 10, "up": 10.0 - fail, "fail": fail, "lat_sum": 0, "lat_n": 0, "lat_max": 0}

        return {
            "days": {
                "web": {"2026-11-10": day(1), "2026-11-19": day(2), "2026-11-20": day(0)},
                "app": {"2026-11-19": day(1)},
            }
        }

    def test_confirmed_outages_correction_fixes_blip_days_only(self):
        incident = {
            "auto": True, "components": ["web"], "created_at": "2026-11-19T15:24:10Z",
            "resolved_at": "2026-11-19T15:42:50Z",
        }
        history = self.history_with_blips()
        model.apply_confirmed_outages_correction(history, [incident])
        days = history["days"]
        self.assertEqual((days["web"]["2026-11-10"]["up"], days["web"]["2026-11-10"]["fail"]), (10.0, 0))
        self.assertEqual((days["web"]["2026-11-19"]["up"], days["web"]["2026-11-19"]["fail"]), (8.0, 2))
        # an incident of another component does not protect the day
        self.assertEqual((days["app"]["2026-11-19"]["up"], days["app"]["2026-11-19"]["fail"]), (10.0, 0))
        self.assertEqual(history["corrections"], ["confirmed-outages"])

    def test_confirmed_outages_correction_runs_once(self):
        history = self.history_with_blips()
        model.apply_confirmed_outages_correction(history, [])
        history["days"]["web"]["2026-11-20"]["fail"] = 1
        model.apply_confirmed_outages_correction(history, [])
        self.assertEqual(history["days"]["web"]["2026-11-20"]["fail"], 1)
        self.assertEqual(history["corrections"], ["confirmed-outages"])

    def test_incident_overlap_covers_days_it_spans_and_open_incidents(self):
        spanning = {"created_at": "2026-11-19T23:50:00Z", "resolved_at": "2026-11-20T00:10:00Z"}
        self.assertTrue(model.incident_overlaps_day(spanning, "2026-11-19"))
        self.assertTrue(model.incident_overlaps_day(spanning, "2026-11-20"))
        self.assertFalse(model.incident_overlaps_day(spanning, "2026-11-21"))
        open_incident = {"created_at": "2026-11-19T23:50:00Z", "resolved_at": None}
        self.assertTrue(model.incident_overlaps_day(open_incident, "2026-12-01"))
        self.assertFalse(model.incident_overlaps_day(open_incident, "2026-11-18"))

    def test_removed_component_history_is_dropped(self):
        data, _ = self.run_sequence([ok()])
        data["history"]["days"]["gone"] = {"2026-10-30": {"n": 1}}
        data, _ = model.apply_run(data, config(), {"web": [ok()], "app": [ok(), ok()]}, T0)
        self.assertNotIn("gone", data["history"]["days"])


class PublishTest(unittest.TestCase):
    quiet = {"changed": [], "opened": [], "resolved": []}

    def test_publishes_on_change(self):
        events = dict(self.quiet, changed=["web"])
        self.assertTrue(model.should_publish(events, model.iso(T0), T0, 30))

    def test_throttles_quiet_runs(self):
        self.assertFalse(model.should_publish(self.quiet, model.iso(T0), T0 + timedelta(minutes=10), 30))
        self.assertTrue(model.should_publish(self.quiet, model.iso(T0), T0 + timedelta(minutes=30), 30))

    def test_first_run_publishes(self):
        self.assertTrue(model.should_publish(self.quiet, None, T0, 30))


class ConfigTest(unittest.TestCase):
    def test_rejects_unknown_check_keys(self):
        raw = {"site": {"title": "t", "base_url": "https://x"}, "groups": [
            {"name": "g", "components": [{"id": "a", "name": "A", "checks": [{"url": "https://x", "expect": 1}]}]}]}
        with self.assertRaises(ConfigError):
            validate_config(raw)

    def test_rejects_duplicate_ids_and_plain_http(self):
        comp = {"id": "a", "name": "A", "checks": [{"url": "https://x"}]}
        with self.assertRaises(ConfigError):
            validate_config({"site": {"title": "t", "base_url": "https://x"},
                             "groups": [{"name": "g", "components": [comp, comp]}]})
        with self.assertRaises(ConfigError):
            validate_config({"site": {"title": "t", "base_url": "https://x"},
                             "groups": [{"name": "g", "components": [
                                 {"id": "a", "name": "A", "checks": [{"url": "http://x"}]}]}]})

    def test_maintenance_response_needs_something_specific(self):
        check = {"url": "https://x", "maintenance_response": {"status": 503}}
        with self.assertRaises(ConfigError):
            validate_config({"site": {"title": "t", "base_url": "https://x"}, "groups": [
                {"name": "g", "components": [{"id": "a", "name": "A", "checks": [check]}]}]})

    def test_rejects_malformed_uptime_resets(self):
        with self.assertRaises(ConfigError):
            validate_config({"site": {"title": "t", "base_url": "https://x"}, "uptime_resets": ["31.10.2026"],
                             "groups": [{"name": "g", "components": [
                                 {"id": "a", "name": "A", "checks": [{"url": "https://x"}]}]}]})

    def test_repository_config_is_valid(self):
        from pathlib import Path

        from statuspage.config import load_config

        load_config(Path(__file__).resolve().parent.parent / "config.json")


if __name__ == "__main__":
    unittest.main()
