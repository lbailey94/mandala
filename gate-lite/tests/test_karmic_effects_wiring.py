"""End-to-end wiring tests for karmic_effects across pre_command, tokens, orchestrator, and trace_guard."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from continuity_receipt import keys, verify_bundle
from continuity_receipt.bundle import receipt_digest

from gate_lite import trace_guard
from gate_lite.karmic_effects import (
    EffectSignature,
    ObservedEffects,
    verify_effects,
    violations_to_trace_steps,
)
from gate_lite.orchestrator import ExecResult, Orchestrator, PassError, StubRunner
from gate_lite.pre_command import PolicyError, evaluate_pre_command
from gate_lite.tokens import issue_pass, verify_pass


class _ObservedEffectsRunner:
    """Test runner returning controlled ExecResult observations."""

    sandbox_class = "bwrap-landlock"

    def __init__(self, result_factory):
        self._result_factory = result_factory

    def run(self, slot: dict, payload_ref: str, on_spawn=None, *, audit_read_set: bool = False) -> ExecResult:
        return self._result_factory(slot, payload_ref)


class TestPreCommandEffectsWiring(unittest.TestCase):
    def test_omitted_declared_effects_preserves_legacy_shape(self) -> None:
        res = evaluate_pre_command({"program": "echo", "args": ["ok"]})
        self.assertEqual(res, {"allowed": True, "mode": "legacy", "checks": 0})
        self.assertNotIn("declared_effects", res)
        self.assertNotIn("declared_effect_sha256", res)

    def test_valid_pure_and_non_pure_declared_effects(self) -> None:
        pure_sig = {
            "reads": ["input/*.json"],
            "writes": [],
            "network": "none",
            "pure": True,
            "policy_profile": "parser-pure",
        }
        res_pure = evaluate_pre_command({"program": "cat", "args": ["input/a.json"]}, declared_effects=pure_sig)
        self.assertTrue(res_pure["allowed"])
        self.assertEqual(res_pure["mode"], "default")
        expected_sha = EffectSignature.from_dict(pure_sig).sha256()
        self.assertEqual(res_pure["declared_effect_sha256"], expected_sha)
        self.assertTrue(res_pure["declared_effects"]["pure"])

        non_pure = {
            "reads": ["src/*.py"],
            "writes": ["dist/*.whl"],
            "network": "allowlist",
            "egress_allowlist": ["pypi.org"],
            "pure": False,
            "policy_profile": "build-sandbox",
        }
        res_build = evaluate_pre_command(
            {"program": "python3", "args": ["-m", "build"], "declared_effects": non_pure}
        )
        self.assertTrue(res_build["allowed"])
        self.assertEqual(
            res_build["declared_effect_sha256"],
            EffectSignature.from_dict(non_pure).sha256(),
        )
        self.assertFalse(res_build["declared_effects"]["pure"])

    def test_malformed_schema_and_pure_violations_fail_closed(self) -> None:
        bad_cases = [
            "not-a-dict",
            {"pure": "yes"},
            {"reads": "not-a-list"},
            {"reads": ["../secrets/key"]},
            {"pure": True, "writes": ["out.txt"]},
            {"pure": True, "network": "any"},
            {"pure": True, "network": "allowlist", "egress_allowlist": ["example.com"]},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(PolicyError) as ctx:
                    evaluate_pre_command({"program": "echo", "args": ["hi"]}, declared_effects=bad)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.rule, "invalid_declared_effects")


class TestTokensEffectsWiring(unittest.TestCase):
    def setUp(self) -> None:
        self.gate_did, self.gate_key = keys.generate()
        self.base_claims = {"iss": "gate:test", "sub": "did:key:zAgent", "jti": "jti-1"}

    def test_omitted_claim_backwards_compatible(self) -> None:
        token = issue_pass(self.gate_did, self.gate_key, self.base_claims)
        claims = verify_pass(token, self.gate_did)
        self.assertNotIn("declared_effect_sha256", claims)

    def test_pinned_digest_roundtrip_and_failures(self) -> None:
        digest = EffectSignature(reads=("input/*.json",), pure=True).sha256()
        token = issue_pass(self.gate_did, self.gate_key, self.base_claims, declared_effect_sha256=digest)
        jti_cache: set[str] = set()
        claims = verify_pass(
            token, self.gate_did, jti_cache=jti_cache, expected_declared_effect_sha256=digest
        )
        self.assertEqual(claims["declared_effect_sha256"], digest)
        self.assertIn("jti-1", jti_cache)

        other_digest = EffectSignature(reads=("other/*.json",), pure=True).sha256()
        fresh_cache: set[str] = set()
        with self.assertRaises(ValueError):
            verify_pass(
                token,
                self.gate_did,
                jti_cache=fresh_cache,
                expected_declared_effect_sha256=other_digest,
            )
        self.assertEqual(fresh_cache, set())

        for bad_digest in ("not-a-digest", "sha256:ZZZZ", "sha256:1234"):
            with self.assertRaises(ValueError):
                issue_pass(
                    self.gate_did,
                    self.gate_key,
                    self.base_claims,
                    declared_effect_sha256=bad_digest,
                )
            with self.assertRaises(ValueError):
                verify_pass(
                    token,
                    self.gate_did,
                    expected_declared_effect_sha256=bad_digest,
                )

        tampered_claims = {**self.base_claims, "declared_effect_sha256": "sha256:bad"}
        with self.assertRaises(ValueError):
            issue_pass(self.gate_did, self.gate_key, tampered_claims)


class TestOrchestratorEffectsWiring(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.agent = "did:key:zEffectAgent"

    def test_omitted_declared_effects_preserves_receipt_shape(self) -> None:
        orch = Orchestrator(self.root / "state_compat", runner=StubRunner())
        orch.add_tenant("tenant", [self.agent])
        issued = orch.pass_("tenant", self.agent)
        claims = verify_pass(issued["token"], orch.gate_did)
        self.assertNotIn("declared_effect_sha256", claims)

        orch.exec_("tenant", issued["slot_id"], "echo ok", token=issued["token"])
        term = orch.terminate("tenant", issued["slot_id"])
        bundle = orch.receipt(term["task_id"])
        execution = next(r for r in bundle["receipts"] if r["type"] == "task.execution")
        self.assertNotIn("effect_check", execution["body"])
        self.assertEqual(verify_bundle(bundle).as_dict()["verdict"], "TRUSTED")

    def test_pure_match_sealed_by_state_commitment_and_tamper_detected(self) -> None:
        runner = _ObservedEffectsRunner(
            lambda _slot, _payload: ExecResult(
                exit_code=0,
                stdout_hash="sha256:" + "a" * 64,
                read_set_observer="seccomp-unotify",
                read_paths=("input/data.json",),
                write_paths=(),
            )
        )
        orch = Orchestrator(self.root / "state_match", runner=runner)
        orch.add_tenant("tenant", [self.agent])
        declared = {
            "reads": ["input/*.json"],
            "writes": [],
            "network": "none",
            "pure": True,
            "policy_profile": "parser-pure",
        }
        expected_sha = EffectSignature.from_dict(declared).sha256()
        issued = orch.pass_("tenant", self.agent, declared_effects=declared)
        claims = verify_pass(issued["token"], orch.gate_did, expected_declared_effect_sha256=expected_sha)
        self.assertEqual(claims["declared_effect_sha256"], expected_sha)

        res = orch.exec_("tenant", issued["slot_id"], "cat input/data.json", token=issued["token"])
        self.assertEqual(res["pre_command"]["declared_effect_sha256"], expected_sha)

        term = orch.terminate("tenant", issued["slot_id"])
        bundle = orch.receipt(term["task_id"])
        self.assertEqual(verify_bundle(bundle).as_dict()["verdict"], "TRUSTED")

        execution = next(r for r in bundle["receipts"] if r["type"] == "task.execution")
        commitment = next(r for r in bundle["receipts"] if r["type"] == "state.commitment")
        self.assertEqual(execution["body"]["effect_check"]["verdict"], "MATCH")
        self.assertEqual(execution["body"]["effect_check"]["circuit_action"], "ALLOW")
        self.assertEqual(execution["body"]["effect_check"]["declared_effect_sha256"], expected_sha)
        self.assertEqual(commitment["prev"], receipt_digest(execution))
        self.assertEqual(bundle["chain_head"]["receipt_id"], bundle["receipts"][-1]["receipt_id"])
        self.assertEqual(bundle["chain_head"]["digest"], receipt_digest(bundle["receipts"][-1]))

        tampered = copy.deepcopy(bundle)
        tampered_exec = next(r for r in tampered["receipts"] if r["type"] == "task.execution")
        tampered_exec["body"]["effect_check"]["verdict"] = "MISMATCH"
        self.assertNotEqual(receipt_digest(tampered_exec), commitment["prev"])
        self.assertNotEqual(verify_bundle(tampered).as_dict()["verdict"], "TRUSTED")

    def test_b1_b2_mismatch_and_exec_declared_effects_mismatch_fail_closed(self) -> None:
        runner = _ObservedEffectsRunner(
            lambda _slot, _payload: ExecResult(
                exit_code=0,
                stdout_hash="sha256:" + "b" * 64,
                read_set_observer="ptrace-strace",
                read_paths=("input/a.json", "secrets/id_ed25519"),
                write_paths=("/tmp/leak.txt",),
                egress=[{"destination": "evil.example:443", "bytes": 0, "allowed": False, "status": 403}],
            )
        )
        orch = Orchestrator(self.root / "state_mismatch", runner=runner)
        orch.add_tenant("tenant", [self.agent])
        declared = {
            "reads": ["input/*.json"],
            "writes": [],
            "network": "none",
            "pure": True,
            "policy_profile": "parser-pure",
        }
        issued = orch.pass_("tenant", self.agent, declared_effects=declared)

        # Mismatched declared_effects at exec_ time must fail closed without burning jti
        with self.assertRaises(PassError):
            orch.exec_(
                "tenant",
                issued["slot_id"],
                "cat input/a.json",
                token=issued["token"],
                declared_effects={"reads": ["other/*.json"], "pure": True, "policy_profile": "parser-pure"},
            )
        claims = verify_pass(issued["token"], orch.gate_did)
        self.assertFalse(orch.registry.jti_consumed(claims["jti"]))

        # Running with the pinned effects records B1 + B2 MISMATCH in execution_body['effect_check']
        orch.exec_("tenant", issued["slot_id"], "cat input/a.json", token=issued["token"])
        term = orch.terminate("tenant", issued["slot_id"])
        bundle = orch.receipt(term["task_id"])
        self.assertEqual(verify_bundle(bundle).as_dict()["verdict"], "TRUSTED")
        execution = next(r for r in bundle["receipts"] if r["type"] == "task.execution")
        effect_check = execution["body"]["effect_check"]
        self.assertEqual(effect_check["verdict"], "MISMATCH")
        self.assertEqual(effect_check["circuit_action"], "CB_OPEN")
        breach_classes = {v["breach_class"] for v in effect_check["violations"]}
        self.assertEqual(breach_classes, {"B1", "B2"})


class TestTraceGuardEffectsWiring(unittest.TestCase):
    def test_omitted_effect_steps_preserves_existing_behavior(self) -> None:
        res = trace_guard.guard_trace([{"kind": "write", "target": "a.py", "ok": True}])
        self.assertTrue(res["ok"])
        self.assertEqual(res["violations"], [])

    def test_effect_purity_and_scope_confinement_pass_and_fail(self) -> None:
        ok_trace = trace_guard.guard_trace(
            [
                {"kind": "effect_purity", "target": "parse", "ok": True, "pure": True, "network": "none"},
                {"kind": "scope_confinement", "target": "b3_head", "ok": True},
            ]
        )
        self.assertTrue(ok_trace["ok"])
        self.assertEqual(ok_trace["violations"], [])

        declared = EffectSignature(
            reads=("input/*.json",),
            writes=(),
            network="none",
            pure=True,
            policy_profile="parser-pure",
            expected_head="sha256:expected",
        )
        observed = ObservedEffects(
            read_paths=("secrets/key",),
            write_paths=("/tmp/leak",),
            observer="ptrace-strace",
            enforcer_tier="bwrap-landlock",
            observed_head="sha256:wrong",
        )
        verdict = verify_effects(declared, observed)
        steps = violations_to_trace_steps(verdict)
        guarded = trace_guard.guard_trace(steps)
        self.assertFalse(guarded["ok"])
        props = {v["property"] for v in guarded["violations"]}
        self.assertEqual(props, {"EffectPurity", "ScopeConfinement"})

        purity_fail = trace_guard.guard_trace(
            [{"kind": "effect_purity", "target": "fn", "ok": True, "pure": True, "writes": ["out.txt"]}]
        )
        self.assertFalse(purity_fail["ok"])
        self.assertEqual(purity_fail["violations"][0]["property"], "EffectPurity")


if __name__ == "__main__":
    unittest.main()
