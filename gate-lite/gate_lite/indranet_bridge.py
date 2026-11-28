"""IndraNet v2 A2A/MCP sidecar bridge (`google/agentmesh` interop prototype).

Exposes a zero-dependency local HTTP sidecar for a Mandala `gate-lite` node:
  - `GET /.well-known/agent.json`: A2A Agent Card advertising Gate DID, runner
    confinement profile, `mandala.*` capabilities, and CPR 0.5 dual verification.
  - `POST /a2a/tasks`: Executes delegated `mandala.{exec,status,terminate,kill}`
    requests strictly after verifying an Ed25519 `DelegationProof` chain
    (`DIR-02`, depth <= 3) rooted in `trusted_roots`, then dual-verifies the
    emitted CPR 0.5 bundle via Python + compiled Rust `continuity-receipt-verify`.
"""
from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from continuity_receipt.canon import canonical_bytes, sha256_prefixed

from .delegation import DelegationError, verify_delegation_chain
from .dual_verify import discover_rust_verifier, verify_bundle_dual
from .orchestrator import Orchestrator, PassError, PolicyError, RunnerProfileError


def build_agent_card(
    orch: Orchestrator,
    *,
    node_name: str = "mandala-gate",
    endpoint_url: str = "http://127.0.0.1:8791",
    require_rust_verifier: bool = False,
) -> dict[str, Any]:
    r_info = orch.runner_info()
    rust_bin = discover_rust_verifier()
    return {
        "schema": "mandala.a2a.agent_card.v1",
        "name": node_name,
        "url": endpoint_url,
        "gate_id": orch.gate_id,
        "gate_did": orch.gate_did,
        "protocol_versions": ["mandala.mesh.v1", "a2a/0.2", "mcp/2025-03"],
        "auth": {
            "scheme": "mandala.delegation.v1",
            "algorithm": "Ed25519",
            "max_delegation_depth": 3,
        },
        "confinement": {
            "sandbox_class": r_info.get("class"),
            "profile_id": r_info.get("profile_id"),
            "profile_status": r_info.get("profile_status"),
            "executable_digest": r_info.get("runner_digest"),
        },
        "provenance": {
            "receipt_spec": "continuity-receipt/0.5",
            "dual_verifier_ready": rust_bin is not None,
            "require_rust_verifier": require_rust_verifier,
        },
        "skills": [
            {"id": "mandala.exec", "description": "Execute payload inside kernel-confined slot with CPR 0.5 receipt"},
            {"id": "mandala.status", "description": "Inspect slot confinement & receipt status"},
            {"id": "mandala.terminate", "description": "Seal slot and finalize offline-verifiable CPR 0.5 bundle"},
            {"id": "mandala.kill", "description": "Operator kill switch (SIGTERM->SIGKILL)"},
        ],
    }


class IndraNetBridgeHandler(BaseHTTPRequestHandler):
    server_version = "mandala-indranet-bridge/0.1"

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/.well-known/agent.json", "/agent.json"):
            host, port = self.server.server_address[:2]
            card = build_agent_card(
                self.server.orch,
                node_name=self.server.node_name,
                endpoint_url=f"http://{host}:{port}",
                require_rust_verifier=self.server.require_rust_verifier,
            )
            self._send_json(200, card)
            return
        if self.path == "/healthz":
            self._send_json(200, {"ok": True, "gate_id": self.server.orch.gate_id})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/a2a/tasks":
            self._send_json(404, {"error": "not_found"})
            return
        t0 = time.perf_counter()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 2 * 1024 * 1024:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError("request body must be a JSON object")
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": "malformed_request", "detail": str(exc)})
            return

        action = str(req.get("action") or "")
        if action not in ("mandala.exec", "mandala.status", "mandala.terminate", "mandala.kill"):
            self._send_json(400, {"error": "unsupported_action", "action": action})
            return

        # 1. Zero-Bypass Local Jurisdiction: verify Ed25519 DelegationProof chain first
        try:
            delegation = verify_delegation_chain(
                req.get("delegation_chain"),
                trusted_roots=self.server.trusted_roots,
                required_capability=f"action:{action}",
                expected_subject=req.get("agent"),
            )
        except DelegationError as exc:
            self._send_json(403, {"error": exc.code, "detail": str(exc)})
            return

        orch: Orchestrator = self.server.orch
        tenant = str(req.get("tenant") or self.server.default_tenant)
        slot_id = str(req.get("slot") or "")
        if not slot_id:
            self._send_json(400, {"error": "slot_required"})
            return

        # 2. Execute governed local gate-lite action
        try:
            if action == "mandala.exec":
                result = orch.exec_(
                    tenant,
                    slot_id,
                    str(req["payload_ref"]),
                    idempotency_key=req.get("idempotency_key"),
                    token=req.get("token"),
                    agent_id=req.get("agent"),
                    auto_rollback=bool(req.get("auto_rollback", False)),
                )
                if req.get("terminate") and orch.status(tenant, slot_id)["slot"]["state"] == "active":
                    term = orch.terminate(tenant, slot_id, reason=str(req.get("reason") or "completed"))
                    if term.get("receipt_id"):
                        result.setdefault("receipt_ids", []).append(term["receipt_id"])
            elif action == "mandala.status":
                result = orch.status(tenant, slot_id)
            elif action == "mandala.terminate":
                result = orch.terminate(tenant, slot_id, reason=str(req.get("reason") or "completed"))
            else:
                result = orch.kill(tenant, slot_id, signal_name=str(req.get("signal") or "SIGTERM"))
        except PolicyError as exc:
            self._send_json(403, exc.as_dict())
            return
        except (PassError, PermissionError, RunnerProfileError) as exc:
            self._send_json(403, {"error": type(exc).__name__, "detail": str(exc)})
            return
        except (KeyError, ValueError) as exc:
            self._send_json(400, {"error": type(exc).__name__, "detail": str(exc)})
            return

        # 3. Dual-verify emitted CPR 0.5 bundle (Python + compiled Rust verifier)
        status_info = orch.status(tenant, slot_id)
        task_id = status_info["slot"].get("task_id") or orch.task_id_for(slot_id)
        bundle = orch.receipt(task_id)
        dual = (
            verify_bundle_dual(
                bundle,
                rust_verifier_bin=self.server.rust_verifier_bin,
                require_rust=self.server.require_rust_verifier,
            )
            if bundle.get("receipts")
            else {"verdict": "NONE", "trusted": False, "dual_verified": False, "rust": {"status": "none"}}
        )
        receipt_ids = result.get("receipt_ids", [])
        pointer = {
            "schema": "mandala-cpr-pointer/0.5",
            "a2a_task_id": req.get("a2a_task_id") or task_id,
            "action": action,
            "gate_id": orch.gate_id,
            "slot_id": slot_id,
            "task_id": task_id,
            "sandbox_class": orch.runner_info()["class"],
            "exit": result.get("exit"),
            "stdout_hash": result.get("stdout_hash"),
            "head_receipt_id": receipt_ids[-1] if receipt_ids else None,
            "bundle_sha256": sha256_prefixed(canonical_bytes(bundle)),
            "verdict": dual["verdict"],
            "dual_verified": bool(dual["dual_verified"]),
            "rust_verdict": dual["rust"].get("verdict") or dual["rust"].get("status"),
            "delegation_root": delegation["root_did"],
            "delegation_depth": delegation["depth"],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
        status_code = 200 if (dual["verdict"] in ("TRUSTED", "NONE")) else 502
        self._send_json(status_code, pointer)


class IndraNetBridgeServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        orch: Orchestrator,
        *,
        trusted_roots: set[str],
        default_tenant: str = "default",
        node_name: str = "mandala-gate",
        rust_verifier_bin: str | Path | None = None,
        require_rust_verifier: bool = False,
    ):
        self.orch = orch
        self.trusted_roots = set(trusted_roots)
        self.default_tenant = default_tenant
        self.node_name = node_name
        self.rust_verifier_bin = rust_verifier_bin
        self.require_rust_verifier = require_rust_verifier
        super().__init__(server_address, IndraNetBridgeHandler)
