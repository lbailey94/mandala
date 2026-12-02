"""Read-only 72h M10 + VPS soak & M9 billing status aggregator (`mandala.soak_status.v1`)."""
from __future__ import annotations

import json
import shlex
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

SOAK_STATUS_SCHEMA = "mandala.soak_status.v1"

_REMOTE_PY = """
import json, os, sys
from pathlib import Path
raw_dir = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else ""
sdir = Path(os.path.expandvars(os.path.expanduser(raw_dir))) if raw_dir else (Path.home() / ".local" / "state" / "mandala")
out = {"state_dir": str(sdir), "checkpoint": None, "checkpoint_error": None, "billing": None, "billing_source": None, "billing_error": None}
ckpt_p = sdir / "vps_soak_72h.json"
if ckpt_p.is_file():
    try:
        out["checkpoint"] = json.loads(ckpt_p.read_text(encoding="utf-8"))
    except Exception as exc:
        out["checkpoint_error"] = str(exc)
else:
    out["checkpoint_error"] = f"checkpoint not found: {ckpt_p}"
for name in ("vps_billing_summary.json", "vps_billing_mirror.json"):
    bp = sdir / name
    if bp.is_file():
        try:
            b = json.loads(bp.read_text(encoding="utf-8"))
            if isinstance(b, dict):
                b.pop("line_items", None)
            out["billing"] = b
            out["billing_source"] = name
        except Exception as exc:
            out["billing_error"] = f"{name}: {exc}"
        break
print(json.dumps(out))
""".strip()


def default_local_checkpoint_path() -> Path:
    return Path.home() / ".local" / "state" / "mandala" / "soak_m10_72h.json"


def _normalize_ccy_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for ccy, amt in raw.items():
        if isinstance(ccy, str):
            try:
                out[ccy] = int(amt or 0)
            except (TypeError, ValueError):
                continue
    return out


def _normalize_nested_ccy_map(raw: Any) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, int]] = {}
    for key, inner in raw.items():
        if isinstance(key, str):
            norm = _normalize_ccy_map(inner)
            if norm:
                out[key] = norm
    return out


def _merge_ccy_map(dst: dict[str, int], src: dict[str, int]) -> None:
    for ccy, amt in src.items():
        dst[ccy] = dst.get(ccy, 0) + int(amt)


def _merge_nested_ccy_map(dst: dict[str, dict[str, int]], src: dict[str, dict[str, int]]) -> None:
    for key, inner in src.items():
        bucket = dst.setdefault(key, {})
        _merge_ccy_map(bucket, inner)


def _load_json_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"file not found: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"unreadable JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object in {path}"
    return data, None


def _strip_billing_line_items(billing: dict[str, Any] | None) -> dict[str, Any] | None:
    if billing is None:
        return None
    cleaned = dict(billing)
    cleaned.pop("line_items", None)
    return cleaned


def _fetch_vps_via_ssh(
    vps_ssh: str,
    *,
    vps_state_dir: str | None = None,
    ssh_timeout: int = 8,
) -> dict[str, Any]:
    timeout_s = max(1, int(ssh_timeout))
    remote_cmd = f"python3 -c {shlex.quote(_REMOTE_PY)} {shlex.quote(vps_state_dir or '')}"
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout_s}",
        vps_ssh,
        remote_cmd,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s + 5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"checkpoint": None, "checkpoint_error": f"ssh failed: {exc}", "billing": None, "billing_error": None}

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return {"checkpoint": None, "checkpoint_error": f"ssh exit {proc.returncode}: {err}", "billing": None, "billing_error": None}

    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        return {"checkpoint": None, "checkpoint_error": f"invalid JSON from ssh: {exc}", "billing": None, "billing_error": None}

    if not isinstance(payload, dict):
        return {"checkpoint": None, "checkpoint_error": "unexpected non-object payload from ssh", "billing": None, "billing_error": None}
    payload["billing"] = _strip_billing_line_items(payload.get("billing") if isinstance(payload.get("billing"), dict) else None)
    return payload


def _build_source_metrics(
    name: str,
    *,
    ckpt: dict[str, Any] | None,
    ckpt_error: str | None,
    billing: dict[str, Any] | None,
    billing_error: str | None,
    billing_source: str | None,
    now_ts: float,
) -> dict[str, Any]:
    if ckpt is None:
        return {
            "name": name,
            "present": False,
            "error": ckpt_error or "checkpoint missing",
            "billing_error": billing_error,
            "elapsed_hours": 0.0,
            "target_hours": 0.0,
            "progress_pct": 0.0,
            "runs_executed": 0,
            "runs_skipped": 0,
            "total_completed_cycles": 0,
            "total_failed_cycles": 0,
            "total_dual_verified_bundles": 0,
            "total_usd_minor": 0,
            "all_zero_host_drift": False,
            "all_billing_reconciled": False,
            "latest_p50_ms": None,
            "latest_statement_sha256": None,
            "tenant_totals": {},
            "rail_totals": {},
            "grand_totals": {},
            "age_s": None,
            "healthy": False,
        }

    started_at = ckpt.get("started_at")
    updated_at = ckpt.get("updated_at")
    target_hours = float(ckpt.get("target_hours") or 0.0)
    if "elapsed_hours" in ckpt and ckpt["elapsed_hours"] is not None:
        elapsed_hours = round(max(0.0, float(ckpt["elapsed_hours"])), 3)
    elif started_at is not None and updated_at is not None:
        elapsed_hours = round(max(0.0, (float(updated_at) - float(started_at)) / 3600.0), 3)
    else:
        elapsed_hours = 0.0

    progress_pct = round(min(100.0, (elapsed_hours / target_hours) * 100.0), 2) if target_hours > 0 else 0.0
    age_s = round(max(0.0, now_ts - float(updated_at)), 2) if updated_at is not None else None

    runs_executed = int(ckpt.get("runs_executed") or 0)
    runs_skipped = int(ckpt.get("runs_skipped") or 0)
    total_completed_cycles = int(ckpt.get("total_completed_cycles") or 0)
    total_failed_cycles = int(ckpt.get("total_failed_cycles") or 0)
    total_dual_verified_bundles = int(ckpt.get("total_dual_verified_bundles") or 0)
    ckpt_usd_minor = int(ckpt.get("total_usd_minor") or 0)
    all_zero_host_drift = bool(ckpt.get("all_zero_host_drift", False))
    all_billing_reconciled = bool(ckpt.get("all_billing_reconciled", False))

    latest_p50_ms: float | None = None
    latest_statement_sha256: str | None = None
    recent_ticks = ckpt.get("recent_ticks") or []
    if isinstance(recent_ticks, list):
        for tick in reversed(recent_ticks):
            if not isinstance(tick, dict):
                continue
            if latest_p50_ms is None and tick.get("p50_ms") is not None:
                latest_p50_ms = float(tick["p50_ms"])
            if latest_statement_sha256 is None and tick.get("statement_sha256"):
                latest_statement_sha256 = str(tick["statement_sha256"])
            if latest_p50_ms is not None and latest_statement_sha256 is not None:
                break

    tenant_totals: dict[str, dict[str, int]] = {}
    rail_totals: dict[str, dict[str, int]] = {}
    grand_totals: dict[str, int] = {}
    billing_verified: bool | None = None

    if billing is not None:
        billing_verified = billing.get("verified")
        if billing_verified is False:
            all_billing_reconciled = False
        tenant_totals = _normalize_nested_ccy_map(billing.get("tenant_totals"))
        rail_totals = _normalize_nested_ccy_map(billing.get("rail_totals"))
        grand_totals = _normalize_ccy_map(billing.get("grand_totals"))
        if latest_statement_sha256 is None and billing.get("statement_sha256"):
            latest_statement_sha256 = str(billing["statement_sha256"])
    elif ckpt_usd_minor > 0:
        grand_totals = {"USD": ckpt_usd_minor}

    total_usd_minor = ckpt_usd_minor if ("total_usd_minor" in ckpt or not grand_totals) else int(grand_totals.get("USD", 0))

    healthy = (
        ckpt_error is None
        and billing_error is None
        and total_failed_cycles == 0
        and all_zero_host_drift
        and all_billing_reconciled
        and (billing_verified is not False)
    )

    out: dict[str, Any] = {
        "name": name,
        "present": True,
        "error": billing_error,
        "schema": ckpt.get("schema"),
        "host": ckpt.get("host"),
        "kernel": ckpt.get("kernel"),
        "elapsed_hours": elapsed_hours,
        "target_hours": target_hours,
        "progress_pct": progress_pct,
        "runs_executed": runs_executed,
        "runs_skipped": runs_skipped,
        "total_completed_cycles": total_completed_cycles,
        "total_failed_cycles": total_failed_cycles,
        "total_dual_verified_bundles": total_dual_verified_bundles,
        "total_usd_minor": total_usd_minor,
        "all_zero_host_drift": all_zero_host_drift,
        "all_billing_reconciled": all_billing_reconciled,
        "latest_p50_ms": latest_p50_ms,
        "latest_statement_sha256": latest_statement_sha256,
        "tenant_totals": tenant_totals,
        "rail_totals": rail_totals,
        "grand_totals": grand_totals,
        "age_s": age_s,
        "healthy": healthy,
    }
    if billing_source is not None:
        out["billing_source"] = billing_source
    if billing_verified is not None:
        out["billing_verified"] = bool(billing_verified)
    return out


def collect_soak_status(
    *,
    local_checkpoint: str | Path | None = None,
    include_local: bool = True,
    local_billing_json: str | Path | None = None,
    vps_ssh: str | None = None,
    vps_state_dir: str | None = None,
    vps_checkpoint: str | Path | None = None,
    vps_billing_json: str | Path | None = None,
    ssh_timeout: int = 8,
    now: float | None = None,
) -> dict[str, Any]:
    """Collect local bare-metal and/or VPS soak checkpoints and billing rollups."""
    now_ts = float(now) if now is not None else time.time()
    sources: dict[str, dict[str, Any]] = {}

    if include_local:
        ckpt_path = (
            Path(local_checkpoint).expanduser()
            if local_checkpoint is not None
            else default_local_checkpoint_path()
        )
        ckpt, ckpt_err = _load_json_file(ckpt_path)
        l_billing: dict[str, Any] | None = None
        l_billing_err: str | None = None
        l_billing_src: str | None = None
        if local_billing_json is not None:
            lb_path = Path(local_billing_json).expanduser()
            loaded, l_billing_err = _load_json_file(lb_path)
            l_billing = _strip_billing_line_items(loaded)
            l_billing_src = lb_path.name
        sources["local"] = _build_source_metrics(
            "local",
            ckpt=ckpt,
            ckpt_error=ckpt_err,
            billing=l_billing,
            billing_error=l_billing_err,
            billing_source=l_billing_src,
            now_ts=now_ts,
        )

    want_vps = bool(vps_ssh or vps_checkpoint is not None or vps_billing_json is not None)
    if want_vps:
        ssh_payload: dict[str, Any] | None = None
        if vps_ssh and (vps_checkpoint is None or vps_billing_json is None):
            ssh_payload = _fetch_vps_via_ssh(
                vps_ssh,
                vps_state_dir=vps_state_dir,
                ssh_timeout=ssh_timeout,
            )

        if vps_checkpoint is not None:
            v_ckpt, v_ckpt_err = _load_json_file(Path(vps_checkpoint).expanduser())
        elif ssh_payload is not None:
            v_ckpt = ssh_payload.get("checkpoint") if isinstance(ssh_payload.get("checkpoint"), dict) else None
            v_ckpt_err = ssh_payload.get("checkpoint_error")
        else:
            v_ckpt, v_ckpt_err = None, "VPS checkpoint not specified"

        if vps_billing_json is not None:
            vb_path = Path(vps_billing_json).expanduser()
            loaded_vb, v_billing_err = _load_json_file(vb_path)
            v_billing = _strip_billing_line_items(loaded_vb)
            v_billing_src = vb_path.name
        elif ssh_payload is not None:
            v_billing = ssh_payload.get("billing") if isinstance(ssh_payload.get("billing"), dict) else None
            v_billing_err = ssh_payload.get("billing_error")
            v_billing_src = ssh_payload.get("billing_source")
        else:
            v_billing, v_billing_err, v_billing_src = None, None, None

        sources["vps"] = _build_source_metrics(
            "vps",
            ckpt=v_ckpt,
            ckpt_error=v_ckpt_err,
            billing=v_billing,
            billing_error=v_billing_err,
            billing_source=v_billing_src,
            now_ts=now_ts,
        )

    grand_totals: dict[str, int] = defaultdict(int)
    rail_totals: dict[str, dict[str, int]] = {}
    tenant_totals: dict[str, dict[str, int]] = {}
    total_completed = 0
    total_failed = 0
    total_dual = 0

    for src in sources.values():
        total_completed += int(src["total_completed_cycles"])
        total_failed += int(src["total_failed_cycles"])
        total_dual += int(src["total_dual_verified_bundles"])
        _merge_ccy_map(grand_totals, src["grand_totals"])
        _merge_nested_ccy_map(rail_totals, src["rail_totals"])
        _merge_nested_ccy_map(tenant_totals, src["tenant_totals"])

    if sources:
        all_zero_drift = all(bool(s["present"] and s["all_zero_host_drift"]) for s in sources.values())
        all_reconciled = all(bool(s["present"] and s["all_billing_reconciled"]) for s in sources.values())
        combined_healthy = all(bool(s["healthy"]) for s in sources.values())
    else:
        all_zero_drift = False
        all_reconciled = False
        combined_healthy = False

    combined = {
        "total_completed_cycles": total_completed,
        "total_failed_cycles": total_failed,
        "total_dual_verified_bundles": total_dual,
        "all_zero_host_drift": all_zero_drift,
        "all_billing_reconciled": all_reconciled,
        "grand_totals": dict(sorted(grand_totals.items())),
        "rail_totals": {k: dict(sorted(v.items())) for k, v in sorted(rail_totals.items())},
        "tenant_totals": {k: dict(sorted(v.items())) for k, v in sorted(tenant_totals.items())},
        "healthy": combined_healthy,
    }

    return {
        "schema": SOAK_STATUS_SCHEMA,
        "generated_at": round(now_ts, 2),
        "healthy": combined_healthy,
        "sources": sources,
        "combined": combined,
    }


def _fmt_ccy_map(ccy_map: dict[str, int]) -> str:
    if not ccy_map:
        return "0"
    return ", ".join(f"{amt} {ccy}" for ccy, amt in sorted(ccy_map.items()))


def format_soak_status_markdown(report: dict[str, Any]) -> str:
    """Format a `mandala.soak_status.v1` report as a compact GFM table for `THREAT_MODEL.md`."""
    lines = [
        "| Source | Progress | Runs (exec/skip) | Cycles (ok/fail) | Dual CPR 0.5 | Settled | p50 (ms) | Zero Drift | Reconciled | Healthy |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    sources = report.get("sources") or {}
    for name, src in sources.items():
        if not src.get("present"):
            lines.append(
                f"| `{name}` | missing | 0/0 | 0/0 | 0 | 0 | - | no | no | FAIL |"
            )
            continue
        prog = f"{src['elapsed_hours']:.2f}h / {src['target_hours']:.0f}h ({src['progress_pct']:.1f}%)"
        runs = f"{src['runs_executed']}/{src['runs_skipped']}"
        cycles = f"{src['total_completed_cycles']}/{src['total_failed_cycles']}"
        dual = str(src["total_dual_verified_bundles"])
        settled = _fmt_ccy_map(src.get("grand_totals") or {})
        p50 = f"{src['latest_p50_ms']:.2f}" if src.get("latest_p50_ms") is not None else "-"
        drift = "yes" if src.get("all_zero_host_drift") else "no"
        rec = "yes" if src.get("all_billing_reconciled") else "no"
        healthy = "PASS" if src.get("healthy") else "FAIL"
        lines.append(
            f"| `{name}` | {prog} | {runs} | {cycles} | {dual} | {settled} | {p50} | {drift} | {rec} | {healthy} |"
        )

    comb = report.get("combined") or {}
    comb_cycles = f"{comb.get('total_completed_cycles', 0)}/{comb.get('total_failed_cycles', 0)}"
    comb_dual = str(comb.get("total_dual_verified_bundles", 0))
    comb_settled = _fmt_ccy_map(comb.get("grand_totals") or {})
    comb_drift = "yes" if comb.get("all_zero_host_drift") else "no"
    comb_rec = "yes" if comb.get("all_billing_reconciled") else "no"
    comb_healthy = "PASS" if comb.get("healthy") else "FAIL"
    lines.append(
        f"| **combined** | - | - | {comb_cycles} | {comb_dual} | {comb_settled} | - | {comb_drift} | {comb_rec} | **{comb_healthy}** |"
    )

    rails = comb.get("rail_totals") or {}
    tenants = comb.get("tenant_totals") or {}
    if rails or tenants:
        lines.append("")
        if rails:
            rail_parts = [f"`{r}`: {_fmt_ccy_map(vals)}" for r, vals in sorted(rails.items())]
            lines.append("- **Rail totals:** " + "; ".join(rail_parts))
        if tenants:
            tenant_parts = [f"`{t}`: {_fmt_ccy_map(vals)}" for t, vals in sorted(tenants.items())]
            lines.append("- **Tenant totals:** " + "; ".join(tenant_parts))

    return "\n".join(lines)
