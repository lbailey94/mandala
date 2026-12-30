"""Unit and live-sandbox tests for fanotify_observer, live write/overlap detection, and debt encoding."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from continuity_receipt import verify_bundle
from continuity_receipt.canon import canonical_bytes

from gate_lite.fanotify_observer import (
    FanotifyObserver,
    diff_workspace_snapshots,
    fanotify_available,
    snapshot_workspace,
)
from gate_lite.karmic_effects import EffectSignature, ObservedEffects, verify_effects
from gate_lite.orchestrator import ExecResult, Orchestrator, PolicyError, build_runner

ROOT = Path(__file__).resolve().parents[1]
RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
RUNNER_LANDLOCK_WM = ROOT / "runners/landlock-wm-v1/mandala-sandbox-landlock"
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

    @unittest.skipUnless(_can_run_bwrap_landlock(), "bwrap-landlock-v1 unavailable")
    def test_auto_select_fanotify_fid_and_overrides_on_live_bwrap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-auto-obs-") as td:
            tmp_path = Path(td)
            if not fanotify_available(tmp_path):
                self.skipTest("fanotify FAN_REPORT_DFID_NAME unavailable unprivileged")
            runner = build_runner(
                str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
            )
            orch = Orchestrator(tmp_path / "state", runner=runner)
            try:
                orch.add_tenant("t", [AGENT_DID])
                effects = {
                    "reads": ["public.txt"],
                    "writes": [],
                    "network": "none",
                    "pure": True,
                    "policy_profile": "parser-pure",
                }

                # 1) Omitted declared_effects -> 'none'
                p0 = orch.pass_("t", AGENT_DID)
                ws0 = orch.workspaces_dir / p0["slot_id"]
                ws0.mkdir(parents=True, exist_ok=True)
                (ws0 / "public.txt").write_text("ok\n", encoding="utf-8")
                payload = json.dumps({
                    "program": "/usr/bin/python3",
                    "args": ["-c", "print(open('/workspace/public.txt').read().strip())"],
                    "net": False,
                    "rw": False,
                })
                orch.exec_("t", p0["slot_id"], payload, token=p0["token"])
                b0 = orch.receipt(orch.terminate("t", p0["slot_id"])["task_id"])
                eb0 = next(r["body"] for r in b0["receipts"] if r["type"] == "task.execution")
                self.assertEqual(eb0["read_set_observer"], "none")

                # 2) With declared_effects & omitted read_set_observer -> auto-select 'fanotify-fid'
                p1 = orch.pass_("t", AGENT_DID, declared_effects=effects)
                ws1 = orch.workspaces_dir / p1["slot_id"]
                ws1.mkdir(parents=True, exist_ok=True)
                (ws1 / "public.txt").write_text("ok\n", encoding="utf-8")
                orch.exec_("t", p1["slot_id"], payload, token=p1["token"])
                b1 = orch.receipt(orch.terminate("t", p1["slot_id"])["task_id"])
                eb1 = next(r["body"] for r in b1["receipts"] if r["type"] == "task.execution")
                self.assertEqual(eb1["read_set_observer"], "fanotify-fid")
                self.assertEqual(eb1["effect_check"]["verdict"], "MATCH")

                # 3) Explicit 'none' override preserved
                p2 = orch.pass_("t", AGENT_DID, declared_effects=effects)
                ws2 = orch.workspaces_dir / p2["slot_id"]
                ws2.mkdir(parents=True, exist_ok=True)
                (ws2 / "public.txt").write_text("ok\n", encoding="utf-8")
                orch.exec_(
                    "t", p2["slot_id"], payload, token=p2["token"], read_set_observer="none"
                )
                b2 = orch.receipt(orch.terminate("t", p2["slot_id"])["task_id"])
                eb2 = next(r["body"] for r in b2["receipts"] if r["type"] == "task.execution")
                self.assertEqual(eb2["read_set_observer"], "none")
                self.assertEqual(eb2["effect_check"]["verdict"], "INSUFFICIENT_EVIDENCE")

                # 4) Explicit 'ptrace-strace' override preserved (if strace available)
                if shutil.which("strace"):
                    p3 = orch.pass_("t", AGENT_DID, declared_effects=effects)
                    ws3 = orch.workspaces_dir / p3["slot_id"]
                    ws3.mkdir(parents=True, exist_ok=True)
                    (ws3 / "public.txt").write_text("ok\n", encoding="utf-8")
                    orch.exec_(
                        "t",
                        p3["slot_id"],
                        payload,
                        token=p3["token"],
                        read_set_observer="ptrace-strace",
                    )
                    b3 = orch.receipt(orch.terminate("t", p3["slot_id"])["task_id"])
                    eb3 = next(r["body"] for r in b3["receipts"] if r["type"] == "task.execution")
                    self.assertEqual(eb3["read_set_observer"], "ptrace-strace")
                    self.assertEqual(eb3["effect_check"]["verdict"], "MATCH")
            finally:
                orch.registry.close()

    @unittest.skipUnless(_can_run_bwrap_landlock(), "bwrap-landlock-v1 unavailable")
    def test_auto_select_fanotify_unavailable_strict_and_nonstrict(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-fan-unavail-") as td:
            tmp_path = Path(td)
            runner = build_runner(
                str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
            )
            orch = Orchestrator(tmp_path / "state", runner=runner)
            try:
                orch.add_tenant("t", [AGENT_DID])
                effects = {
                    "reads": ["public.txt"],
                    "writes": [],
                    "network": "none",
                    "pure": True,
                    "policy_profile": "parser-pure",
                }
                payload = json.dumps({
                    "program": "/usr/bin/python3",
                    "args": ["-c", "print(open('/workspace/public.txt').read().strip())"],
                    "net": False,
                    "rw": False,
                })

                # Strict mode: fail closed BEFORE spawning and BEFORE consuming JTI
                p_strict = orch.pass_("t", AGENT_DID, declared_effects=effects)
                ws_s = orch.workspaces_dir / p_strict["slot_id"]
                ws_s.mkdir(parents=True, exist_ok=True)
                (ws_s / "public.txt").write_text("ok\n", encoding="utf-8")
                with mock.patch("gate_lite.orchestrator.fanotify_available", return_value=False):
                    with self.assertRaises(PolicyError) as ctx:
                        orch.exec_(
                            "t",
                            p_strict["slot_id"],
                            payload,
                            token=p_strict["token"],
                            strict_assurance=True,
                        )
                    self.assertEqual(ctx.exception.rule, "observer_unavailable")
                    self.assertEqual(ctx.exception.target, "read_set_observer")

                # Verify JTI was NOT burned when strict mode failed closed
                if fanotify_available(tmp_path):
                    orch.exec_(
                        "t",
                        p_strict["slot_id"],
                        payload,
                        token=p_strict["token"],
                        strict_assurance=True,
                    )
                    orch.terminate("t", p_strict["slot_id"])

                # Non-strict mode: fall back to 'none' with INSUFFICIENT_EVIDENCE + fanotify_unavailable
                p_nonstrict = orch.pass_("t", AGENT_DID, declared_effects=effects)
                ws_ns = orch.workspaces_dir / p_nonstrict["slot_id"]
                ws_ns.mkdir(parents=True, exist_ok=True)
                (ws_ns / "public.txt").write_text("ok\n", encoding="utf-8")
                with mock.patch("gate_lite.orchestrator.fanotify_available", return_value=False):
                    orch.exec_(
                        "t",
                        p_nonstrict["slot_id"],
                        payload,
                        token=p_nonstrict["token"],
                        strict_assurance=False,
                    )
                b_ns = orch.receipt(orch.terminate("t", p_nonstrict["slot_id"])["task_id"])
                eb_ns = next(r["body"] for r in b_ns["receipts"] if r["type"] == "task.execution")
                self.assertEqual(eb_ns["read_set_observer"], "none")
                ec_ns = eb_ns["effect_check"]
                self.assertEqual(ec_ns["verdict"], "INSUFFICIENT_EVIDENCE")
                self.assertEqual(ec_ns["circuit_action"], "WARN")
                self.assertTrue(ec_ns["observer_incomplete"])
                self.assertIn("fanotify_unavailable", ec_ns["incomplete_reasons"])
            finally:
                orch.registry.close()

    def test_custom_runner_writable_tmpdir_catches_b1_write(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-custom-tmp-") as td:
            tmp_path = Path(td)
            runner_tmp = tmp_path / "runner_tmp"
            runner_tmp.mkdir()

            class _TmpWritingRunner:
                sandbox_class = "landlock"
                writable_tmpdir = runner_tmp

                def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
                    (runner_tmp / "leak.txt").write_text("leaked\n", encoding="utf-8")
                    return ExecResult(
                        exit_code=0,
                        stdout_hash="sha256:" + "4" * 64,
                        read_set_observer="fanotify-fid",
                        read_paths=("input.txt",),
                        write_paths=(),
                    )

            orch = Orchestrator(tmp_path / "state", runner=_TmpWritingRunner())
            try:
                orch.add_tenant("t", [AGENT_DID])
                p = orch.pass_(
                    "t",
                    AGENT_DID,
                    declared_effects={
                        "reads": ["input.txt"],
                        "writes": [],
                        "network": "none",
                        "pure": True,
                        "policy_profile": "parser-pure",
                    },
                )
                orch.exec_("t", p["slot_id"], "echo hi", token=p["token"])
                b = orch.receipt(orch.terminate("t", p["slot_id"])["task_id"])
                ec = next(
                    r["body"]["effect_check"]
                    for r in b["receipts"]
                    if r["type"] == "task.execution"
                )
                self.assertEqual(ec["verdict"], "MISMATCH")
                self.assertEqual(ec["circuit_action"], "CB_OPEN")
                self.assertTrue(
                    any(v["rule"] == "b1_undeclared_write" and "/tmp/leak.txt" in v["observed"] for v in ec["violations"])
                )
            finally:
                orch.registry.close()

    @unittest.skipUnless(
        sys.platform.startswith("linux")
        and RUNNER_LANDLOCK_WM.is_file()
        and shutil.which("wm-sandbox") is not None,
        "landlock-wm-v1 or wm-sandbox unavailable",
    )
    def test_live_landlock_catches_tmpdir_and_direct_tmp_leaks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-ll-tmp-") as td:
            tmp_path = Path(td)
            if not fanotify_available(tmp_path):
                self.skipTest("fanotify FAN_REPORT_DFID_NAME unavailable unprivileged")
            runner = build_runner(
                str(RUNNER_LANDLOCK_WM), slice_mode=False, sandbox_class="landlock"
            )
            orch = Orchestrator(tmp_path / "state", runner=runner)
            direct_leak = Path(f"/tmp/mandala-b1-direct-leak-{os.getpid()}.txt")
            try:
                orch.add_tenant("t", [AGENT_DID])
                effects = {
                    "reads": ["public.txt"],
                    "writes": [],
                    "network": "none",
                    "pure": True,
                    "policy_profile": "parser-pure",
                }

                # 1) $TMPDIR/leak.txt
                p1 = orch.pass_("t", AGENT_DID, declared_effects=effects)
                ws1 = orch.workspaces_dir / p1["slot_id"]
                ws1.mkdir(parents=True, exist_ok=True)
                (ws1 / "public.txt").write_text("ok\n", encoding="utf-8")
                payload1 = json.dumps({
                    "program": "/usr/bin/python3",
                    "args": [
                        "-c",
                        "import os; open(os.path.join(os.environ['TMPDIR'], 'leak.txt'), 'w').write('x')",
                    ],
                    "net": False,
                    "rw": False,
                })
                orch.exec_("t", p1["slot_id"], payload1, token=p1["token"])
                b1 = orch.receipt(orch.terminate("t", p1["slot_id"])["task_id"])
                ec1 = next(
                    r["body"]["effect_check"]
                    for r in b1["receipts"]
                    if r["type"] == "task.execution"
                )
                self.assertEqual(ec1["verdict"], "MISMATCH")
                self.assertEqual(ec1["circuit_action"], "CB_OPEN")
                self.assertTrue(
                    any(v["rule"] == "b1_undeclared_write" and "/tmp/leak.txt" in v["observed"] for v in ec1["violations"])
                )

                # 2) Direct /tmp/mandala-b1-direct-leak-*.txt bypassing $TMPDIR
                p2 = orch.pass_("t", AGENT_DID, declared_effects=effects)
                ws2 = orch.workspaces_dir / p2["slot_id"]
                ws2.mkdir(parents=True, exist_ok=True)
                (ws2 / "public.txt").write_text("ok\n", encoding="utf-8")
                payload2 = json.dumps({
                    "program": "/usr/bin/python3",
                    "args": [
                        "-c",
                        f"open({str(direct_leak)!r}, 'w').write('x')",
                    ],
                    "net": False,
                    "rw": False,
                })
                orch.exec_("t", p2["slot_id"], payload2, token=p2["token"])
                b2 = orch.receipt(orch.terminate("t", p2["slot_id"])["task_id"])
                ec2 = next(
                    r["body"]["effect_check"]
                    for r in b2["receipts"]
                    if r["type"] == "task.execution"
                )
                self.assertEqual(ec2["verdict"], "MISMATCH")
                self.assertEqual(ec2["circuit_action"], "CB_OPEN")
                self.assertTrue(
                    any(v["rule"] == "b1_undeclared_write" and str(direct_leak) in v["observed"] for v in ec2["violations"])
                )
            finally:
                direct_leak.unlink(missing_ok=True)
                orch.registry.close()

    def test_snapshot_workspace_scandir_symlink_safety_and_scale(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-snap-sym-") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            (ws / "a.txt").write_text("a\n", encoding="utf-8")
            (ws / "sub").mkdir()
            (ws / "sub" / "b.txt").write_text("b\n", encoding="utf-8")

            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("nope\n", encoding="utf-8")
            # Symlink to directory must not be traversed (no infinite loop / outside escape).
            (ws / "sub" / "loop_dir").symlink_to(ws)
            (ws / "ext_dir").symlink_to(outside)

            snap = snapshot_workspace(ws)
            self.assertIn("a.txt", snap)
            self.assertIn("sub/b.txt", snap)
            self.assertIn("sub/loop_dir", snap)
            self.assertIn("ext_dir", snap)
            self.assertNotIn("ext_dir/secret.txt", snap)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux fanotify only")
    def test_fanotify_reset_for_next_run_isolation_and_overflow_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-fan-reset-") as td:
            ws = Path(td)
            if not fanotify_available(ws):
                self.skipTest("fanotify FAN_REPORT_DFID_NAME unavailable unprivileged")
            (ws / "r1.txt").write_text("one\n", encoding="utf-8")
            (ws / "r2.txt").write_text("two\n", encoding="utf-8")

            with FanotifyObserver(ws, walk_subdirs=True) as obs:
                _ = (ws / "r1.txt").read_text(encoding="utf-8")
                (ws / "w1.txt").write_text("write1\n", encoding="utf-8")
                time.sleep(0.01)
                s1 = obs.summarize()
                self.assertIn("r1.txt", s1["read_paths"])
                self.assertIn("w1.txt", s1["write_paths"])

                # Inter-run activity must be drained and NOT leak into run 2.
                (ws / "inter_run.txt").write_text("between\n", encoding="utf-8")
                time.sleep(0.01)
                self.assertTrue(obs.reset_for_next_run())

                _ = (ws / "r2.txt").read_text(encoding="utf-8")
                time.sleep(0.01)
                s2 = obs.summarize()
                self.assertIn("r2.txt", s2["read_paths"])
                self.assertNotIn("r1.txt", s2["read_paths"])
                self.assertNotIn("w1.txt", s2["write_paths"])
                self.assertNotIn("inter_run.txt", s2["write_paths"])
                self.assertEqual(s2["write_paths"], ())

                # Overflow must fail closed (cannot reuse).
                obs.overflow = True
                self.assertFalse(obs.reset_for_next_run())

    def test_orchestrator_skips_post_snapshot_only_when_fanotify_complete(self) -> None:
        class _CleanFanotifyRunner:
            sandbox_class = "bwrap-landlock"

            def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
                return ExecResult(
                    exit_code=0,
                    stdout_hash="sha256:" + "4" * 64,
                    read_set_observer="fanotify-fid",
                    read_paths=("public.txt",),
                    write_paths=(),
                    observer_incomplete=False,
                    incomplete_reasons=(),
                )

        with tempfile.TemporaryDirectory(prefix="mandala-skip-snap-") as td:
            orch = Orchestrator(Path(td) / "state", runner=_CleanFanotifyRunner())
            try:
                orch.add_tenant("t", [AGENT_DID])
                effects = {
                    "reads": ["public.txt"],
                    "writes": [],
                    "network": "none",
                    "pure": True,
                    "policy_profile": "parser-pure",
                }
                p = orch.pass_("t", AGENT_DID, declared_effects=effects)
                ws = orch.workspaces_dir / p["slot_id"]
                ws.mkdir(parents=True, exist_ok=True)
                (ws / "public.txt").write_text("ok\n", encoding="utf-8")

                with mock.patch(
                    "gate_lite.orchestrator.snapshot_workspace",
                    wraps=snapshot_workspace,
                ) as snap_mock:
                    orch.exec_(
                        "t",
                        p["slot_id"],
                        json.dumps({"program": "/bin/true", "args": []}),
                        token=p["token"],
                    )
                    # Only pre-exec snapshot_workspace should run; post-exec is skipped.
                    self.assertEqual(snap_mock.call_count, 1)
            finally:
                orch.registry.close()


if __name__ == "__main__":
    unittest.main()
