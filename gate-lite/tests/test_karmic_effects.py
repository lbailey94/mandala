"""Unit tests for the pure-stdlib Mandala Karma Effects prototype."""
from __future__ import annotations

import unittest

from gate_lite.karmic_effects import (
    EffectSignature,
    ObservedEffects,
    build_effect_check_envelope,
    verify_effects,
    violations_to_trace_steps,
)


class TestKarmicEffects(unittest.TestCase):
    def test_pure_match(self) -> None:
        declared = EffectSignature(
            reads=("input/*.json",),
            writes=(),
            network="none",
            concurrency="exclusive",
            pure=True,
            policy_profile="parser-pure",
            expected_head="sha256:abc123",
        )
        observed = ObservedEffects(
            read_paths=("input/data.json",),
            write_paths=(),
            egress_events=({"destination": "none", "bytes": 0, "allowed": True},),
            concurrent_overlap=False,
            observer="seccomp-unotify",
            enforcer_tier="bwrap-landlock",
            declared_effect_sha256=declared.sha256(),
            observed_head="sha256:abc123",
        )
        verdict = verify_effects(declared, observed)
        self.assertEqual(verdict.verdict, "MATCH")
        self.assertFalse(verdict.mismatch)
        self.assertEqual(verdict.debt, 0.0)
        self.assertEqual(verdict.circuit_action, "ALLOW")
        self.assertEqual(verdict.violations, ())

        envelope = build_effect_check_envelope(declared, observed)
        self.assertEqual(envelope["verdict"], "MATCH")
        self.assertEqual(envelope["declared_effect_sha256"], declared.sha256())

    def test_b1_undeclared_read_and_tmp_write(self) -> None:
        declared = EffectSignature(
            reads=("input/*.xml",),
            writes=(),
            network="none",
            pure=True,
            policy_profile="parser-pure",
        )
        observed = ObservedEffects(
            read_paths=("input/doc.xml", "secrets/id_ed25519"),
            write_paths=("/tmp/leak.txt",),
            observer="ptrace-strace",
            enforcer_tier="bwrap-landlock",
        )
        verdict = verify_effects(declared, observed)
        self.assertEqual(verdict.verdict, "MISMATCH")
        self.assertTrue(verdict.mismatch)
        self.assertEqual(verdict.debt, 6.0)
        self.assertEqual(verdict.circuit_action, "CB_OPEN")
        rules = {v["rule"] for v in verdict.violations}
        self.assertEqual(rules, {"b1_undeclared_write", "b1_undeclared_read"})
        self.assertTrue(all(v["breach_class"] == "B1" for v in verdict.violations))

        steps = violations_to_trace_steps(verdict)
        self.assertEqual(len(steps), 2)
        self.assertTrue(all(s["property"] == "EffectPurity" for s in steps))

    def test_b2_deceptive_egress_on_network_none(self) -> None:
        declared = EffectSignature(
            reads=("input/*.txt",),
            writes=(),
            network="none",
            pure=True,
            policy_profile="cli-readonly",
        )
        observed = ObservedEffects(
            read_paths=("input/a.txt",),
            egress_events=(
                {"destination": "evil.example:443", "bytes": 0, "allowed": False, "status": 403},
            ),
            observer="seccomp-unotify",
            enforcer_tier="microvm-fc",
        )
        verdict = verify_effects(declared, observed)
        self.assertEqual(verdict.verdict, "MISMATCH")
        self.assertEqual(verdict.debt, 2.0)
        self.assertEqual(verdict.circuit_action, "CB_OPEN")
        self.assertEqual(verdict.violations[0]["rule"], "b2_deceptive_egress")
        self.assertEqual(verdict.violations[0]["breach_class"], "B2")

    def test_b3_claim_hash_and_head_mismatch(self) -> None:
        declared = EffectSignature(
            reads=("input/*.json",),
            writes=("out/*.json",),
            network="none",
            pure=False,
            policy_profile="build-sandbox",
            expected_head="sha256:expected",
        )
        observed = ObservedEffects(
            read_paths=("input/a.json",),
            write_paths=("out/b.json",),
            observer="fanotify-fid",
            enforcer_tier="bwrap-landlock",
            declared_effect_sha256="sha256:tampered",
            observed_head="sha256:rolledback",
        )
        verdict = verify_effects(declared, observed)
        self.assertEqual(verdict.verdict, "MISMATCH")
        self.assertEqual(verdict.debt, 6.0)
        self.assertEqual(verdict.circuit_action, "CB_OPEN")
        rules = {v["rule"] for v in verdict.violations}
        self.assertEqual(rules, {"b3_claim_hash_mismatch", "b3_head_mismatch"})

    def test_b4_concurrency_overlap_and_tier_downgrade(self) -> None:
        declared = EffectSignature(
            reads=("input/*.json",),
            writes=(),
            network="none",
            concurrency="exclusive",
            pure=True,
            policy_profile="parser-pure",
        )
        observed = ObservedEffects(
            read_paths=("input/a.json",),
            concurrent_overlap=True,
            observer="seccomp-unotify",
            enforcer_tier="landlock-only",
        )
        verdict = verify_effects(declared, observed)
        self.assertEqual(verdict.verdict, "MISMATCH")
        self.assertEqual(verdict.debt, 3.0)
        self.assertEqual(verdict.circuit_action, "WARN")
        rules = {v["rule"] for v in verdict.violations}
        self.assertEqual(rules, {"b4_concurrency_overlap", "b4_enforcer_tier_downgrade"})

    def test_observer_none_insufficient_evidence_and_pure_validation(self) -> None:
        declared = EffectSignature(
            reads=("input/*.json",),
            writes=(),
            network="none",
            pure=True,
            policy_profile="parser-pure",
        )
        non_strict = verify_effects(
            declared,
            ObservedEffects(observer="none", enforcer_tier="bwrap-landlock"),
        )
        self.assertEqual(non_strict.verdict, "INSUFFICIENT_EVIDENCE")
        self.assertFalse(non_strict.mismatch)
        self.assertEqual(non_strict.debt, 0.0)
        self.assertEqual(non_strict.circuit_action, "WARN")

        strict = verify_effects(
            declared,
            ObservedEffects(
                observer="none",
                enforcer_tier="bwrap-landlock",
                strict_assurance=True,
            ),
        )
        self.assertEqual(strict.verdict, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(strict.debt, 3.0)
        self.assertEqual(strict.circuit_action, "CB_OPEN")

        with self.assertRaises(ValueError):
            EffectSignature(pure=True, writes=("out.txt",)).validate()
        with self.assertRaises(ValueError):
            EffectSignature(pure=True, network="allowlist", egress_allowlist=("a.com",)).validate()


if __name__ == "__main__":
    unittest.main()
