"""Wave 3 tests: Ed25519 DelegationProof, live Python+Rust dual verification, Sangha->Landlock, and Vishnu rebirth."""
import copy
import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from continuity_receipt import keys, verify_bundle

from gate_lite.delegation import (
    DelegationError,
    delegate_token,
    mint_identity_token,
    verify_delegation_chain,
)
from gate_lite.dual_verify import discover_rust_verifier, verify_bundle_dual
from gate_lite.orchestrator import ExecResult, Orchestrator, PolicyError, StubRunner, tree_hash
from gate_lite.sangha_bridge import OccupiedScopeError, compile_sangha_leases

ROOT = Path(__file__).resolve().parents[1]


def _load_dialout():
    spec = importlib.util.spec_from_file_location("mandala_dialout_w3", ROOT / "tools/mandala-dialout-worker.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _MutatingFailRunner(StubRunner):
    """Test runner that dirties the slot workspace and exits non-zero (simulating a Metsu fault)."""

    def __init__(self, *, exit_code: int = 1):
        self._exit_code = exit_code

    def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
        ws = Path(slot["workspace"])
        (ws / "good.txt").write_text("CORRUPTED_BY_FAULT\n", encoding="utf-8")
        (ws / "evil.tmp").write_text("leftover\n", encoding="utf-8")
        res = super().run(slot, payload_ref, on_spawn=on_spawn)
        res.exit_code = self._exit_code
        return res


class TestDelegationProofAttenuation(unittest.TestCase):
    def test_valid_3_hop_attenuation_and_depth_4_rejection(self):
        now = int(time.time())
        root_did, root_sk = keys.generate()
        a1_did, a1_sk = keys.generate()
        a2_did, a2_sk = keys.generate()
        a3_did, a3_sk = keys.generate()
        a4_did, _ = keys.generate()

        t0 = mint_identity_token(
            root_did,
            root_sk,
            a1_did,
            ["fs:rw:/ws", "net:allow:*", "action:mandala.*"],
            now + 600,
        )
        c1 = delegate_token([t0], a1_sk, a2_did, ["fs:rw:/ws/sub", "net:deny", "action:mandala.exec"], now + 300)
        c2 = delegate_token(c1, a2_sk, a3_did, ["fs:ro:/ws/sub/a", "net:deny", "action:mandala.exec"], now + 120)
        c3 = delegate_token(c2, a3_sk, a4_did, ["fs:ro:/ws/sub/a", "net:deny", "action:mandala.exec"], now + 60)

        verified = verify_delegation_chain(
            c3,
            trusted_roots={root_did},
            required_capability="action:mandala.exec",
            expected_subject=a4_did,
            now=now,
        )
        self.assertEqual(verified["depth"], 3)
        self.assertEqual(verified["root_did"], root_did)
        self.assertEqual(verified["subject_did"], a4_did)

        # Depth 4 must fail closed
        _, a4_sk = keys.generate()
        with self.assertRaises(DelegationError) as ctx:
            delegate_token(c3, a4_sk, "did:key:zTooDeep", ["net:deny"], now + 30)
        self.assertEqual(ctx.exception.code, "delegation_depth_exceeded")

    def test_escalation_sybil_and_tampering_fail_closed(self):
        now = int(time.time())
        root_did, root_sk = keys.generate()
        sybil_did, sybil_sk = keys.generate()
        a1_did, a1_sk = keys.generate()
        a2_did, _ = keys.generate()

        t0 = mint_identity_token(root_did, root_sk, a1_did, ["fs:ro:/ws/sub", "net:deny", "action:mandala.status"], now + 300)

        # fs:ro -> fs:rw escalation refused
        with self.assertRaises(DelegationError) as c_rw:
            delegate_token([t0], a1_sk, a2_did, ["fs:rw:/ws/sub"], now + 200)
        self.assertEqual(c_rw.exception.code, "capability_escalation")

        # Path widening refused
        with self.assertRaises(DelegationError) as c_wide:
            delegate_token([t0], a1_sk, a2_did, ["fs:ro:/ws"], now + 200)
        self.assertEqual(c_wide.exception.code, "capability_escalation")

        # net:deny -> net:allow refused
        with self.assertRaises(DelegationError) as c_net:
            delegate_token([t0], a1_sk, a2_did, ["net:allow:example.com"], now + 200)
        self.assertEqual(c_net.exception.code, "capability_escalation")

        # Expiry escalation refused
        with self.assertRaises(DelegationError) as c_exp:
            delegate_token([t0], a1_sk, a2_did, ["fs:ro:/ws/sub"], now + 900)
        self.assertEqual(c_exp.exception.code, "expiry_escalation")

        # Untrusted sybil root refused
        sybil_tok = mint_identity_token(sybil_did, sybil_sk, a1_did, ["action:mandala.exec"], now + 300)
        with self.assertRaises(DelegationError) as c_syb:
            verify_delegation_chain([sybil_tok], trusted_roots={root_did}, now=now)
        self.assertEqual(c_syb.exception.code, "untrusted_root")

        # Tampered capability in signed link refused
        tampered = copy.deepcopy(t0)
        tampered["capabilities"] = ["action:mandala.*"]
        with self.assertRaises(DelegationError) as c_sig:
            verify_delegation_chain([tampered], trusted_roots={root_did}, now=now)
        self.assertEqual(c_sig.exception.code, "bad_signature")


class TestDualKernelCprVerification(unittest.TestCase):
    def _make_bundle(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        orch = Orchestrator(Path(tmp.name) / "state", runner=StubRunner())
        orch.add_tenant("tenant", ["did:key:zDual"])
        issued = orch.pass_("tenant", "did:key:zDual")
        orch.exec_("tenant", issued["slot_id"], "echo dual-ok", token=issued["token"])
        term = orch.terminate("tenant", issued["slot_id"])
        return orch.receipt(term["task_id"])

    def test_live_python_and_rust_verifiers_agree_on_trusted_and_tampered_bundles(self):
        rust_bin = discover_rust_verifier()
        if rust_bin is None:
            self.skipTest("compiled Rust continuity-receipt-verify binary not found")
        bundle = self._make_bundle()
        ok = verify_bundle_dual(bundle, rust_verifier_bin=rust_bin, require_rust=True)
        self.assertTrue(ok["trusted"])
        self.assertTrue(ok["dual_verified"])
        self.assertTrue(ok["agreement"])
        self.assertEqual(ok["verdict"], "TRUSTED")
        self.assertEqual(ok["rust"]["verdict"], "TRUSTED")

        # Tamper a receipt field: BOTH Python and Rust must reject identically
        bad = copy.deepcopy(bundle)
        bad["receipts"][0]["body"]["gate_id"] = "tampered-gate"
        res_bad = verify_bundle_dual(bad, rust_verifier_bin=rust_bin, require_rust=True)
        self.assertFalse(res_bad["trusted"])
        self.assertTrue(res_bad["dual_verified"])
        self.assertTrue(res_bad["agreement"])
        self.assertEqual(res_bad["verdict"], "UNTRUSTED")

    def test_verifier_disagreement_fails_closed_as_disagreement(self):
        bundle = self._make_bundle()
        with patch("gate_lite.dual_verify.discover_rust_verifier", return_value=Path("/fake/rust")), patch(
            "gate_lite.dual_verify._run_rust_verifier",
            return_value={"ok": True, "verdict": "UNTRUSTED", "exit_code": 1, "errors": ["forced"]},
        ):
            res = verify_bundle_dual(bundle)
            self.assertEqual(res["verdict"], "DISAGREEMENT")
            self.assertFalse(res["trusted"])
            self.assertFalse(res["agreement"])

    def test_require_rust_missing_binary_fails_closed(self):
        bundle = self._make_bundle()
        with patch("gate_lite.dual_verify.discover_rust_verifier", return_value=None):
            res = verify_bundle_dual(bundle, require_rust=True)
            self.assertEqual(res["verdict"], "UNAVAILABLE")
            self.assertFalse(res["trusted"])


class TestSanghaLandlockCompiler(unittest.TestCase):
    def test_occupied_sign_blocks_overlapping_peer_write_and_compiles_disjoint_scopes(self):
        now = int(time.time())
        claims = [
            {
                "claim_id": "claim-1342",
                "scope": "/repo/hosted-kit",
                "occupant": "@opencode",
                "mode": "rw",
                "intent": "wave-2 deployment update",
                "expires_at": now + 600,
            },
            {
                "claim_id": "claim-expired",
                "scope": "/repo/old-work",
                "occupant": "@sol",
                "mode": "rw",
                "expires_at": now - 10,
            },
        ]

        # Overlapping write fails closed with semantic OccupiedScopeError
        with self.assertRaises(OccupiedScopeError) as ctx:
            compile_sangha_leases(
                claims,
                agent_id="@antigravity",
                requested_write_scopes=["/repo/hosted-kit/deploy.yaml"],
                now=now,
            )
        payload = ctx.exception.as_dict()
        self.assertEqual(payload["error"], "scope_occupied")
        self.assertEqual(payload["occupant"], "@opencode")
        self.assertEqual(payload["claim_id"], "claim-1342")
        self.assertGreater(payload["remaining_s"], 0)

        # Disjoint write succeeds; peer claim becomes RO, expired claim is ignored
        compiled = compile_sangha_leases(
            claims,
            agent_id="@antigravity",
            requested_write_scopes=["/repo/mandala", "/repo/old-work"],
            now=now,
        )
        self.assertEqual(compiled["rw_paths"], ["/repo/mandala", "/repo/old-work"])
        self.assertIn("/repo/hosted-kit", compiled["ro_paths"])
        self.assertIn("--rw", compiled["wm_sandbox_args"])

        # Feed compiled VFS + policy directly into gate-lite Orchestrator
        with tempfile.TemporaryDirectory() as tmp:
            orch = Orchestrator(Path(tmp) / "state", runner=StubRunner())
            orch.add_tenant("tenant", ["did:key:zSangha"])
            issued = orch.pass_(
                "tenant",
                "did:key:zSangha",
                vfs=compiled["vfs"],
                policy=compiled["policy"],
            )
            # Writing to peer-occupied RO scope is denied fail-closed
            with self.assertRaises(PolicyError) as p_err:
                orch.exec_(
                    "tenant",
                    issued["slot_id"],
                    json.dumps({"program": "/bin/sh", "args": ["-c", "echo hi > /repo/hosted-kit/x.txt"]}),
                    token=issued["token"],
                )
            self.assertEqual(p_err.exception.rule, "vfs_ro_write")
            # Writing to caller's own RW scope succeeds
            res = orch.exec_(
                "tenant",
                issued["slot_id"],
                json.dumps({"program": "/bin/sh", "args": ["-c", "echo hi > /repo/mandala/ok.txt"]}),
                token=issued["token"],
            )
            self.assertEqual(res["exit"], 0)


class TestVishnuAspectAutoRollback(unittest.TestCase):
    def test_metsu_failure_quarantines_dirty_tree_and_restores_pristine_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orch = Orchestrator(root / "state", runner=_MutatingFailRunner(exit_code=2))
            agent = "did:key:zVishnu"
            orch.add_tenant("tenant", [agent])
            issued = orch.pass_("tenant", agent)
            ws = orch.workspaces_dir / issued["slot_id"]
            (ws / "good.txt").write_text("PRISTINE_STATE\n", encoding="utf-8")
            baseline_hash = tree_hash(ws)

            res = orch.exec_(
                "tenant",
                issued["slot_id"],
                "echo crash",
                token=issued["token"],
                auto_rollback=True,
            )
            self.assertEqual(res["exit"], 2)
            rebirth = res["vishnu_rebirth"]
            self.assertTrue(rebirth["triggered"])
            self.assertEqual(rebirth["reason"], "exit_code:2")
            self.assertTrue(rebirth["integrity_ok"])
            self.assertEqual(rebirth["restored_hash"], baseline_hash)
            self.assertNotEqual(rebirth["quarantine_hash"], baseline_hash)

            # Workspace restored cleanly; dirty state preserved in quarantine/
            self.assertEqual((ws / "good.txt").read_text(encoding="utf-8"), "PRISTINE_STATE\n")
            self.assertFalse((ws / "evil.tmp").exists())
            q_ws = orch.quarantine_dir / rebirth["quarantine_slot"]
            self.assertEqual((q_ws / "good.txt").read_text(encoding="utf-8"), "CORRUPTED_BY_FAULT\n")
            self.assertTrue((q_ws / "evil.tmp").is_file())

            term = orch.terminate("tenant", issued["slot_id"])
            bundle = orch.receipt(term["task_id"])
            self.assertEqual(verify_bundle(bundle).as_dict()["verdict"], "TRUSTED")


class TestDialoutWorkerDelegationAndDualVerify(unittest.TestCase):
    def test_dialout_enforces_delegation_chain_and_emits_dual_verified_pointer(self):
        dialout = _load_dialout()
        now = int(time.time())
        root_did, root_sk = keys.generate()
        agent_did, agent_sk = keys.generate()
        sub_did, _ = keys.generate()

        t0 = mint_identity_token(root_did, root_sk, agent_did, ["action:mandala.*"], now + 600)
        chain = delegate_token([t0], agent_sk, sub_did, ["action:mandala.exec"], now + 300)

        with tempfile.TemporaryDirectory() as tmp:
            orch = Orchestrator(Path(tmp) / "state", runner=StubRunner())
            orch.add_tenant("tenant", [sub_did])
            issued = orch.pass_("tenant", sub_did)

            # Unsigned directive must fail closed when trusted_roots is active
            with self.assertRaises(DelegationError):
                dialout._execute_directive(
                    orch,
                    "tenant",
                    "w-1",
                    {
                        "job_id": "j-unsigned",
                        "action": "mandala.exec",
                        "slot": issued["slot_id"],
                        "agent": sub_did,
                        "token": issued["token"],
                        "payload_ref": "echo nope",
                    },
                    trusted_roots={root_did},
                )

            # Valid 1-hop delegated directive succeeds and dual-verifies against Rust if built
            rust_bin = discover_rust_verifier()
            ptr = dialout._execute_directive(
                orch,
                "tenant",
                "w-1",
                {
                    "job_id": "j-signed",
                    "action": "mandala.exec",
                    "slot": issued["slot_id"],
                    "agent": sub_did,
                    "token": issued["token"],
                    "payload_ref": "echo delegated-ok",
                    "terminate": True,
                    "delegation_chain": chain,
                },
                trusted_roots={root_did},
                rust_verifier_bin=rust_bin,
                require_rust_verifier=(rust_bin is not None),
            )
            self.assertEqual(ptr["verdict"], "TRUSTED")
            self.assertEqual(ptr["delegation_root"], root_did)
            self.assertEqual(ptr["delegation_depth"], 1)
            if rust_bin is not None:
                self.assertTrue(ptr["dual_verified"])
                self.assertEqual(ptr["rust_verdict"], "TRUSTED")


if __name__ == "__main__":
    unittest.main()
