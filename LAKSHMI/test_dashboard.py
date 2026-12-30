"""Tests for dashboard.py — run: python3 -m unittest test_dashboard"""

import json
import os
import tempfile
import unittest

import dashboard


def window(ts, harmony=0.5):
    return {"kind": "telemetry.window", "ts": ts, "harmony_score": harmony,
            "dims": {}, "tags": ["telemetry"]}


class TestHistory(unittest.TestCase):
    def test_mirror_filter_by_hours_and_limit(self):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                for minutes in (1, 120, 600):
                    fh.write(json.dumps(window((now - timedelta(minutes=minutes)).isoformat())) + "\n")
            rows = dashboard.load_mirror_history(tmp, hours=6, limit=10)
            self.assertEqual(len(rows), 2, "600-minute window falls outside 6h")
            rows = dashboard.load_mirror_history(tmp, hours=6, limit=1)
            self.assertEqual(len(rows), 1, "limit trims from the end")

    def test_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(dashboard.load_mirror_history(tmp, hours=1, limit=5), [])

    def test_merge_history_dedupes_by_ts(self):
        a = [window("2026-09-13T10:00:00+00:00", 0.4)]
        b = [window("2026-09-13T10:00:00+00:00", 0.9), window("2026-09-13T10:01:00+00:00", 0.5)]
        merged = dashboard.merge_history(a, b, 10)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["harmony_score"], 0.9, "remote wins the duplicate ts")
        self.assertEqual(merged[-1]["ts"], "2026-09-13T10:01:00+00:00")

    def test_parse_ts_accepts_naive_and_z(self):
        self.assertIsNotNone(dashboard.parse_ts("2026-09-13T10:00:00"))
        self.assertIsNotNone(dashboard.parse_ts("2026-09-13T10:00:00+00:00"))
        self.assertIsNone(dashboard.parse_ts("not-a-time"))


class TestGalaxy(unittest.TestCase):
    def test_unreachable_wm_returns_error_not_crash(self):
        rows, error = dashboard.galaxy_history("http://127.0.0.1:9", "telemetry", 5, 0.4)
        self.assertEqual(rows, [])
        self.assertIsInstance(error, str)
        self.assertTrue(error)


class TestRollups(unittest.TestCase):
    def test_rollup_to_point_extracts_avgs(self):
        record = {
            "kind": "telemetry.rollup",
            "period_start": "2026-09-13T22:00:00+00:00",
            "samples": 28,
            "dims": {"fairness": {"avg": 0.15, "min": 0.1, "max": 0.2},
                     "energy": {"avg": 0.3}},
            "harmony": {"avg": 0.6, "min": 0.5, "max": 0.7},
            "events": {"count": 2, "topics": {}},
        }
        point = dashboard.rollup_to_point(record)
        self.assertEqual(point["ts"], "2026-09-13T22:00:00+00:00")
        self.assertEqual(point["harmony_score"], 0.6)
        self.assertEqual(point["dims"]["fairness"], 0.15)
        self.assertEqual(point["samples"], 28)
        self.assertEqual(point["events"], [])

    def test_rollup_to_point_rejects_windows_and_empty(self):
        self.assertIsNone(dashboard.rollup_to_point({"kind": "telemetry.window"}))
        self.assertIsNone(dashboard.rollup_to_point({"kind": "telemetry.rollup"}))
        self.assertIsNone(dashboard.rollup_to_point("nope"))

    def test_galaxy_rollups_unreachable_is_soft(self):
        rows, error = dashboard.galaxy_rollups("http://127.0.0.1:9", "telemetry", 168, 10, 0.4)
        self.assertEqual(rows, [])
        self.assertIsInstance(error, str)
        self.assertTrue(error)

    def test_galaxy_observations_unreachable_is_soft(self):
        rows, error = dashboard.galaxy_observations("http://127.0.0.1:9", "telemetry", 50, 0.4)
        self.assertEqual(rows, [])
        self.assertIsInstance(error, str)
        self.assertTrue(error)


class TestObservationsMirror(unittest.TestCase):
    def observation(self, ts, pid="responsiveness.below.v1", state="observing"):
        return {"kind": "telemetry.observation", "ts": ts, "policy_id": pid,
                "state": state, "value": 0.1}

    def test_load_mirror_observations_filters_and_bounds(self):
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "observations.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(self.observation("t0")) + "\n")
                fh.write("not-json\n")
                fh.write(json.dumps(window("t1")) + "\n")  # windows are not observations
                fh.write(json.dumps(self.observation("t2")) + "\n")
            rows = dashboard.load_mirror_observations(tmp, limit=10)
            self.assertEqual([r["ts"] for r in rows], ["t0", "t2"])
            self.assertEqual(len(dashboard.load_mirror_observations(tmp, limit=1)), 1)

    def test_missing_observations_file_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(dashboard.load_mirror_observations(tmp, 5), [])

    def test_merge_observations_dedupes_and_mirror_wins(self):
        ts = "2026-09-14T22:00:00Z"
        mirror = [self.observation(ts, state="clear")]
        remote = [
            self.observation(ts, state="observing"),
            self.observation(ts, pid="stability.below.v1", state="observing"),
            self.observation("2026-09-14T21:00:00Z", state="observing"),
        ]
        merged = dashboard.merge_observations(mirror, remote, 10)
        self.assertEqual(len(merged), 3, "same ts with different policy_id is kept")
        by_pid = {r["policy_id"]: r for r in merged if r["ts"] == ts}
        self.assertEqual(by_pid["responsiveness.below.v1"]["state"], "clear")
        self.assertEqual(merged[0]["ts"], "2026-09-14T21:00:00Z", "oldest first")
        self.assertEqual(len(dashboard.merge_observations(mirror, remote, 2)), 2)

    def test_merge_observations_skips_keyless_records(self):
        merged = dashboard.merge_observations(
            [{"kind": "telemetry.observation", "ts": "t", "policy_id": ""}], [], 5
        )
        self.assertEqual(merged, [])


class TestLiveAnnotations(unittest.TestCase):
    def test_freshness_age_and_stale(self):
        out = dashboard.live_freshness({"written_at": 1000.0}, now=1030.0)
        self.assertEqual(out["age_seconds"], 30.0)
        self.assertFalse(out["stale"])
        out = dashboard.live_freshness({"written_at": 1000.0}, now=1200.0)
        self.assertTrue(out["stale"])

    def test_freshness_missing_written_at_is_stale_with_no_age(self):
        out = dashboard.live_freshness({"snapshot": {}}, now=100.0)
        self.assertIsNone(out["age_seconds"])
        self.assertTrue(out["stale"])

    def test_annotate_live_attaches_explain_and_zone(self):
        policy = {
            "policy_id": "responsiveness.below.v1",
            "metric": "responsiveness",
            "direction": "below",
            "enter": 0.3,
            "exit": 0.5,
            "version": 1,
            "min_dwell_windows": 5,
            "cooldown_windows": 3,
            "value": 0.2,
            "source_available": True,
        }
        payload = {"written_at": 1000.0, "meta": {"policies": [policy]}}
        out = dashboard.annotate_live(payload, now=1010.0)
        self.assertEqual(out["age_seconds"], 10.0)
        self.assertFalse(out["stale"])
        self.assertEqual(policy["samma_zone"], "enter")
        self.assertIn("falls below 0.3", policy["explain"])

    def test_annotate_live_tolerates_missing_meta(self):
        out = dashboard.annotate_live({"written_at": 5.0}, now=6.0)
        self.assertEqual(out["age_seconds"], 1.0)


class TestExplainPolicy(unittest.TestCase):
    def test_below_sentence(self):
        text = dashboard.explain_policy({
            "metric": "responsiveness", "direction": "below", "enter": 0.3,
            "exit": 0.5, "version": 1, "min_dwell_windows": 5, "cooldown_windows": 3,
        })
        self.assertIn("falls below 0.3", text)
        self.assertIn("recovers above 0.5", text)
        self.assertIn("confirms after 5 consecutive windows", text)
        self.assertIn("3-window cooldown before re-entry", text)
        self.assertTrue(text.endswith("observe only (v1)"))

    def test_above_sentence_without_dwell(self):
        text = dashboard.explain_policy({
            "metric": "sandbox_unconfined", "direction": "above", "enter": 0.5,
            "exit": 0.0, "version": 1, "min_dwell_windows": 1, "cooldown_windows": 0,
        })
        self.assertIn("rises above 0.5", text)
        self.assertIn("returns to 0 or less", text)
        self.assertNotIn("confirms after", text)
        self.assertNotIn("cooldown", text)

    def test_unknown_direction_degrades_to_watch_sentence(self):
        text = dashboard.explain_policy({"metric": "x", "enter": 0.1, "exit": 0.2})
        self.assertIn("watches x", text)


class TestSammaZone(unittest.TestCase):
    def test_below_policy_zones(self):
        base = {"direction": "below", "enter": 0.3, "exit": 0.5}
        self.assertEqual(dashboard.samma_zone({**base, "value": 0.2}), "enter")
        self.assertEqual(dashboard.samma_zone({**base, "value": 0.4}), "band")
        self.assertEqual(dashboard.samma_zone({**base, "value": 0.6}), "clear")

    def test_above_policy_zones(self):
        base = {"direction": "above", "enter": 0.5, "exit": 0.0}
        self.assertEqual(dashboard.samma_zone({**base, "value": 0.7}), "enter")
        self.assertEqual(dashboard.samma_zone({**base, "value": 0.25}), "band")
        self.assertEqual(dashboard.samma_zone({**base, "value": 0.0}), "clear")

    def test_unknown_when_value_or_bounds_missing(self):
        self.assertEqual(dashboard.samma_zone({"direction": "below", "enter": 0.3,
                                               "exit": 0.5, "value": None}), "unknown")
        self.assertEqual(dashboard.samma_zone({"direction": "sideways", "enter": 0.3,
                                               "exit": 0.5, "value": 0.4}), "unknown")


class TestEventsFeed(unittest.TestCase):
    def threshold(self, topic):
        return {"event_type": "os_telemetry_threshold", "source": "laksmi",
                "timestamp": "2026-09-14T22:00:00Z", "payload": {"topic": topic}}

    def test_error_is_disclosed_not_an_empty_feed(self):
        out = dashboard.events_feed({"_error": "connection refused"}, 50)
        self.assertFalse(out["feed_ok"])
        self.assertIn("connection refused", out["error"])
        self.assertEqual(out["events"], [])

    def test_empty_feed_is_ok(self):
        out = dashboard.events_feed({"events": []}, 50)
        self.assertTrue(out["feed_ok"])
        self.assertIsNone(out["error"])
        self.assertEqual(out["count"], 0)

    def test_filters_event_types_and_honours_limit(self):
        reply = {"events": [self.threshold("a"), {"event_type": "other"},
                            self.threshold("b")]}
        out = dashboard.events_feed(reply, 1)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["events"][0]["payload"]["topic"], "a")


class TestBridgeSnapshot(unittest.TestCase):
    def test_counts_from_mirror_feeds_down_when_wm_unreachable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "latest.json"), "w", encoding="utf-8") as fh:
                json.dump({"written_at": 1.0, "record": {
                    "kind": "telemetry.window", "ts": "2026-09-14T22:00:00Z",
                    "bridge": {"sandbox_unconfined": 2, "sandbox_degraded": 0,
                               "tetragon_shadow": 1}}}, fh)
            out = dashboard.bridge_snapshot(tmp, "http://127.0.0.1:9", "telemetry", 0.3)
            self.assertEqual(out["counts"]["sandbox_unconfined"], 2)
            self.assertEqual(out["counts_ts"], "2026-09-14T22:00:00Z")
            self.assertFalse(out["feeds"]["bus_ok"])
            self.assertFalse(out["feeds"]["tetragon_ok"])
            self.assertEqual(out["recent"], [])
            self.assertTrue(out["errors"]["bus"])

    def test_no_mirror_keeps_counts_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = dashboard.bridge_snapshot(tmp, "http://127.0.0.1:9", "telemetry", 0.3)
            self.assertIsNone(out["counts"]["tetragon_shadow"])
            self.assertIsNone(out["counts_ts"])


class TestRoutes(unittest.TestCase):
    def test_mandala_page_is_served(self):
        import http.server
        import threading
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            handler = dashboard.build_api(
                tmp, "http://127.0.0.1:9", "http://127.0.0.1:9", "telemetry", 0.2
            )
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                body = urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/mandala", timeout=3
                ).read().decode()
                self.assertIn("MANDALA", body)
                self.assertIn("/api/live", body)
            finally:
                server.shutdown()
                server.server_close()

    def test_unknown_route_is_404(self):
        import http.server
        import threading
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            handler = dashboard.build_api(
                tmp, "http://127.0.0.1:9", "http://127.0.0.1:9", "telemetry", 0.2
            )
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=3)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()


class TestRetentionSummary(unittest.TestCase):
    def test_success_shapes_prune_due(self):
        reply = {
            "status": "success",
            "prune_due": True,
            "basis": "record created_at (identical to telemetry.prune)",
            "inventory": {
                "windows": {
                    "count": 10,
                    "eligible": 2,
                    "oldest_created": "2026-09-01T00:00:00Z",
                    "next_eligible_since": "2026-09-20T00:00:00Z",
                },
                "rollups": {"count": 3, "eligible": 1},
                "observations": {"count": 7, "managed": False},
            },
        }
        summary = dashboard.retention_summary(reply)
        self.assertTrue(summary["available"])
        self.assertTrue(summary["prune_due"])
        self.assertEqual(summary["eligible"], 3)
        self.assertEqual(summary["windows"]["count"], 10)
        self.assertEqual(summary["observations"]["count"], 7)
        self.assertFalse(summary["observations"]["managed"])
        self.assertEqual(summary["next_eligible_since"], "2026-09-20T00:00:00Z")

    def test_pre_915_replies_are_unavailable(self):
        summary = dashboard.retention_summary(
            {"_error": "Unknown tool: 'telemetry.retention'"}
        )
        self.assertFalse(summary["available"])
        self.assertIn("Unknown tool", summary["error"])


class TestGnosisPortal(unittest.TestCase):
    def test_snapshot_discloses_missing_feeds_without_fabricating_zeros(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = dashboard.gnosis_portal_snapshot(
                tmp,
                gate_telemetry_path=os.path.join(tmp, "missing-gate.json"),
                kekkai_stats_path=os.path.join(tmp, "missing-kekkai.json"),
                models_dir=os.path.join(tmp, "missing-models"),
                now=1000.0,
            )
            self.assertEqual(snap["schema"], "gnosis.portal.v1")
            self.assertFalse(snap["lakshmi"]["feed_ok"])
            self.assertFalse(snap["gate_lite"]["feed_ok"])
            self.assertFalse(snap["kekkai"]["feed_ok"])
            self.assertIsNone(snap["sidecar_summary"]["harmony_score"])
            self.assertIsNone(snap["sidecar_summary"]["pre_command_denies"])
            self.assertEqual(snap["sidecar_summary"]["stale_feeds"], ["lakshmi", "gate_lite", "kekkai"])

    def test_snapshot_fuses_lakshmi_gate_lite_and_kekkai_organs_and_route_serves_it(self):
        import http.server
        import threading
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            now = 2000.0
            with open(os.path.join(tmp, "latest.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "written_at": now - 5.0,
                        "snapshot": {"harmony_score": 0.84, "dims": {"stability": {"score": 0.96}}},
                        "meta": {"policies": [], "actuation": {"armed": False}},
                    },
                    fh,
                )
            gate_file = os.path.join(tmp, "gate_lite.json")
            with open(gate_file, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "schema": "gnosis.gate_lite.v1",
                        "written_at": now - 3.0,
                        "gate_id": "gate-lite-1",
                        "runner": {
                            "sandbox_class": "bwrap-landlock",
                            "profile_id": "urn:mandala:runner-profile:bwrap-landlock-v1",
                            "profile_status": "locally_qualified",
                            "executable_digest": "sha256:96896e97",
                        },
                        "slots": {"active": 1},
                        "counters": {
                            "exec_allowed": 4,
                            "exec_denied_pre_command": 2,
                            "exec_denied_covert_egress": 1,
                        },
                        "last_execution": {"receipt_id": "rcpt-001", "exit_code": 0, "egress_enforced": True},
                        "recent_denials": [{"rule": "covert_egress_host"}],
                    },
                    fh,
                )
            models_dir = os.path.join(tmp, "models")
            os.mkdir(models_dir)
            with open(os.path.join(models_dir, "huginn3_cua_school_v2.tm7b"), "wb") as fh:
                fh.write(b"0" * 1024)

            snap = dashboard.gnosis_portal_snapshot(
                tmp,
                gate_telemetry_path=gate_file,
                kekkai_stats_path=os.path.join(tmp, "missing-kekkai.json"),
                models_dir=models_dir,
                now=now,
            )
            self.assertTrue(snap["lakshmi"]["feed_ok"])
            self.assertFalse(snap["lakshmi"]["stale"])
            self.assertTrue(snap["gate_lite"]["feed_ok"])
            self.assertFalse(snap["gate_lite"]["stale"])
            self.assertEqual(snap["sidecar_summary"]["harmony_score"], 0.84)
            self.assertEqual(snap["sidecar_summary"]["sandbox_class"], "bwrap-landlock")
            self.assertEqual(snap["sidecar_summary"]["pre_command_denies"], 3)
            self.assertEqual(snap["sidecar_summary"]["kekkai_organs_installed"], ["huginn-3-cua"])

            handler = dashboard.build_api(
                tmp,
                "http://127.0.0.1:9",
                "http://127.0.0.1:9",
                "telemetry",
                0.2,
                gate_telemetry=gate_file,
                kekkai_stats=os.path.join(tmp, "missing-kekkai.json"),
                models_dir=models_dir,
            )
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                payload = json.loads(
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/gnosis", timeout=3).read().decode()
                )
                self.assertEqual(payload["schema"], "gnosis.portal.v1")
                self.assertEqual(payload["sidecar_summary"]["sandbox_class"], "bwrap-landlock")
                self.assertEqual(payload["sidecar_summary"]["pre_command_denies"], 3)
                page = urllib.request.urlopen(f"http://127.0.0.1:{port}/mandala", timeout=3).read().decode()
                self.assertIn("/api/gnosis", page)

                shell_json = json.loads(
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/shell", timeout=3).read().decode()
                )
                self.assertEqual(shell_json["schema"], "mandala.shell.v1")
                self.assertEqual(len(shell_json["wedges"]), 6)
                for w in shell_json["wedges"]:
                    self.assertTrue(w["why"])
                    self.assertTrue(w["rollback_hint"])
                shell_html = urllib.request.urlopen(f"http://127.0.0.1:{port}/shell", timeout=3).read().decode()
                self.assertIn("MANDALA SHELL", shell_html)
                self.assertIn("/api/shell", shell_html)
            finally:
                server.shutdown()
                server.server_close()

    def test_xp_cockpit_readonly_api_endpoints(self):
        import sqlite3
        import threading
        import urllib.request
        with tempfile.TemporaryDirectory() as tmp:
            adb = os.path.join(tmp, "agent_sheets.db")
            con = sqlite3.connect(adb)
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute(
                """CREATE TABLE agent_sheets (
                    agent_id TEXT PRIMARY KEY, schema_version TEXT, peer_tier TEXT,
                    level INTEGER, xp_total INTEGER, xp_next_level INTEGER, sphere_tier INTEGER,
                    unlocked_nodes_json TEXT, equipped_ap_nodes_json TEXT, posture TEXT,
                    ap_base_max INTEGER, ap_lakshmi_multiplier REAL, ap_posture_modifier REAL,
                    ap_effective_max INTEGER, ap_used_session INTEGER, host_regime TEXT,
                    stats_json TEXT, alignment_json TEXT, streak_json TEXT,
                    key_spheres_json TEXT, last_cpr_sha256 TEXT, last_demotion_json TEXT, updated_at TEXT
                )"""
            )
            con.execute(
                "INSERT INTO agent_sheets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "hydrogen-builder", "lakshmi-agent-sheet/1.1", "local", 7, 1480, 2250, 2,
                    '["obs.fs_read"]', '["obs.fs_read"]', "on_clock", 24, 0.6, 1.0, 14, 6, "conserve",
                    '{"calibration":0.92}', '{"dharma_score":0.98}', '{"clean_verified_runs":44}',
                    '[]', None, None, "2026-12-27T00:00:00+00:00",
                ),
            )
            con.execute(
                """CREATE TABLE key_spheres (
                    pass_id TEXT PRIMARY KEY, jti TEXT, issuer_did TEXT, grantee_agent_id TEXT,
                    allowed_operations_json TEXT, scope_root TEXT, net_allowlist_json TEXT,
                    max_spend_usdc REAL, ttl_s INTEGER, fork_depth INTEGER, status TEXT,
                    created_at TEXT, expires_at TEXT, consumed_at TEXT
                )"""
            )
            con.execute(
                "INSERT INTO key_spheres VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "ks-1", "jti-1", "did:key:lucas", "hydrogen-builder", '["git.push"]',
                    "/repo", '[]', 0.0, 900, 0, "minted", "2026-12-27T00:00:00+00:00",
                    "2026-12-27T00:15:00+00:00", None,
                ),
            )
            con.commit()
            con.close()

            pdb = os.path.join(tmp, "pattern_ledger.db")
            pcon = sqlite3.connect(pdb)
            pcon.execute("PRAGMA journal_mode=WAL;")
            pcon.execute(
                """CREATE TABLE patterns (
                    agent_id TEXT, pattern_hash TEXT, tool_name TEXT, exec_basename TEXT,
                    flag_shape TEXT, scope_root_class TEXT, mutates_disk INTEGER,
                    touches_network INTEGER, payload_bucket TEXT, alpha REAL, beta REAL,
                    n_clean INTEGER, d_sessions INTEGER, non_promotable INTEGER,
                    last_session_id TEXT, last_lane TEXT, last_s_score REAL, promoted_at TEXT, updated_at TEXT,
                    PRIMARY KEY (agent_id, pattern_hash)
                )"""
            )
            pcon.execute(
                """CREATE TABLE shadow_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent_id TEXT, session_id TEXT,
                    pattern_hash TEXT, tool_name TEXT, exec_basename TEXT, flag_shape TEXT,
                    scope_root_class TEXT, mutates_disk INTEGER, touches_network INTEGER,
                    payload_bucket TEXT, non_promotable INTEGER, s_score REAL, lane TEXT,
                    triage_status TEXT, preview TEXT
                )"""
            )
            pcon.execute(
                "INSERT INTO shadow_observations (ts, agent_id, session_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class, mutates_disk, touches_network, payload_bucket, non_promotable, s_score, lane, triage_status, preview) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (1000.0, "hydrogen-builder", "s1", "abc", "run_command", "pytest", "-q", "repo_workspace", 0, 0, "small(<1KB)", 0, 0.55, "amber", "pending", "pytest -q"),
            )
            pcon.commit()
            pcon.close()

            with open(os.path.join(tmp, "sphere_grid_v1.json"), "w", encoding="utf-8") as fh:
                json.dump({"schema": "lakshmi-sphere-grid/1.0", "tiers": [], "constellations": [], "nodes": [{"id": "obs.fs_read"}]}, fh)

            handler_cls = dashboard.build_api(tmp, "http://127.0.0.1:9", "http://127.0.0.1:9", "telemetry", 0.2)
            server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                agents = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/agents", timeout=3).read().decode())
                self.assertTrue(agents["feed_ok"])
                self.assertEqual(agents["count"], 1)
                self.assertEqual(agents["agents"][0]["agent_id"], "hydrogen-builder")
                self.assertEqual(agents["agents"][0]["ap"]["effective_max"], 14)

                grid = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sphere-grid", timeout=3).read().decode())
                self.assertTrue(grid["feed_ok"])
                self.assertEqual(len(grid["nodes"]), 1)

                nq = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/novelty-queue?lane=amber", timeout=3).read().decode())
                self.assertTrue(nq["feed_ok"])
                self.assertEqual(nq["count"], 1)
                self.assertEqual(nq["items"][0]["lane"], "amber")

                ks = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/key-spheres", timeout=3).read().decode())
                self.assertTrue(ks["feed_ok"])
                self.assertEqual(ks["count"], 1)
                self.assertEqual(ks["key_spheres"][0]["pass_id"], "ks-1")
            finally:
                server.shutdown()
                server.server_close()


class TestLoomMirror(unittest.TestCase):
    S1_XP_MCP_DIR = "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit-wt-c082-loom/tools/wm-xp-mcp"

    def _serve(self, tmp, **build_kwargs):
        import threading

        handler_cls = dashboard.build_api(
            tmp, "http://127.0.0.1:9", "http://127.0.0.1:9", "telemetry", 0.2, **build_kwargs
        )
        server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, server.server_address[1]

    def test_get_api_loom_against_s1_engine_and_no_sys_pollution(self):
        import sys
        import urllib.request

        if not os.path.isfile(os.path.join(self.S1_XP_MCP_DIR, "engine.py")):
            self.skipTest("S1 engine.py worktree not present")

        path_before = list(sys.path)
        had_engine = "engine" in sys.modules
        orig_actuation = os.environ.get("WM_ACTUATION")
        with tempfile.TemporaryDirectory() as tmp:
            server, port = self._serve(tmp, xp_mcp_dir=self.S1_XP_MCP_DIR)
            try:
                base = json.loads(
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/loom", timeout=5).read().decode()
                )
                self.assertEqual(base["schema"], "wm-open-loops/1.0")
                self.assertTrue(base["available"])
                self.assertTrue(base["read_only"])
                self.assertEqual(base["mirror"], "lakshmi")
                self.assertIsInstance(base["aci"], dict)
                self.assertIsInstance(base["items"], list)

                full = json.loads(
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/loom?include_all=1&include_stars=true",
                        timeout=5,
                    ).read().decode()
                )
                self.assertTrue(full["available"])
                self.assertTrue(full["read_only"])
                self.assertTrue(full["include_all"])
                self.assertTrue(full["include_stars"])
                stars = full.get("stars")
                self.assertIsInstance(stars, list)
                for row in stars:
                    self.assertEqual(len(row), 4)
                    for val in row:
                        self.assertIsInstance(val, (int, float))
                        self.assertNotIsInstance(val, bool)
            finally:
                server.shutdown()
                server.server_close()

        self.assertEqual(sys.path, path_before)
        self.assertEqual("engine" in sys.modules, had_engine)
        self.assertEqual(os.environ.get("WM_ACTUATION"), orig_actuation)

    def test_missing_wm_xp_mcp_dir_degrades_to_200_uninit(self):
        import urllib.request
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = os.path.join(tmp, "does-not-exist")
            with mock.patch.dict(os.environ, {"WM_XP_MCP_DIR": missing_dir}, clear=False):
                server, port = self._serve(tmp)
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/loom", timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        payload = json.loads(resp.read().decode())
                    self.assertEqual(payload["schema"], "wm-open-loops/1.0")
                    self.assertFalse(payload["available"])
                    self.assertTrue(payload["read_only"])
                    self.assertEqual(payload["mirror"], "lakshmi")
                    self.assertEqual(payload["items"], [])
                    self.assertEqual(payload["aci"], {"status": "uninit"})
                    self.assertTrue(payload["error"])
                finally:
                    server.shutdown()
                    server.server_close()

    def test_loom_reader_signature_compat_and_error_handling(self):
        import urllib.request

        def legacy_reader():
            return {"schema": "wm-open-loops/1.0", "available": True, "items": [{"id": "l1"}], "aci": {"status": "uninit"}}

        def broken_reader(include_all=False, include_stars=False):
            raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            server, port = self._serve(tmp, loom_reader=legacy_reader)
            try:
                payload = json.loads(
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/loom?include_all=1&include_stars=1", timeout=3
                    ).read().decode()
                )
                self.assertTrue(payload["available"])
                self.assertTrue(payload["read_only"])
                self.assertEqual(payload["mirror"], "lakshmi")
                self.assertEqual(len(payload["items"]), 1)
            finally:
                server.shutdown()
                server.server_close()

            server, port = self._serve(tmp, loom_reader=broken_reader)
            try:
                payload = json.loads(
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/loom", timeout=3).read().decode()
                )
                self.assertFalse(payload["available"])
                self.assertTrue(payload["read_only"])
                self.assertEqual(payload["aci"], {"status": "uninit"})
                self.assertIn("boom", payload["error"])
            finally:
                server.shutdown()
                server.server_close()

    def test_write_methods_rejected_with_501(self):
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            handler_cls = dashboard.build_api(tmp, "http://127.0.0.1:9", "http://127.0.0.1:9", "telemetry", 0.2)
            for method in ("do_POST", "do_PUT", "do_DELETE", "do_PATCH"):
                self.assertFalse(hasattr(handler_cls, method), f"unexpected write handler {method}")
            server, port = self._serve(tmp)
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/loom",
                    data=b"{}",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(ctx.exception.code, 501)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
