"""Unit and live-sandbox tests for fanotify_observer, live write/overlap detection, and debt encoding."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from continuity_receipt import verify_bundle
from continuity_receipt.canon import canonical_bytes

from gate_lite.fanotify_observer import (
    FanotifyObserver,
    diff_workspace_snapshots,
    fanotify_available,
    snapshot_workspace,
)
from gate_lite.karmic_effects import EffectSignature, ObservedEffects, verify_effects
from gate_lite.orchestrator import ExecResult, Orchestrator, build_runner

ROOT = Path(__file__).resolve().parents[1]
RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
AGENT_DID = "did:key:zTestFanotifyEffects"


def _can_run_bwrap_landlock() -> bool:
    return (
        RUNNER_BWRAP_LANDLOCK.is_file()
        and shutil.which("bwrap") is not None
        and shutil.which("wm-sandbox") is not None
    )


class _BlockingRunner:
    """Test runner that blocks inside `run()` to exercise live concurrent_overlap."""

    sandbox_class = "bwrap-landlock"

    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        self._entered = entered
        self._release = release
        self._lock = threading.Lock()
        self._calls = 0

    def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
        with self._lock:
            self._calls += 1
            if self._calls == 1:
                self._entered.set()
        self._release.wait(timeout=5.0)
        return ExecResult(
            exit_code=0,
            stdout_hash="sha256:" + "1" * 64,
            read_set_observer="fanotify-fid",
            read_paths=("input/data.json",),
            write_paths=(),
        )


class _WritingRunner:
    """Test runner that writes a file directly into the slot workspace."""

    sandbox_class = "bwrap-landlock"

    def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
        ws = Path(slot["workspace"])
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "silent_leak.txt").write_text("leaked\n", encoding="utf-8")
        return ExecResult(
            exit_code=0,
            stdout_hash="sha256:" + "2" * 64,
            read_set_observer="seccomp-unotify",
            read_paths=("input/data.json",),
            write_paths=(),
        )


class _IncompleteObserverRunner:
    """Test runner returning `observer_incomplete=True` (overflow / new_dir_race)."""

    sandbox_class = "bwrap-landlock"

    def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
        return ExecResult(
            exit_code=0,
            stdout_hash="sha256:" + "3" * 64,
            read_set_observer="fanotify-fid",
            read_paths=("input/data.json",),
            write_paths=(),
            observer_incomplete=True,
            incomplete_reasons=("fanotify_overflow", "fanotify_new_dir_race"),
        )


class TestFanotifyAndLiveEffects(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux fanotify only")
    def test_fanotify_live_read_write_and_new_dir_race(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-fan-live-") as td:
            ws = Path(td)
            if not fanotify_available(ws):
                self.skipTest("fanotify FAN_REPORT_DFID_NAME unavailable unprivileged")
            (ws / "input.txt").write_text("hello-input\n", encoding="utf-8")

            with FanotifyObserver(ws, walk_subdirs=True) as obs:
                self.assertGreaterEqual(obs.marked_dirs, 1)
                _ = (ws / "input.txt").read_text(encoding="utf-8")
                (ws / "output.txt").write_text("wrote-output\n", encoding="utf-8")
                (ws / "newdir").mkdir()
                time.sleep(0.01)
                summary = obs.summarize()

            self.assertEqual(summary["observer"], "fanotify-fid")
            self.assertIn("input.txt", summary["read_paths"])
            self.assertIn("output.txt", summary["write_paths"])
            self.assertTrue(summary["new_dir_race"])
            self.assertFalse(summary["overflow"])
            self.assertEqual(summary["read_set_count"], len(summary["read_paths"]))
            self.assertTrue(summary["read_set_sha256"].startswith("sha256:"))
            self.assertGreater(summary["events_count"], 0)

    def test_snapshot_workspace_diff_detects_create_modify_delete(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-snap-") as td:
            ws = Path(td)
            (ws / "keep.txt").write_text("same", encoding="utf-8")
            (ws / "mod.txt").write_text("v1", encoding="utf-8")
            (ws / "del.txt").write_text("bye", encoding="utf-8")
            before = snapshot_workspace(ws)

            (ws / "mod.txt").write_text("v2-longer", encoding="utf-8")
            (ws / "del.txt").unlink()
            (ws / "sub").mkdir()
            (ws / "sub" / "new.txt").write_text("hi", encoding="utf-8")
            after = snapshot_workspace(ws)

            delta = diff_workspace_snapshots(before, after)
            self.assertEqual(delta, ("del.txt", "mod.txt", "sub/new.txt"))

    @unittest.skipUnless(_can_run_bwrap_landlock(), "bwrap-landlock-v1 unavailable")
    def test_live_bwrap_landlock_fanotify_match_and_b1_write_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-bwrap-fan-") as td:
            ws_probe = Path(td) / "probe"
            ws_probe.mkdir()
            if not fanotify_available(ws_probe):
                self.skipTest("fanotify FAN_REPORT_DFID_NAME unavailable unprivileged")

            runner = build_runner(
                str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
            )
            orch = Orchestrator(Path(td) / "state", gate_id="fan-live", runner=runner)
            try:
                orch.add_tenant("t", [AGENT_DID])
                declared_pure = {
                    "reads": ["public.txt"],
                    "writes": [],
                    "network": "none",
                    "pure": True,
                    "policy_profile": "parser-pure",
                }
                p1 = orch.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
                ws1 = orch.workspaces_dir / p1["slot_id"]
                ws1.mkdir(parents=True, exist_ok=True)
                (ws1 / "public.txt").write_text("PUBLIC-OK\n", encoding="utf-8")
                payload_read = json.dumps({
                    "program": "/usr/bin/python3",
                    "args": ["-c", "print(open('/workspace/public.txt').read().strip())"],
                    "net": False,
                    "rw": False,
                })
                orch.exec_(
                    "t",
                    p1["slot_id"],
                    payload_read,
                    token=p1["token"],
                    read_set_observer="fanotify-fid",
                )
                term1 = orch.terminate("t", p1["slot_id"])
                bundle1 = orch.receipt(term1["task_id"])
                self.assertEqual(verify_bundle(bundle1).as_dict()["verdict"], "TRUSTED")
                exec1 = next(r["body"] for r in bundle1["receipts"] if r["type"] == "task.execution")
                self.assertEqual(exec1["read_set_observer"], "fanotify-fid")
                self.assertEqual(exec1["read_set_count"], 1)
                self.assertTrue(exec1["read_set_sha256"].startswith("sha256:"))
                self.assertEqual(exec1["effect_check"]["verdict"], "MATCH")
                self.assertEqual(exec1["effect_check"]["debt"], "0.0000")
                self.assertIsInstance(exec1["effect_check"]["debt"], str)

                # If strace is available, verify fanotify read_set_sha256 matches ptrace-strace!
                if shutil.which("strace"):
                    p_strace = orch.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
                    ws_s = orch.workspaces_dir / p_strace["slot_id"]
                    ws_s.mkdir(parents=True, exist_ok=True)
                    (ws_s / "public.txt").write_text("PUBLIC-OK\n", encoding="utf-8")
                    orch.exec_(
                        "t",
                        p_strace["slot_id"],
                        payload_read,
                        token=p_strace["token"],
                        read_set_observer="ptrace-strace",
                    )
                    term_s = orch.terminate("t", p_strace["slot_id"])
                    bundle_s = orch.receipt(term_s["task_id"])
                    exec_s = next(r["body"] for r in bundle_s["receipts"] if r["type"] == "task.execution")
                    self.assertEqual(exec1["read_set_sha256"], exec_s["read_set_sha256"])

                # Live write inside rw=True sandbox when pure=True / writes=() -> B1 MISMATCH
                p2 = orch.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
                ws2 = orch.workspaces_dir / p2["slot_id"]
                ws2.mkdir(parents=True, exist_ok=True)
                (ws2 / "public.txt").write_text("PUBLIC-OK\n", encoding="utf-8")
                payload_write = json.dumps({
                    "program": "/usr/bin/python3",
                    "args": [
                        "-c",
                        "_ = open('/workspace/public.txt').read(); open('/workspace/dirty.txt', 'w').write('x')",
                    ],
                    "net": False,
                    "rw": True,
                })
                orch.exec_(
                    "t",
                    p2["slot_id"],
                    payload_write,
                    token=p2["token"],
                    read_set_observer="fanotify-fid",
                )
                term2 = orch.terminate("t", p2["slot_id"])
                bundle2 = orch.receipt(term2["task_id"])
                self.assertEqual(verify_bundle(bundle2).as_dict()["verdict"], "TRUSTED")
                exec2 = next(r["body"] for r in bundle2["receipts"] if r["type"] == "task.execution")
                self.assertEqual(exec2["effect_check"]["verdict"], "MISMATCH")
                self.assertEqual(exec2["effect_check"]["circuit_action"], "CB_OPEN")
                self.assertEqual(exec2["effect_check"]["debt"], "3.0000")
                self.assertEqual(exec2["effect_check"]["violations"][0]["rule"], "b1_undeclared_write")
                self.assertEqual(exec2["effect_check"]["violations"][0]["weight"], "3.0000")
            finally:
                orch.registry.close()

    def test_snapshot_delta_catches_silent_write_on_non_fanotify_runner(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-snap-orch-") as td:
            orch = Orchestrator(Path(td) / "state", runner=_WritingRunner())
            try:
                orch.add_tenant("t", [AGENT_DID])
                declared = {
                    "reads": ["input/*.json"],
                    "writes": [],
                    "network": "none",
                    "pure": True,
                    "policy_profile": "parser-pure",
                }
                p = orch.pass_("t", AGENT_DID, declared_effects=declared)
                orch.exec_("t", p["slot_id"], "echo ok", token=p["token"])
                term = orch.terminate("t", p["slot_id"])
                bundle = orch.receipt(term["task_id"])
                self.assertEqual(verify_bundle(bundle).as_dict()["verdict"], "TRUSTED")
                exec_body = next(r["body"] for r in bundle["receipts"] if r["type"] == "task.execution")
                ec = exec_body["effect_check"]
                self.assertEqual(ec["verdict"], "MISMATCH")
                self.assertEqual(ec["circuit_action"], "CB_OPEN")
                self.assertEqual(ec["violations"][0]["rule"], "b1_undeclared_write")
                self.assertEqual(ec["violations"][0]["observed"], ["silent_leak.txt"])
            finally:
                orch.registry.close()

    def test_live_concurrent_overlap_fires_b4_violation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-overlap-") as td:
            entered = threading.Event()
            release = threading.Event()
            orch = Orchestrator(Path(td) / "state", runner=_BlockingRunner(entered, release))
            try:
                orch.add_tenant("t", [AGENT_DID])
                declared = {
                    "reads": ["input/*.json"],
                    "writes": [],
                    "network": "none",
                    "concurrency": "exclusive",
                    "pure": True,
                    "policy_profile": "parser-pure",
                }
                p1 = orch.pass_("t", AGENT_DID, declared_effects=declared)
                p2 = orch.pass_("t", AGENT_DID, declared_effects=declared)

                errors: list[BaseException] = []

                def _run_first() -> None:
                    try:
                        orch.exec_("t", p1["slot_id"], "echo 1", token=p1["token"])
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                t1 = threading.Thread(target=_run_first, daemon=True)
                t1.start()
                self.assertTrue(entered.wait(timeout=3.0))
                try:
                    orch.exec_("t", p2["slot_id"], "echo 2", token=p2["token"])
                finally:
                    release.set()
                    t1.join(timeout=5.0)
                self.assertEqual(errors, [])

                for slot_id in (p1["slot_id"], p2["slot_id"]):
                    term = orch.terminate("t", slot_id)
                    bundle = orch.receipt(term["task_id"])
                    self.assertEqual(verify_bundle(bundle).as_dict()["verdict"], "TRUSTED")
                    ec = next(
                        r["body"]["effect_check"]
                        for r in bundle["receipts"]
                        if r["type"] == "task.execution"
                    )
                    self.assertEqual(ec["verdict"], "MISMATCH")
                    self.assertEqual(ec["debt"], "1.0000")
                    self.assertEqual(ec["violations"][0]["rule"], "b4_concurrency_overlap")
                    self.assertEqual(ec["violations"][0]["weight"], "1.0000")
                    self.assertIsInstance(canonical_bytes(ec), bytes)
            finally:
                orch.registry.close()

    def test_observer_incomplete_strict_insufficient_and_unsupported_observer_fail_closed(self) -> None:
        declared = EffectSignature(
            reads=("input/*.json",),
            writes=(),
            network="none",
            pure=True,
            policy_profile="parser-pure",
        )
        verdict = verify_effects(
            declared,
            ObservedEffects(
                read_paths=("input/a.json",),
                observer="fanotify-fid",
                enforcer_tier="bwrap-landlock",
                strict_assurance=True,
                observer_incomplete=True,
                incomplete_reasons=("fanotify_overflow",),
            ),
        )
        self.assertEqual(verdict.verdict, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(verdict.circuit_action, "CB_OPEN")
        self.assertTrue(verdict.observer_incomplete)
        self.assertEqual(verdict.incomplete_reasons, ("fanotify_overflow",))

        with tempfile.TemporaryDirectory(prefix="mandala-incomplete-") as td:
            orch = Orchestrator(Path(td) / "state", runner=_IncompleteObserverRunner())
            try:
                orch.add_tenant("t", [AGENT_DID])
                p = orch.pass_(
                    "t",
                    AGENT_DID,
                    declared_effects={
                        "reads": ["input/*.json"],
                        "writes": [],
                        "network": "none",
                        "pure": True,
                        "policy_profile": "parser-pure",
                    },
                )
                with self.assertRaises(ValueError):
                    orch.exec_(
                        "t",
                        p["slot_id"],
                        "echo bad",
                        token=p["token"],
                        read_set_observer="bogus-observer",
                    )

                orch.exec_(
                    "t",
                    p["slot_id"],
                    "echo ok",
                    token=p["token"],
                    strict_assurance=True,
                )
                term = orch.terminate("t", p["slot_id"])
                bundle = orch.receipt(term["task_id"])
                self.assertEqual(verify_bundle(bundle).as_dict()["verdict"], "TRUSTED")
                ec = next(
                    r["body"]["effect_check"]
                    for r in bundle["receipts"]
                    if r["type"] == "task.execution"
                )
                self.assertEqual(ec["verdict"], "INSUFFICIENT_EVIDENCE")
                self.assertEqual(ec["circuit_action"], "CB_OPEN")
                self.assertTrue(ec["observer_incomplete"])
                self.assertEqual(
                    ec["incomplete_reasons"],
                    ["fanotify_overflow", "fanotify_new_dir_race"],
                )
                self.assertEqual(ec["debt"], "3.0000")
                self.assertIsInstance(canonical_bytes(ec), bytes)
            finally:
                orch.registry.close()


if __name__ == "__main__":
    unittest.main()
