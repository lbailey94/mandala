"""Unprivileged mock/contract tests for `gate_lite.tetragon_observer`."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from gate_lite.karmic_effects import EffectSignature, verify_effects
from gate_lite.tetragon_observer import (
    TetragonEventAdapter,
    build_unavailable_observed_effects,
    detect_tetragon_capability,
    validate_tracing_policy_yaml,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SHADOW = REPO_ROOT / "MANDALAOS_SOVEREIGN/scripts/fixtures/tetragon-shadow-sample.jsonl"
POLICY_EFFECTS = REPO_ROOT / "gate-lite/tools/tetragon/observe-mandala-effects.yaml"
POLICY_TIER0 = REPO_ROOT / "MANDALAOS_SOVEREIGN/scripts/tetragon/observe-tier0-kekkai.yaml"


class TestTetragonObserver(unittest.TestCase):
    def test_validate_observe_policies_and_reject_enforcing_actions(self) -> None:
        res_eff = validate_tracing_policy_yaml(
            POLICY_EFFECTS.read_text(encoding="utf-8"),
            observe_only=True,
            require_effect_hooks=True,
        )
        self.assertTrue(res_eff["ok"], res_eff["errors"])
        self.assertTrue(res_eff["observe_only"])
        self.assertIn("tcp_connect", res_eff["hooks"])

        res_t0 = validate_tracing_policy_yaml(
            POLICY_TIER0.read_text(encoding="utf-8"),
            observe_only=True,
            require_effect_hooks=False,
        )
        self.assertTrue(res_t0["ok"], res_t0["errors"])

        bad_yaml = """apiVersion: cilium.io/v1alpha1
kind: TracingPolicy
metadata:
  name: bad
spec:
  kprobes:
  - call: security_file_open
    selectors:
    - matchActions:
      - action: Override
"""
        res_bad = validate_tracing_policy_yaml(bad_yaml, observe_only=True)
        self.assertFalse(res_bad["ok"])
        self.assertIn("Override", res_bad["enforcing_actions"])

        for variant in (
            "- action: Override  # inline comment",
            "- {action: Override}",
            "- {matchArgs: [], action: Sigkill}",
        ):
            res_var = validate_tracing_policy_yaml(
                f"apiVersion: cilium.io/v1alpha1\nkind: TracingPolicy\nspec:\n  kprobes:\n  - call: security_file_open\n    selectors:\n    - matchActions:\n      {variant}\n",
                observe_only=True,
            )
            self.assertFalse(res_var["ok"], variant)
            self.assertTrue(res_var["enforcing_actions"], variant)

        commented_yaml = "apiVersion: cilium.io/v1alpha1\nkind: TracingPolicy\n# - action: Override\n"
        self.assertTrue(validate_tracing_policy_yaml(commented_yaml, observe_only=True)["ok"])

    def test_strict_int_pid_and_normalized_tmp_traversal(self) -> None:
        events = [
            {
                "process_kprobe": {
                    "process": {"exec_id": "b1", "pid": True},
                    "function_name": "security_file_open",
                    "args": [{"file_arg": {"path": "/workspace/secret.txt", "permission": "MAY_READ"}}],
                }
            },
            {
                "process_kprobe": {
                    "process": {"exec_id": "ok", "pid": 42},
                    "function_name": "security_inode_create",
                    "args": [{"path_arg": {"path": "/workspace/../tmp/evil.txt"}}],
                }
            },
            {
                "process_kprobe": {
                    "process": {"exec_id": "ok", "pid": 42},
                    "function_name": "security_file_open",
                    "args": [{"file_arg": {"path": "/workspace/../etc/shadow", "permission": "MAY_READ"}}],
                }
            },
        ]
        summary_bool = TetragonEventAdapter(allowed_pids={1}, hash_workspace_reads=False).parse_lines(
            json.dumps(e) for e in events
        )
        self.assertEqual(summary_bool.read_paths, ())
        self.assertEqual(summary_bool.pids, ())

        summary_norm = TetragonEventAdapter(allowed_pids={42}, hash_workspace_reads=False).parse_lines(
            json.dumps(e) for e in events
        )
        self.assertIn("/tmp/evil.txt", summary_norm.write_paths)
        self.assertIn("/etc/shadow", summary_norm.outside_read_paths)
        self.assertEqual(summary_norm.pids, (42,))

    def test_parse_real_shadow_fixture(self) -> None:
        lines = FIXTURE_SHADOW.read_text(encoding="utf-8").splitlines()
        adapter = TetragonEventAdapter()
        summary = adapter.parse_lines(lines)
        self.assertEqual(summary.observer, "ebpf-tetragon")
        self.assertEqual(summary.events_total, 4)
        self.assertEqual(summary.kprobe_events, 3)
        self.assertEqual(summary.exec_events, 1)
        self.assertIn("/etc/shadow", summary.outside_read_paths)
        self.assertFalse(summary.observer_incomplete)
        self.assertTrue(summary.mkdir_race_closed)
        self.assertFalse(summary.yama_conflict)

    def test_workspace_read_mkdir_egress_and_verify_effects(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-tetra-") as td:
            ws = Path(td)
            (ws / "public.txt").write_text("ok\n", encoding="utf-8")
            events = [
                {
                    "process_kprobe": {
                        "process": {"exec_id": "e1", "pid": 9001},
                        "function_name": "security_file_open",
                        "args": [{"file_arg": {"path": "/workspace/public.txt", "permission": "MAY_READ"}}],
                        "action": "KPROBE_ACTION_POST",
                    }
                },
                {
                    "process_kprobe": {
                        "process": {"exec_id": "e1", "pid": 9001},
                        "function_name": "security_inode_mkdir",
                        "args": [{"path_arg": {"path": "/workspace/newdir"}}],
                        "action": "KPROBE_ACTION_POST",
                    }
                },
                {
                    "process_kprobe": {
                        "process": {"exec_id": "e1", "pid": 9001},
                        "function_name": "tcp_connect",
                        "args": [{"sock_arg": {"daddr": "1.2.3.4", "dport": 443}}],
                        "action": "KPROBE_ACTION_POST",
                    }
                },
            ]
            adapter = TetragonEventAdapter(host_workspace=ws, allowed_exec_ids={"e1"})
            summary = adapter.parse_lines(json.dumps(e) for e in events)
            self.assertEqual(summary.read_paths, ("public.txt",))
            self.assertEqual(summary.write_paths, ("newdir",))
            self.assertEqual(len(summary.egress_events), 1)
            self.assertEqual(summary.egress_events[0]["destination"], "1.2.3.4:443")

            declared = EffectSignature(
                reads=("public.txt",),
                writes=(),
                network="none",
                pure=True,
                policy_profile="parser-pure",
            )
            obs = summary.to_observed_effects(enforcer_tier="bwrap-landlock")
            verdict = verify_effects(declared, obs)
            self.assertEqual(verdict.verdict, "MISMATCH")
            self.assertEqual(verdict.circuit_action, "CB_OPEN")
            rules = {v["rule"] for v in verdict.violations}
            self.assertIn("b1_undeclared_write", rules)
            self.assertIn("b2_deceptive_egress", rules)

    def test_lost_events_and_corrupt_line_fail_closed_under_strict(self) -> None:
        raw_lines = [
            json.dumps({"lost_events": 7}),
            "{not-valid-json",
        ]
        summary = TetragonEventAdapter(hash_workspace_reads=False).parse_lines(raw_lines)
        self.assertTrue(summary.observer_incomplete)
        self.assertEqual(summary.lost_events, 7)
        self.assertEqual(summary.parse_errors, 1)
        self.assertIn("tetragon_lost_events", summary.incomplete_reasons)
        self.assertIn("tetragon_parse_error", summary.incomplete_reasons)

        declared = EffectSignature(
            reads=("public.txt",), writes=(), network="none", pure=True, policy_profile="parser-pure"
        )
        verdict = verify_effects(
            declared,
            summary.to_observed_effects(enforcer_tier="microvm-fc", strict_assurance=True),
        )
        self.assertEqual(verdict.verdict, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(verdict.circuit_action, "CB_OPEN")

    def test_capability_probe_and_unavailable_helper(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-cap-") as td:
            base = Path(td)
            (base / "proc/sys/kernel/yama").mkdir(parents=True)
            (base / "proc/sys/kernel/unprivileged_bpf_disabled").write_text("2\n", encoding="utf-8")
            (base / "proc/sys/kernel/yama/ptrace_scope").write_text("2\n", encoding="utf-8")
            (base / "sys/kernel/btf").mkdir(parents=True)
            (base / "sys/kernel/btf/vmlinux").write_bytes(b"btf")
            (base / "sys/kernel/security").mkdir(parents=True)
            (base / "sys/kernel/security/lsm").write_text("lockdown,landlock,yama,bpf\n", encoding="utf-8")
            cap = detect_tetragon_capability(
                euid=1000,
                proc_root=str(base / "proc"),
                sys_root=str(base / "sys"),
                tetra_path="",
            )
            self.assertFalse(cap.available)
            self.assertFalse(cap.yama_conflict)
            self.assertIn("unprivileged_bpf_disabled=2", cap.reason)

            unavail = build_unavailable_observed_effects(reason=cap.reason, enforcer_tier="bwrap-landlock")
            self.assertTrue(unavail.observer_incomplete)
            self.assertEqual(unavail.observer, "none")


if __name__ == "__main__":
    unittest.main()
