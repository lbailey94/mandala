#!/usr/bin/env python3
"""mandala-ctl — gate-lite v0 CLI (pass / exec / terminate / verify)."""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gate_lite.errors import PreflightError  # noqa: E402
from gate_lite.homeostat import evaluate_homeostat, select_homeostatic_route, sync_agent_sheets_regime  # noqa: E402
from gate_lite.pre_command import PolicyError, evaluate_pre_command  # noqa: E402
from gate_lite.sangha_bridge import (  # noqa: E402
    DEFAULT_SANGHA_URL,
    OccupiedScopeError,
    compile_sangha_leases,
    fetch_live_sangha_leases,
)


def _parse_payload_light(payload_ref: str) -> dict:
    """Zero-cryptography payload parser for fast CLI `gate-check`."""
    import shlex  # noqa: PLC0415

    text = payload_ref.strip()
    if text.startswith("{"):
        data = json.loads(text)
        program = data.get("program")
        if not isinstance(program, str) or not program:
            raise ValueError("payload envelope needs a non-empty string 'program'")
        args = data.get("args", [])
        declared = data.get("egress", [])
        return {"program": program, "args": args, "declared": declared, "egress": declared}
    parts = shlex.split(text)
    if not parts:
        raise ValueError("empty payload")
    return {"program": parts[0], "args": parts[1:], "declared": [], "egress": []}

RUNNER_PROFILE_MAP = {
    "bwrap-landlock-v1": "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock",
    "landlock-wm-v1": "runners/landlock-wm-v1/mandala-sandbox-landlock",
    "bwrap-v1": "runners/bwrap-v1/mandala-sandbox",
    "firecracker-snap-v1": "runners/firecracker-snap-v1/mandala-sandbox-firecracker",
    "podman-v1": "runners/podman-v1/mandala-sandbox-podman",
}


def resolve_grimoire_runner(root: Path, profile_path: Path | None = None) -> tuple[str | None, str | None]:
    """Resolve a Mandala runner binary path from `grimoire_profile.json`."""
    p = profile_path
    if p is None:
        env_p = (os.environ.get("WM_GRIMOIRE_PROFILE") or "").strip()
        p = Path(env_p) if env_p else (Path.home() / ".local" / "share" / "whitemagic" / "grimoire_profile.json")
    if not p.is_file():
        return None, f"grimoire profile not found at {p}"
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"invalid grimoire profile JSON: {exc}"
    conf = obj.get("confinement") or {}
    runner_id = str(conf.get("runner_profile") or "").strip()
    degraded_reason = conf.get("degraded_reason")
    if runner_id == "landlock-wm-direct-v1":
        sb = shutil.which("wm-sandbox") or str(Path.home() / ".local" / "bin" / "wm-sandbox")
        if Path(sb).is_file():
            return sb, None
        return None, "landlock-wm-direct-v1 selected by Grimoire, but wm-sandbox executable was not found"
    if runner_id == "pre-command-vfs":
        msg = degraded_reason or "Non-Linux / degraded host: pre-command + VFS policy active only; pass --demo for stub exec"
        return None, str(msg)
    rel = RUNNER_PROFILE_MAP.get(runner_id)
    if rel:
        cand = (root / rel).resolve()
        if cand.is_file():
            return str(cand), None
        return None, f"Grimoire selected runner '{runner_id}', but wrapper not found at {cand}"
    return None, f"unsupported Grimoire runner_profile: {runner_id!r}"


def _parse_json_object_arg(raw: str, flag: str) -> dict:
    """Parse a CLI JSON object argument (inline JSON or `@path`)."""
    text = Path(raw[1:]).read_text(encoding="utf-8") if raw.startswith("@") else raw
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag} must decode to a JSON object")
    return parsed


def build_orchestrator(args, *, homeostat_route: dict | None = None):
    from gate_lite.orchestrator import Orchestrator, build_runner  # noqa: PLC0415

    runner_path = args.runner or os.environ.get("WM_GATELITE_RUNNER")
    auto_flag = getattr(args, "auto_runner", False) or (runner_path == "auto")
    grimoire_diag = None
    if homeostat_route and homeostat_route.get("runner_path") and (auto_flag or not runner_path):
        runner_path = homeostat_route["runner_path"]
    elif auto_flag:
        runner_path, grimoire_diag = resolve_grimoire_runner(ROOT)
    slice_mode = args.slice or os.environ.get("WM_GATELITE_SLICE") == "1"
    sandbox_class = getattr(args, "sandbox_class", None) or os.environ.get("WM_MANDALA_SANDBOX_CLASS")
    if slice_mode and not runner_path:
        raise SystemExit(
            "--slice/WM_GATELITE_SLICE requires a runner path: pass --runner <path> "
            "or set WM_GATELITE_RUNNER"
        )
    runner = build_runner(runner_path, slice_mode, sandbox_class=sandbox_class)
    if runner is None and args.cmd == "exec" and not args.demo:
        if grimoire_diag:
            raise SystemExit(f"refusing to exec: {grimoire_diag}")
        raise SystemExit(
            "refusing to exec: no sandbox runner configured (pass --runner <path> "
            "[--slice], pass --auto-runner, or set WM_GATELITE_RUNNER), or pass --demo to run the simulated stub"
        )
    orchestrator = Orchestrator(args.state, gate_id=args.gate_id, runner=runner)
    if runner is None and args.cmd == "exec" and args.demo:
        print(
            "mandala-ctl: warning: simulated execution (stub runner); no sandbox involved",
            file=sys.stderr,
        )
    return orchestrator


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="mandala-ctl")
    parser.add_argument("--state", default="./gate-state")
    parser.add_argument("--gate-id", default="gate-lite-1")
    parser.add_argument("--runner", default=None, help="path to mandala-sandbox wrapper (or 'auto' for Grimoire profile)")
    parser.add_argument(
        "--auto-runner",
        action="store_true",
        help="resolve confinement runner from ~/.local/share/whitemagic/grimoire_profile.json",
    )
    parser.add_argument(
        "--sandbox-class",
        default=None,
        help="sandbox confinement class (e.g. landlock, landlock-v5, bwrap)",
    )
    parser.add_argument(
        "--slice",
        action="store_true",
        help="run payloads under a systemd user slice with cgroup quotas (G2)",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="allow exec with the built-in stub runner (simulated execution, no sandbox)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    tenant = sub.add_parser("tenant-add")
    tenant.add_argument("--tenant", required=True)
    tenant.add_argument("--agent", action="append", required=True)

    pass_cmd = sub.add_parser("pass")
    pass_cmd.add_argument("--tenant", required=True)
    pass_cmd.add_argument("--agent", required=True)
    pass_cmd.add_argument("--minutes", type=int, default=90)
    pass_cmd.add_argument("--class", dest="slot_class", default="small")
    pass_cmd.add_argument("--spend-minor", type=int, default=0)
    pass_cmd.add_argument("--idempotency-key", default=None)
    pass_cmd.add_argument(
        "--declared-effects",
        default=None,
        help="optional JSON object (or @path) declaring karmic effect signature",
    )

    exec_cmd = sub.add_parser("exec")
    exec_cmd.add_argument("--tenant", required=True)
    exec_cmd.add_argument("--slot", required=True)
    exec_cmd.add_argument("--payload-ref", required=True)
    token_input = exec_cmd.add_mutually_exclusive_group(required=True)
    token_input.add_argument("--token", help="pass token from `pass` (binds agent + slot, single use)")
    token_input.add_argument("--token-stdin", action="store_true", help="read the pass token from stdin without echoing or logging it")
    exec_cmd.add_argument("--idempotency-key", default=None)
    exec_cmd.add_argument(
        "--trace",
        default=None,
        help="path to a JSON agent trace evaluated by the PEB-23 trace guard and bound into task.execution",
    )
    exec_cmd.add_argument(
        "--auto-rollback",
        action="store_true",
        help="Vishnu-Aspect auto-rollback: quarantine dirty workspace and restore pre-exec git baseline on Metsu",
    )
    exec_cmd.add_argument(
        "--homeostat",
        action="store_true",
        help="check Lakshmi homeostasis before spawning; dynamically route runner tier when --auto-runner is set and shed load on critical regime unless WM_ACTUATION=0 or --no-shed",
    )
    exec_cmd.add_argument("--prefer-kvm", action="store_true", help="prefer firecracker-snap-v1 in optimal homeostatic regime when /dev/kvm snapshot is ready")
    exec_cmd.add_argument("--no-shed", action="store_true", help="downgrade to Tier 1 Landlock instead of shedding load on critical regime")
    exec_cmd.add_argument("--lakshmi-dir", default=None, help="override Lakshmi mirror dir for --homeostat")
    exec_cmd.add_argument(
        "--audit-read-set",
        action="store_true",
        help="capture deterministic mounted-file read_set_sha256 outside the child trust boundary via strace (0 ms overhead when omitted)",
    )
    exec_cmd.add_argument(
        "--declared-effects",
        default=None,
        help="optional JSON object (or @path) declaring karmic effect signature",
    )
    exec_cmd.add_argument(
        "--read-set-observer",
        default=None,
        choices=("none", "ptrace-strace", "fanotify-fid", "ebpf-tetragon"),
        help="optional read-set observer mode (none, ptrace-strace, fanotify-fid, ebpf-tetragon)",
    )
    exec_cmd.add_argument(
        "--strict-assurance",
        action="store_true",
        help="require complete read-set observation when declared_effects are active",
    )
    exec_cmd.add_argument(
        "--anchor-scitt-log",
        default=None,
        help="opt-in SCITT append-only transparency log dir to anchor the resulting chain_head",
    )

    settle = sub.add_parser("settle")
    settle.add_argument("--tenant", required=True)
    settle.add_argument("--slot", required=True)
    settle.add_argument("--rail", default="invoice")
    settle.add_argument("--rail-ref", required=True)
    settle.add_argument("--minor", type=int, required=True)

    term = sub.add_parser("terminate")
    term.add_argument("--tenant", required=True)
    term.add_argument("--slot", required=True)
    term.add_argument("--reason", default="completed")

    kill = sub.add_parser("kill")
    kill.add_argument("--tenant", required=True)
    kill.add_argument("--slot", required=True)
    kill.add_argument("--signal", default="SIGTERM")
    kill.add_argument("--wait", type=float, default=5.0, help="seconds before SIGKILL escalation")

    snap = sub.add_parser("snapshot")
    snap.add_argument("--tenant", required=True)
    snap.add_argument("--slot", required=True)

    restore = sub.add_parser("restore")
    restore.add_argument("--tenant", required=True)
    restore.add_argument("--slot", required=True)
    restore.add_argument("--snapshot", required=True, dest="snapshot_id")

    sweep = sub.add_parser("sweep")
    sweep.add_argument("--tenant", default=None)

    status = sub.add_parser("status")
    status.add_argument("--tenant", required=True)
    status.add_argument("--slot", required=True)

    list_cmd = sub.add_parser("list")
    list_cmd.add_argument("--tenant", required=True)

    receipt = sub.add_parser("receipt")
    receipt.add_argument("--task-id", required=True)
    receipt.add_argument("--verdict", action="store_true")
    receipt.add_argument(
        "--anchor-scitt-log",
        default=None,
        help="opt-in SCITT append-only transparency log dir to anchor the receipt chain_head",
    )

    # -- CLI-first Command & Control plane (agent-automatable JSON) --------
    homeostat_cmd = sub.add_parser("homeostat", help="Read Lakshmi Harmony Vector and compute CLI execution budget")
    homeostat_cmd.add_argument("--lakshmi-dir", default=None)
    homeostat_cmd.add_argument("--resolve-runner", action="store_true", help="resolve concrete executable path for recommended tier")
    homeostat_cmd.add_argument("--prefer-kvm", action="store_true", help="prefer firecracker-snap-v1 when optimal and KVM ready")
    homeostat_cmd.add_argument("--require-kvm", action="store_true", help="require firecracker-snap-v1 fail-closed (exit 5 if KVM unavailable)")
    homeostat_cmd.add_argument("--sync-sheets", action="store_true", help="sync agent_sheets.db host_regime and AP multipliers to evaluated homeostat")

    shell_cmd = sub.add_parser("shell", help="Emit unified mandala.shell.v1 CLI estate snapshot (zero GUI)")
    shell_cmd.add_argument("--lakshmi-dir", default=None)
    shell_cmd.add_argument("--gate-telemetry", default=None)
    shell_cmd.add_argument("--kekkai-stats", default=None)
    shell_cmd.add_argument("--board-dir", default=None)

    gc = sub.add_parser("gate-check", help="Pre-flight check payload against pre_command, Kekkai, and Lakshmi homeostat")
    gc.add_argument("--payload-ref", required=True)
    gc.add_argument("--workspace", default="/workspace")
    gc.add_argument("--strict", action="store_true")
    gc.add_argument("--kekkai", action="store_true", help="also consult local $0 Huginn-3 AF_UNIX Kekkai")
    gc.add_argument("--kekkai-auto", action="store_true", help="consult Huginn-3 only when homeostat allows (skips in conserve/critical)")
    gc.add_argument("--kekkai-enforce", action="store_true", help="exit non-zero if Huginn-3 emits a calibrated high-confidence veto")
    gc.add_argument("--homeostat", action="store_true", help="include Lakshmi homeostatic regime check")
    gc.add_argument("--lakshmi-dir", default=None)

    vd = sub.add_parser("verify-dual", help="Dual-verify CPR 0.5 bundle with Python + independent Rust verifier")
    vd.add_argument("--bundle", required=True, help="path to CPR JSON bundle")
    vd.add_argument("--rust-verifier", default=None)
    vd.add_argument("--require-rust", action="store_true")

    bl = sub.add_parser(
        "billing",
        help="Reconstruct M9 dual-verified per-tenant/per-rail billing statement from signed CPR 0.5 receipt bundles",
    )
    bl.add_argument("--receipts-dir", default=None, help="directory containing signed CPR JSON receipt bundles")
    bl.add_argument("--bundle", action="append", default=[], help="explicit CPR JSON bundle path (repeatable)")
    bl.add_argument("--rust-verifier", default=None, help="override independent Rust continuity-receipt-verify binary")
    bl.add_argument("--require-rust", action="store_true", help="fail closed if independent Rust verifier is unavailable")
    bl.add_argument("--allow-empty", action="store_true", help="succeed with empty statement if no bundles are found")
    bl.add_argument("--summary-only", action="store_true", help="omit line_items from stdout (still written to --out-json)")
    bl.add_argument("--out-json", default=None, help="atomically write full mandala.billing_statement.v1 JSON to path")

    ss = sub.add_parser(
        "soak-status",
        help="Aggregate local M10 and/or VPS 72h soak checkpoints and M9 billing mirrors",
    )
    ss.add_argument("--local-checkpoint", default=None, help="override local M10 soak checkpoint JSON path")
    ss.add_argument("--no-local", action="store_true", help="skip reading local M10 soak checkpoint")
    ss.add_argument("--local-billing-json", default=None, help="optional local M9 billing statement JSON path")
    ss.add_argument("--vps-ssh", default=None, help="SSH host alias to read remote VPS soak state (read-only)")
    ss.add_argument("--vps-state-dir", default=None, help="override remote VPS state dir (default $HOME/.local/state/mandala)")
    ss.add_argument("--vps-checkpoint", default=None, help="local override file for VPS soak checkpoint JSON")
    ss.add_argument("--vps-billing-json", default=None, help="local override file for VPS billing mirror JSON")
    ss.add_argument("--ssh-timeout", type=int, default=8, help="SSH ConnectTimeout in seconds (default 8)")
    ss.add_argument("--markdown", action="store_true", help="emit compact GFM table instead of JSON")

    ke = sub.add_parser(
        "kvm-exec",
        help="Run a one-shot command inside zero-NIC Firecracker KVM with optional vsock:5253 allowlisted egress and dual-verified CPR 0.5.3 receipt",
    )
    ke_cmd = ke.add_mutually_exclusive_group(required=True)
    ke_cmd.add_argument("--cmd", dest="shell_cmd", default=None, help="shell command executed via /bin/sh -c inside the KVM microVM")
    ke_cmd.add_argument("--program", default=None, help="executable path inside the KVM microVM")
    ke.add_argument("--arg", action="append", default=[], help="argument passed to --program (repeatable)")
    ke.add_argument("--workspace", default=None, help="host directory staged into guest /workspace (excludes .git/symlinks)")
    ke.add_argument("--egress-allow", action="append", default=[], help="allowed host:port destination(s) over vsock:5253 (repeatable or CSV)")
    ke.add_argument("--rw", action="store_true", help="mount guest /workspace read-write")
    ke.add_argument("--timeout-s", type=float, default=60.0, help="guest execution wall timeout in seconds (default 60)")
    ke.add_argument("--tenant", default="sangha-army", help="tenant identifier recorded in CPR 0.5.3 receipts")
    ke.add_argument("--agent", default="did:key:zSanghaArmy", help="agent DID recorded in CPR 0.5.3 receipts")
    ke.add_argument("--snapshot-dir", default=None, help="override Firecracker snapshot directory")
    ke.add_argument("--receipt-out", default=None, help="atomically write signed CPR 0.5.3 receipt bundle JSON to path")
    ke.add_argument("--rust-verifier", default=None, help="override independent Rust continuity-receipt-verify binary")
    ke.add_argument("--require-rust", action="store_true", help="fail closed if independent Rust verifier is unavailable or disagrees")
    ke.add_argument("--json", dest="as_json", action="store_true", help="emit structured mandala.kvm_exec.v1 JSON on stdout")

    sc = sub.add_parser("sangha-compile", help="Compile Sangha claims into VFS mounts & Landlock --ro/--rw flags")
    sc.add_argument("--agent", required=True)
    sc.add_argument("--rw", action="append", default=[])
    sc.add_argument("--ro", action="append", default=[])
    sc.add_argument("--claims-json", default=None, help="JSON file containing active Sangha claims list")
    sc.add_argument("--live-sangha", action="store_true", help="fetch live leases from Sangha Group Chat (:8787/api/chat/roster)")
    sc.add_argument("--sangha-url", default=None, help=f"override Sangha Group Chat base URL (default {DEFAULT_SANGHA_URL})")
    sc.add_argument("--allow-net", action="store_true")

    pf = sub.add_parser(
        "preflight",
        help="One-call cross-session agent preflight gate: Lakshmi homeostat + live Sangha leases + pre_command/Kekkai + runner route",
    )
    pf.add_argument("--agent", required=True, help="caller alias or session cid (e.g. @session3 or cid8)")
    pf.add_argument("--rw", action="append", default=[], help="requested writable repo/path scope(s)")
    pf.add_argument("--ro", action="append", default=[], help="requested read-only path scope(s)")
    pf.add_argument("--payload-ref", default=None, help="optional command/JSON payload to gate with pre_command + Kekkai")
    pf.add_argument("--workspace", default="/workspace")
    pf.add_argument("--strict", action="store_true", help="enable strict pre_command policy (credentials, side-channels, RCE)")
    pf.add_argument("--kekkai-auto", action="store_true", help="consult Huginn-3 only when homeostat allows (skips in conserve/critical)")
    pf.add_argument("--kekkai-enforce", action="store_true", help="exit 2 on calibrated high-confidence Huginn-3 veto")
    pf.add_argument("--kekkai-trinity", action="store_true", help="screen payload fail-closed via live 3-organ wm-kekkai-trinity shell CLI (exit 2 on veto/unavailable)")
    pf.add_argument("--live-sangha", action="store_true", help="fetch live leases from Sangha Group Chat (:8787/api/chat/roster)")
    pf.add_argument("--sangha-url", default=None, help=f"override Sangha Group Chat base URL (default {DEFAULT_SANGHA_URL})")
    pf.add_argument("--claims-json", default=None, help="optional JSON file of additional Sangha claims")
    pf.add_argument("--lakshmi-dir", default=None, help="override Lakshmi mirror dir")
    pf.add_argument("--prefer-kvm", action="store_true", help="prefer firecracker-snap-v1 in optimal regime when KVM snapshot ready")
    pf.add_argument("--require-kvm", action="store_true", help="require firecracker-snap-v1 fail-closed (exit 5 if KVM/snapshot unavailable)")
    pf.add_argument("--no-shed", action="store_true", help="downgrade instead of returning exit 4 on critical homeostasis")
    pf.add_argument("--allow-net", action="store_true")

    dl = sub.add_parser("delegate", help="Mint, attenuate, or verify Ed25519 DelegationProof chains")
    dl_sub = dl.add_subparsers(dest="delegate_cmd", required=True)
    dl_mint = dl_sub.add_parser("mint")
    dl_mint.add_argument("--root-key", required=True, help="path to raw 32-byte Ed25519 private key")
    dl_mint.add_argument("--subject", required=True)
    dl_mint.add_argument("--cap", action="append", required=True)
    dl_mint.add_argument("--ttl-s", type=int, default=3600)
    dl_ext = dl_sub.add_parser("extend")
    dl_ext.add_argument("--chain-json", required=True)
    dl_ext.add_argument("--parent-key", required=True)
    dl_ext.add_argument("--child", required=True)
    dl_ext.add_argument("--cap", action="append", required=True)
    dl_ext.add_argument("--ttl-s", type=int, default=1800)
    dl_ver = dl_sub.add_parser("verify")
    dl_ver.add_argument("--chain-json", required=True)
    dl_ver.add_argument("--trusted-root", action="append", default=[])
    dl_ver.add_argument("--required-cap", default=None)
    dl_ver.add_argument("--expected-subject", default=None)

    args = parser.parse_args(argv)

    # Stateless / read-only C2 commands run without requiring an Orchestrator state dir
    if args.cmd == "homeostat":
        out = evaluate_homeostat(args.lakshmi_dir)
        if args.sync_sheets:
            out["agent_sheets_sync"] = sync_agent_sheets_regime(args.lakshmi_dir, homeostat=out)
        if args.resolve_runner or args.require_kvm:
            out["route"] = select_homeostatic_route(
                out,
                gate_lite_root=ROOT,
                prefer_kvm=args.prefer_kvm,
                require_kvm=args.require_kvm,
            )
            if args.require_kvm and out["route"].get("selected_runner") != "firecracker-snap-v1":
                print(json.dumps(out, indent=2))
                return 5
        print(json.dumps(out, indent=2))
        return 4 if out["budget"]["shed_load"] else 0

    if args.cmd == "shell":
        lakshmi_dir = Path(args.lakshmi_dir).expanduser() if args.lakshmi_dir else (Path.home() / ".local" / "share" / "lakshmi")
        sys.path.insert(0, str(ROOT.parent / "LAKSHMI"))
        import dashboard as lakshmi_dash  # noqa: PLC0415

        snap = lakshmi_dash.mandala_shell_snapshot(
            str(lakshmi_dir),
            gate_telemetry_path=args.gate_telemetry,
            kekkai_stats_path=args.kekkai_stats,
            board_dir=args.board_dir,
        )
        snap["homeostat"] = evaluate_homeostat(lakshmi_dir)
        print(json.dumps(snap, indent=2))
        return 0

    if args.cmd == "gate-check":
        plan = _parse_payload_light(args.payload_ref)
        policy = {"mode": "strict" if args.strict else "default"}
        out: dict = {"allowed": True, "policy_mode": policy["mode"]}
        try:
            out["pre_command"] = evaluate_pre_command(plan, workspace=args.workspace, policy=policy)
        except PolicyError as exc:
            out["allowed"] = False
            out["denial"] = exc.as_dict()
            print(json.dumps(out, indent=2))
            return 2
        hs = None
        if args.homeostat or args.kekkai_auto:
            hs = evaluate_homeostat(args.lakshmi_dir)
            out["homeostat"] = hs
            out["route"] = select_homeostatic_route(hs, gate_lite_root=ROOT)
            if hs["budget"]["shed_load"]:
                out["allowed"] = False
                out["shed_load"] = True
                print(json.dumps(out, indent=2))
                return 4
        run_kekkai = args.kekkai or args.kekkai_enforce
        if args.kekkai_auto:
            if hs and hs["budget"].get("kekkai_mode") == "deterministic_only":
                out["kekkai"] = {"skipped": True, "reason": "homeostat_deterministic_only", "regime": hs["regime"]}
                run_kekkai = False
            else:
                run_kekkai = True
        if run_kekkai:
            from gate_lite.kekkai_neural import classify_command_plan  # noqa: PLC0415

            kk = classify_command_plan(plan)
            out["kekkai"] = kk
            enforced_verdict = kk.get("calibrated_verdict") or kk.get("verdict")
            if args.kekkai_enforce and enforced_verdict == "veto":
                out["allowed"] = False
                print(json.dumps(out, indent=2))
                return 2
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "verify-dual":
        from gate_lite.dual_verify import verify_bundle_dual  # noqa: PLC0415

        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
        out = verify_bundle_dual(
            bundle,
            rust_verifier_bin=args.rust_verifier,
            require_rust=args.require_rust,
        )
        print(json.dumps(out, indent=2))
        return 0 if out["trusted"] else 1

    if args.cmd == "billing":
        from gate_lite.billing import reconstruct_billing_from_bundles  # noqa: PLC0415

        bundle_paths: list[Path] = []
        load_errors: list[str] = []
        if args.receipts_dir:
            rdir = Path(args.receipts_dir).expanduser()
            if not rdir.is_dir():
                print(json.dumps({"error": f"receipts directory not found: {rdir}"}), file=sys.stderr)
                return 2
            bundle_paths.extend(sorted(p for p in rdir.rglob("*.json") if p.is_file()))
        for bp in args.bundle:
            p = Path(bp).expanduser()
            if not p.is_file():
                load_errors.append(f"{p}: bundle file not found")
            else:
                bundle_paths.append(p)
        if not args.receipts_dir and not args.bundle:
            print(json.dumps({"error": "provide --receipts-dir and/or --bundle"}), file=sys.stderr)
            return 2

        bundles: list[dict] = []
        for p in bundle_paths:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or not isinstance(data.get("receipts"), list):
                    load_errors.append(f"{p.name}: not a valid CPR receipt bundle object")
                else:
                    bundles.append(data)
            except (OSError, ValueError) as exc:
                load_errors.append(f"{p.name}: unreadable JSON ({exc})")

        stmt = reconstruct_billing_from_bundles(
            bundles,
            rust_verifier_bin=args.rust_verifier,
            require_rust=args.require_rust,
        )
        if load_errors:
            stmt["errors"] = [*load_errors, *stmt["errors"]]
            stmt["verified"] = False
        if not bundles and not args.allow_empty:
            stmt["errors"] = ["no receipt bundles found", *stmt["errors"]]
            stmt["verified"] = False
        if args.out_json:
            out_path = Path(args.out_json).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = out_path.with_suffix(out_path.suffix + f".tmp.{os.getpid()}")
            tmp_path.write_text(json.dumps(stmt, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, out_path)
        display = dict(stmt)
        if args.summary_only:
            display.pop("line_items", None)
        print(json.dumps(display, indent=2))
        return 0 if stmt["verified"] else 1

    if args.cmd == "soak-status":
        from gate_lite.soak_status import collect_soak_status, format_soak_status_markdown  # noqa: PLC0415

        report = collect_soak_status(
            local_checkpoint=args.local_checkpoint,
            include_local=not args.no_local,
            local_billing_json=args.local_billing_json,
            vps_ssh=args.vps_ssh,
            vps_state_dir=args.vps_state_dir,
            vps_checkpoint=args.vps_checkpoint,
            vps_billing_json=args.vps_billing_json,
            ssh_timeout=args.ssh_timeout,
        )
        if args.markdown:
            print(format_soak_status_markdown(report))
        else:
            print(json.dumps(report, indent=2))
        return 0 if report["healthy"] else 1

    if args.cmd == "sangha-compile":
        claims = json.loads(Path(args.claims_json).read_text(encoding="utf-8")) if args.claims_json else []
        sangha_feed = None
        if args.live_sangha or args.sangha_url:
            live_claims, sangha_feed = fetch_live_sangha_leases(args.sangha_url)
            claims = [*claims, *live_claims]
        try:
            out = compile_sangha_leases(
                claims,
                agent_id=args.agent,
                requested_write_scopes=args.rw,
                requested_read_scopes=args.ro,
                allow_net=args.allow_net,
            )
        except OccupiedScopeError as exc:
            err_body = exc.as_dict()
            if sangha_feed is not None:
                err_body["sangha_feed"] = sangha_feed
            print(json.dumps(err_body, indent=2), file=sys.stderr)
            return 3
        if sangha_feed is not None:
            out["sangha_feed"] = sangha_feed
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "kvm-exec":
        from gate_lite.kvm_exec import run_kvm_exec  # noqa: PLC0415

        program = "/bin/sh" if args.shell_cmd is not None else args.program
        prog_args = ["-c", args.shell_cmd] if args.shell_cmd is not None else list(args.arg or [])
        try:
            res = run_kvm_exec(
                program=program,
                args=prog_args,
                workspace=Path(args.workspace).expanduser() if args.workspace else None,
                egress_allow=args.egress_allow,
                rw=args.rw,
                timeout_s=args.timeout_s,
                tenant=args.tenant,
                agent=args.agent,
                gate_id=args.gate_id,
                snapshot_dir=Path(args.snapshot_dir).expanduser() if args.snapshot_dir else None,
                receipt_out=Path(args.receipt_out).expanduser() if args.receipt_out else None,
                require_rust=args.require_rust,
                rust_verifier_bin=args.rust_verifier,
            )
        except (OSError, ValueError) as exc:
            err_payload = {"schema": "mandala.kvm_exec.v1", "ok": False, "exit_code": 2, "error": str(exc)}
            print(json.dumps(err_payload, indent=2), file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("stdout"):
                sys.stdout.write(res["stdout"])
                sys.stdout.flush()
            if res.get("stderr"):
                sys.stderr.write(res["stderr"])
                sys.stderr.flush()
            if res.get("error"):
                print(f"[kvm-exec] {res['error']}: {res.get('detail', '')}", file=sys.stderr)
        return int(res.get("exit_code", 1))

    if args.cmd == "preflight":
        hs = evaluate_homeostat(args.lakshmi_dir)
        route = select_homeostatic_route(
            hs,
            gate_lite_root=ROOT,
            prefer_kvm=args.prefer_kvm,
            require_kvm=args.require_kvm,
        )
        out: dict = {
            "schema": "mandala.preflight.v1",
            "allowed": True,
            "exit_code": 0,
            "agent": args.agent,
            "homeostat": hs,
            "route": route,
        }
        if args.require_kvm and route.get("selected_runner") != "firecracker-snap-v1":
            out["allowed"] = False
            out["exit_code"] = 5
            out["reason"] = "kvm_required_unavailable"
            print(json.dumps(out, indent=2))
            return 5
        if hs["budget"]["shed_load"] and not args.no_shed:
            out["allowed"] = False
            out["exit_code"] = 4
            out["reason"] = "homeostatic_shed_load"
            print(json.dumps(out, indent=2))
            return 4

        claims = json.loads(Path(args.claims_json).read_text(encoding="utf-8")) if args.claims_json else []
        sangha_feed = None
        if args.live_sangha or args.sangha_url:
            live_claims, sangha_feed = fetch_live_sangha_leases(args.sangha_url)
            claims = [*claims, *live_claims]
        try:
            compiled = compile_sangha_leases(
                claims,
                agent_id=args.agent,
                requested_write_scopes=args.rw,
                requested_read_scopes=args.ro,
                allow_net=args.allow_net,
            )
            if sangha_feed is not None:
                compiled["sangha_feed"] = sangha_feed
            out["sangha"] = compiled
        except OccupiedScopeError as exc:
            out["allowed"] = False
            out["exit_code"] = 3
            out["reason"] = "scope_occupied"
            out["occupied"] = exc.as_dict()
            if sangha_feed is not None:
                out["sangha_feed"] = sangha_feed
            print(json.dumps(out, indent=2))
            return 3

        if args.payload_ref:
            plan = _parse_payload_light(args.payload_ref)
            policy = {"mode": "strict" if args.strict else "default"}
            try:
                out["pre_command"] = evaluate_pre_command(plan, workspace=args.workspace, policy=policy)
            except PolicyError as exc:
                out["allowed"] = False
                out["exit_code"] = 2
                out["reason"] = "policy_denied"
                out["denial"] = exc.as_dict()
                print(json.dumps(out, indent=2))
                return 2
            if args.kekkai_trinity:
                from gate_lite.kekkai_neural import _command_text, query_kekkai_trinity_shell  # noqa: PLC0415

                kt = query_kekkai_trinity_shell(_command_text(plan), fail_closed=True)
                out["kekkai_trinity"] = kt
                if kt.get("veto") or kt.get("verdict") != "allow":
                    out["allowed"] = False
                    out["exit_code"] = 2
                    out["reason"] = "kekkai_trinity_veto"
                    print(json.dumps(out, indent=2))
                    return 2
            run_kekkai = args.kekkai_enforce
            if args.kekkai_auto:
                if hs["budget"].get("kekkai_mode") == "deterministic_only":
                    out["kekkai"] = {"skipped": True, "reason": "homeostat_deterministic_only", "regime": hs["regime"]}
                    run_kekkai = False
                else:
                    run_kekkai = True
            if run_kekkai:
                from gate_lite.kekkai_neural import classify_command_plan  # noqa: PLC0415

                kk = classify_command_plan(plan)
                out["kekkai"] = kk
                enforced_v = kk.get("calibrated_verdict") or kk.get("verdict")
                if args.kekkai_enforce and enforced_v == "veto":
                    out["allowed"] = False
                    out["exit_code"] = 2
                    out["reason"] = "kekkai_neural_veto"
                    print(json.dumps(out, indent=2))
                    return 2

        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "delegate":
        import time as _time  # noqa: PLC0415
        from continuity_receipt import keys as cr_keys  # noqa: PLC0415
        from gate_lite.delegation import (  # noqa: PLC0415
            DelegationError,
            delegate_token,
            mint_identity_token,
            verify_delegation_chain,
        )

        try:
            if args.delegate_cmd == "mint":
                sk = cr_keys.private_from_raw(Path(args.root_key).read_bytes())
                root_did = cr_keys.pubkey_to_did_key(sk.public_key())
                tok = mint_identity_token(root_did, sk, args.subject, args.cap, int(_time.time()) + args.ttl_s)
                print(json.dumps([tok], indent=2))
                return 0
            if args.delegate_cmd == "extend":
                parent_chain = json.loads(Path(args.chain_json).read_text(encoding="utf-8"))
                sk = cr_keys.private_from_raw(Path(args.parent_key).read_bytes())
                chain = delegate_token(parent_chain, sk, args.child, args.cap, int(_time.time()) + args.ttl_s)
                print(json.dumps(chain, indent=2))
                return 0
            chain = json.loads(Path(args.chain_json).read_text(encoding="utf-8"))
            verified = verify_delegation_chain(
                chain,
                trusted_roots=set(args.trusted_root) if args.trusted_root else None,
                required_capability=args.required_cap,
                expected_subject=args.expected_subject,
            )
            print(json.dumps(verified, indent=2))
            return 0
        except DelegationError as exc:
            print(json.dumps({"error": exc.code, "detail": str(exc)}), file=sys.stderr)
            return 2
    token = None
    exec_hs = None
    exec_route = None
    if args.cmd == "exec":
        token = sys.stdin.readline().rstrip("\r\n") if args.token_stdin else args.token
        if not token:
            print(json.dumps({"error": "token_required", "detail": "pass token input is empty"}), file=sys.stderr)
            return 2
        if args.homeostat:
            exec_hs = evaluate_homeostat(args.lakshmi_dir)
            if exec_hs["budget"]["shed_load"] and not args.no_shed:
                print(json.dumps({"error": "homeostatic_shed_load", "homeostat": exec_hs}), file=sys.stderr)
                return 4
            if not args.demo:
                exec_route = select_homeostatic_route(
                    exec_hs,
                    gate_lite_root=ROOT,
                    prefer_kvm=getattr(args, "prefer_kvm", False),
                )

    from gate_lite.orchestrator import EmitterError  # noqa: PLC0415

    try:
        orch = build_orchestrator(args, homeostat_route=exec_route)
    except PreflightError as exc:
        print(json.dumps(exc.as_dict()), file=sys.stderr)
        return 3

    try:
        if args.cmd == "tenant-add":
            output = orch.add_tenant(args.tenant, args.agent)
        elif args.cmd == "pass":
            spend_cap = {"minor": args.spend_minor, "currency": "USD"} if args.spend_minor else None
            pass_kwargs = {}
            if args.declared_effects is not None:
                pass_kwargs["declared_effects"] = _parse_json_object_arg(
                    args.declared_effects, "--declared-effects"
                )
            output = orch.pass_(
                args.tenant,
                args.agent,
                minutes=args.minutes,
                slot_class=args.slot_class,
                spend_cap=spend_cap,
                idempotency_key=args.idempotency_key,
                **pass_kwargs,
            )
        elif args.cmd == "exec":
            exec_kwargs = {}
            if args.declared_effects is not None:
                exec_kwargs["declared_effects"] = _parse_json_object_arg(
                    args.declared_effects, "--declared-effects"
                )
            if args.read_set_observer is not None:
                exec_kwargs["read_set_observer"] = args.read_set_observer
            if args.strict_assurance:
                exec_kwargs["strict_assurance"] = True
            output = orch.exec_(
                args.tenant,
                args.slot,
                args.payload_ref,
                idempotency_key=args.idempotency_key,
                token=token,
                trace_path=args.trace,
                auto_rollback=args.auto_rollback,
                audit_read_set=args.audit_read_set,
                **exec_kwargs,
            )
            if exec_hs is not None:
                output["homeostat"] = {
                    "regime": exec_hs["regime"],
                    "harmony_score": exec_hs["harmony_score"],
                    "selected_runner": exec_route["selected_runner"] if exec_route else None,
                    "routed_by": exec_route["routed_by"] if exec_route else "explicit",
                    "kekkai_mode": exec_hs["budget"]["kekkai_mode"],
                    "recommended_concurrency": exec_hs["budget"]["recommended_concurrency"],
                }
            if args.anchor_scitt_log:
                tid = output.get("task_id") or orch.task_id_for(args.slot)
                if tid:
                    from tools.scitt_anchor import ScittLog  # noqa: PLC0415

                    bundle = orch.receipt(tid)
                    if bundle.get("chain_head"):
                        output["scitt_anchor"] = ScittLog(args.anchor_scitt_log).anchor(
                            chain_head=bundle["chain_head"],
                            spec_version=str(bundle.get("spec") or "continuity-receipt/0.5"),
                            run_id=str(tid),
                        )
        elif args.cmd == "settle":
            output = orch.settle(args.tenant, args.slot, args.rail, args.rail_ref, args.minor)
        elif args.cmd == "terminate":
            output = orch.terminate(args.tenant, args.slot, reason=args.reason)
        elif args.cmd == "kill":
            output = orch.kill(args.tenant, args.slot, signal_name=args.signal, wait_s=args.wait)
        elif args.cmd == "snapshot":
            output = orch.snapshot(args.tenant, args.slot)
        elif args.cmd == "restore":
            output = orch.restore(args.tenant, args.slot, args.snapshot_id)
        elif args.cmd == "sweep":
            output = orch.sweep_expired(args.tenant)
        elif args.cmd == "status":
            output = orch.status(args.tenant, args.slot)
        elif args.cmd == "list":
            output = orch.list_(args.tenant)
        elif args.cmd == "receipt":
            bundle = orch.receipt(args.task_id)
            anchor_rec = None
            if args.anchor_scitt_log and bundle.get("chain_head"):
                from tools.scitt_anchor import ScittLog  # noqa: PLC0415

                anchor_rec = ScittLog(args.anchor_scitt_log).anchor(
                    chain_head=bundle["chain_head"],
                    spec_version=str(bundle.get("spec") or "continuity-receipt/0.5"),
                    run_id=str(bundle.get("task_id") or args.task_id),
                )
            if args.verdict:
                from continuity_receipt import verify_bundle
                output = verify_bundle(bundle).as_dict()
            else:
                output = bundle
            if anchor_rec is not None:
                output["scitt_anchor"] = anchor_rec
        else:  # pragma: no cover
            parser.error("unknown command")
    except EmitterError as exc:
        print(json.dumps({"error": str(exc), "code": "emitter_unavailable"}), file=sys.stderr)
        return 3
    except PreflightError as exc:
        print(json.dumps(exc.as_dict()), file=sys.stderr)
        return 3
    except (KeyError, PermissionError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(json.dumps(output, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
