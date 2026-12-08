#!/usr/bin/env python3
"""Tests for scripts/confinement_policy_checker.py and Tier-0 Tetragon policies."""
from __future__ import annotations

import errno
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import confinement_policy_checker as checker  # noqa: E402


class RealRepoConfinementPolicyTests(unittest.TestCase):
    def test_observe_etc_shadow_yaml_passes(self):
        res = checker.audit_tetragon_file(
            ROOT / "scripts" / "tetragon" / "observe-etc-shadow.yaml",
            observe_only=True,
        )
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.details["policy_name"], "observe-etc-shadow")
        self.assertEqual(res.details["kprobe_calls"], ["security_file_open"])
        self.assertIn("/etc/shadow", res.details["watched_paths"])
        self.assertEqual(res.details["actions_found"], [])

    def test_observe_tier0_kekkai_yaml_passes_and_covers_required_surfaces(self):
        res = checker.audit_tetragon_file(
            ROOT / "scripts" / "tetragon" / "observe-tier0-kekkai.yaml",
            observe_only=True,
        )
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.details["apiVersion"], "cilium.io/v1alpha1")
        self.assertEqual(res.details["kind"], "TracingPolicy")
        self.assertEqual(res.details["policy_name"], "observe-tier0-kekkai")
        self.assertEqual(res.details["actions_found"], [])

        calls = set(res.details["kprobe_calls"])
        self.assertIn("security_file_open", calls)
        self.assertIn("security_bprm_check", calls)
        self.assertIn("sys_execve", calls)

        watched = set(res.details["watched_paths"])
        for required_path in (
            "/etc/shadow",
            "/etc/gshadow",
            "/.ssh/",
            "/.aws/credentials",
            "/.config/whitemagic/",
            "/proc/",
        ):
            self.assertIn(required_path, watched)

    def test_real_mandala_sandbox_passes(self):
        text = (ROOT / "scripts" / "mandala-sandbox").read_text(encoding="utf-8")
        res = checker.audit_mandala_sandbox_text(text, source_name="scripts/mandala-sandbox")
        self.assertTrue(res.ok, res.errors)

    def test_real_landrun_sandbox_passes(self):
        text = (ROOT / "scripts" / "landrun-sandbox").read_text(encoding="utf-8")
        res = checker.audit_landrun_sandbox_text(text, source_name="scripts/landrun-sandbox")
        self.assertTrue(res.ok, res.errors)

    def test_real_landlock_isolation_nix_passes(self):
        text = (ROOT / "modules" / "landlock-isolation.nix").read_text(encoding="utf-8")
        res = checker.audit_landlock_isolation_nix_text(
            text, source_name="modules/landlock-isolation.nix"
        )
        self.assertTrue(res.ok, res.errors)

    def test_audit_repo_passes_end_to_end(self):
        report = checker.audit_repo(ROOT, include_host_probe=True)
        self.assertTrue(report["ok"], report["errors"])
        self.assertFalse(report["host_probe"]["kernel_exploit_immunity"])
        self.assertFalse(report["host_probe"]["hypervisor_isolation"])


class FailClosedNegativeFixtureTests(unittest.TestCase):
    def _base_policy(self, *, extra_selector_lines: str = "") -> str:
        return (
            "apiVersion: cilium.io/v1alpha1\n"
            "kind: TracingPolicy\n"
            "metadata:\n"
            '  name: "negative-test"\n'
            "spec:\n"
            "  kprobes:\n"
            '  - call: "security_file_open"\n'
            "    syscall: false\n"
            "    selectors:\n"
            "    - matchArgs:\n"
            "      - index: 0\n"
            '        operator: "Postfix"\n'
            "        values:\n"
            '        - "/etc/shadow"\n'
            f"{extra_selector_lines}"
        )

    def test_blocks_tier0_sigkill_and_override_and_signal(self):
        for action in ("Sigkill", "Override", "Signal", "NotifyEnforcer"):
            yaml_text = self._base_policy(
                extra_selector_lines=(
                    "      actions:\n"
                    f'      - action: "{action}"\n'
                )
            )
            res = checker.audit_tetragon_text(yaml_text, observe_only=True)
            self.assertFalse(res.ok, f"expected {action} to be rejected in observe-only mode")
            self.assertTrue(
                any("observe_only violation" in err for err in res.errors),
                res.errors,
            )

    def test_rejects_wrong_apiversion_kind_or_empty_kprobes(self):
        bad_api = self._base_policy().replace("cilium.io/v1alpha1", "apps/v1")
        self.assertFalse(checker.audit_tetragon_text(bad_api).ok)

        bad_kind = self._base_policy().replace("TracingPolicy", "ClusterPolicy")
        self.assertFalse(checker.audit_tetragon_text(bad_kind).ok)

        empty_kprobes = (
            "apiVersion: cilium.io/v1alpha1\n"
            "kind: TracingPolicy\n"
            "metadata:\n"
            '  name: "empty"\n'
            "spec:\n"
            "  kprobes: []\n"
        )
        self.assertFalse(checker.audit_tetragon_text(empty_kprobes).ok)

        no_selectors = (
            "apiVersion: cilium.io/v1alpha1\n"
            "kind: TracingPolicy\n"
            "metadata:\n"
            '  name: "no-selectors"\n'
            "spec:\n"
            "  kprobes:\n"
            '  - call: "security_file_open"\n'
            "    selectors: []\n"
        )
        self.assertFalse(checker.audit_tetragon_text(no_selectors).ok)

    def test_rejects_malformed_yaml_fail_closed(self):
        malformed_cases = (
            "",
            "apiVersion: cilium.io/v1alpha1\n\tkind: TracingPolicy\n",
            'apiVersion: "unterminated\n',
            "- just_a_list\n",
            "apiVersion: cilium.io/v1alpha1\napiVersion: cilium.io/v1alpha1\n",
        )
        for sample in malformed_cases:
            res = checker.audit_tetragon_text(sample)
            self.assertFalse(res.ok, f"malformed YAML unexpectedly passed: {sample!r}")

    def test_mandala_sandbox_rejects_missing_unshare_all(self):
        text = (ROOT / "scripts" / "mandala-sandbox").read_text(encoding="utf-8")
        mutated = text.replace("--unshare-all", "--share-all")
        res = checker.audit_mandala_sandbox_text(mutated)
        self.assertFalse(res.ok)
        self.assertTrue(any("--unshare-all" in e for e in res.errors), res.errors)

    def test_mandala_sandbox_rejects_missing_die_with_parent(self):
        text = (ROOT / "scripts" / "mandala-sandbox").read_text(encoding="utf-8")
        mutated = text.replace("--die-with-parent", "")
        res = checker.audit_mandala_sandbox_text(mutated)
        self.assertFalse(res.ok)
        self.assertTrue(any("--die-with-parent" in e for e in res.errors), res.errors)

    def test_mandala_sandbox_rejects_missing_exec_nul_guard(self):
        text = (ROOT / "scripts" / "mandala-sandbox").read_text(encoding="utf-8")
        mutated = text.replace('\\u0000', "NUL_REMOVED")
        res = checker.audit_mandala_sandbox_text(mutated)
        self.assertFalse(res.ok)
        self.assertTrue(any("NUL byte" in e for e in res.errors), res.errors)

    def test_landrun_sandbox_rejects_bwrap_or_missing_stacking_filter(self):
        text = (ROOT / "scripts" / "landrun-sandbox").read_text(encoding="utf-8")
        with_bwrap = text + "\nexec bwrap -- \"$@\"\n"
        res_bwrap = checker.audit_landrun_sandbox_text(with_bwrap)
        self.assertFalse(res_bwrap.ok)
        self.assertTrue(any("bwrap" in e for e in res_bwrap.errors), res_bwrap.errors)

        no_stacking = text.replace("path_accessible", "direct_add")
        res_stack = checker.audit_landrun_sandbox_text(no_stacking)
        self.assertFalse(res_stack.ok)
        self.assertTrue(any("stacking" in e for e in res_stack.errors), res_stack.errors)

    def test_landlock_nix_rejects_missing_daemon_landrun_wiring(self):
        text = (ROOT / "modules" / "landlock-isolation.nix").read_text(encoding="utf-8")
        mutated = text.replace("landrunRunnerPath;", "runnerPath;")
        res = checker.audit_landlock_isolation_nix_text(mutated)
        self.assertFalse(res.ok)
        self.assertTrue(any("stacking rule" in e for e in res.errors), res.errors)


class HostProbeHonestyTests(unittest.TestCase):
    def test_live_host_probe_never_claims_kernel_exploit_immunity(self):
        probe = checker.probe_host_confinement_capabilities()
        self.assertEqual(probe["schema"], "mandala.confinement.host_probe.v1")
        self.assertFalse(probe["kernel_exploit_immunity"])
        self.assertFalse(probe["hypervisor_isolation"])
        self.assertIn("Does NOT provide kernel-exploit immunity", probe["claim_boundary"])
        self.assertIsInstance(probe["lsm_active"], list)
        if probe["landlock_abi_version"] is not None:
            self.assertIsInstance(probe["landlock_abi_version"], int)
            self.assertGreaterEqual(probe["landlock_abi_version"], 1)

    def test_simulated_enosys_and_missing_lsm_report_honestly(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_lsm = Path(tmp) / "missing_lsm"
            probe = checker.probe_host_confinement_capabilities(
                lsm_path=missing_lsm,
                abi_probe_fn=lambda: (None, errno.ENOSYS),
            )
            self.assertFalse(probe["lsm_sysfs_present"])
            self.assertEqual(probe["lsm_active"], [])
            self.assertFalse(probe["landlock_lsm_enabled"])
            self.assertFalse(probe["landlock_supported"])
            self.assertIsNone(probe["landlock_abi_version"])
            self.assertEqual(probe["confinement_class"], "unavailable")
            self.assertFalse(probe["kernel_exploit_immunity"])
            self.assertFalse(probe["hypervisor_isolation"])

            partial_lsm = Path(tmp) / "lsm"
            partial_lsm.write_text("lockdown,capability,yama,apparmor\n", encoding="utf-8")
            probe_partial = checker.probe_host_confinement_capabilities(
                lsm_path=partial_lsm,
                abi_probe_fn=lambda: (None, errno.EOPNOTSUPP),
            )
            self.assertTrue(probe_partial["lsm_sysfs_present"])
            self.assertTrue(probe_partial["yama_lsm_enabled"])
            self.assertFalse(probe_partial["landlock_lsm_enabled"])
            self.assertFalse(probe_partial["landlock_supported"])
            self.assertEqual(probe_partial["confinement_class"], "shared_kernel_partial_lsm_only")
            self.assertFalse(probe_partial["kernel_exploit_immunity"])


if __name__ == "__main__":
    unittest.main()
