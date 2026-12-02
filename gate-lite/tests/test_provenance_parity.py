"""CI-enforced provenance and digest parity tests for gate-lite runner profiles and tools."""
from __future__ import annotations

import hashlib
import json
import re
import unittest
from pathlib import Path

from gate_lite import orchestrator as orch_mod

GATE_LITE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = GATE_LITE_ROOT.parent
RUNNERS_DIR = GATE_LITE_ROOT / "runners"
TOOLS_DIR = GATE_LITE_ROOT / "tools"

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
HOST_BINARY_CONSTANTS = {
    "bwrap": "PROFILE_BWRAP_SHA256",
    "jq": "PROFILE_JQ_SHA256",
    "wm-sandbox": "PROFILE_WM_SANDBOX_SHA256",
}


def _sha256_hex(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _strip_sha256_prefix(digest: str) -> str:
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise AssertionError(f"expected 'sha256:<hex>' digest, got {digest!r}")
    hex_part = digest.split(":", 1)[1]
    if not _SHA256_HEX_RE.match(hex_part):
        raise AssertionError(f"invalid sha256 hex digest: {digest!r}")
    return hex_part


class TestProvenanceParity(unittest.TestCase):
    """Verify every runner PROVENANCE.json, disk artifact, and orchestrator constant agrees."""

    def _load_all_provenance(self) -> dict[str, tuple[Path, dict]]:
        prov_files = sorted(RUNNERS_DIR.glob("*/PROVENANCE.json"))
        self.assertGreaterEqual(len(prov_files), 5, "expected runner PROVENANCE.json manifests")
        loaded: dict[str, tuple[Path, dict]] = {}
        for p in prov_files:
            profile_dir = p.parent.name
            data = json.loads(p.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict, f"{p} must be a JSON object")
            loaded[profile_dir] = (p, data)
        return loaded

    def test_every_provenance_wrapper_matches_disk_sha256(self):
        manifests = self._load_all_provenance()
        for profile_dir, (prov_path, data) in manifests.items():
            with self.subTest(profile=profile_dir):
                expected_hex = data.get("sha256")
                self.assertIsInstance(expected_hex, str)
                self.assertRegex(expected_hex, _SHA256_HEX_RE, f"{prov_path} has invalid sha256")

                source_path = data.get("source_path")
                self.assertIsInstance(source_path, str)
                self.assertTrue(source_path, f"{prov_path} missing source_path")

                if profile_dir == "bwrap-v1":
                    # Legacy source_path points to MANDALAOS_SOVEREIGN/scripts/mandala-sandbox;
                    # verify both the in-repo runner copy and the sovereign copy match.
                    self.assertEqual(source_path, "scripts/mandala-sandbox")
                    candidates = [
                        RUNNERS_DIR / "bwrap-v1" / "mandala-sandbox",
                        REPO_ROOT / "MANDALAOS_SOVEREIGN" / "scripts" / "mandala-sandbox",
                    ]
                else:
                    candidates = [REPO_ROOT / source_path]

                for target in candidates:
                    self.assertTrue(target.is_file(), f"missing runner wrapper on disk: {target}")
                    self.assertEqual(
                        _sha256_hex(target),
                        expected_hex,
                        f"disk sha256 mismatch for {target} vs {prov_path}",
                    )

    def test_every_provenance_dependencies_match_disk_and_pinned_host_baselines(self):
        manifests = self._load_all_provenance()
        for profile_dir, (prov_path, data) in manifests.items():
            deps = data.get("dependencies")
            if not deps:
                continue
            self.assertIsInstance(deps, dict, f"{prov_path} dependencies must be an object")
            runner_dir = prov_path.parent
            for dep_name, dep_hex in deps.items():
                with self.subTest(profile=profile_dir, dependency=dep_name):
                    self.assertIsInstance(dep_hex, str)
                    self.assertRegex(dep_hex, _SHA256_HEX_RE, f"{prov_path} dep {dep_name} invalid sha256")

                    if dep_name in HOST_BINARY_CONSTANTS:
                        const_name = HOST_BINARY_CONSTANTS[dep_name]
                        pinned_const = getattr(orch_mod, const_name)
                        self.assertEqual(
                            dep_hex,
                            _strip_sha256_prefix(pinned_const),
                            f"{prov_path} dep {dep_name} != orchestrator.{const_name}",
                        )
                    else:
                        candidates = [runner_dir / dep_name, TOOLS_DIR / dep_name]
                        existing = [c for c in candidates if c.is_file()]
                        self.assertTrue(
                            existing,
                            f"in-repo dependency {dep_name!r} from {prov_path} not found in {runner_dir} or {TOOLS_DIR}",
                        )
                        for dep_file in existing:
                            self.assertEqual(
                                _sha256_hex(dep_file),
                                dep_hex,
                                f"dependency disk sha256 mismatch for {dep_file} vs {prov_path}",
                            )

    def test_orchestrator_pinned_constants_parity_with_provenance_and_disk(self):
        manifests = self._load_all_provenance()

        wrapper_pins = {
            "bwrap-v1": (
                orch_mod.PROFILE_WRAPPER_SHA256,
                RUNNERS_DIR / "bwrap-v1" / "mandala-sandbox",
            ),
            "bwrap-landlock-v1": (
                orch_mod.PROFILE_WRAPPER_BWRAP_LANDLOCK_SHA256,
                RUNNERS_DIR / "bwrap-landlock-v1" / "mandala-sandbox-bwrap-landlock",
            ),
            "landlock-wm-v1": (
                orch_mod.PROFILE_WRAPPER_LANDLOCK_SHA256,
                RUNNERS_DIR / "landlock-wm-v1" / "mandala-sandbox-landlock",
            ),
            "firecracker-snap-v1": (
                orch_mod.PROFILE_WRAPPER_FC_SHA256,
                RUNNERS_DIR / "firecracker-snap-v1" / "mandala-sandbox-firecracker",
            ),
        }
        for profile_dir, (const_val, wrapper_path) in wrapper_pins.items():
            with self.subTest(profile=profile_dir):
                prov_data = manifests[profile_dir][1]
                const_hex = _strip_sha256_prefix(const_val)
                self.assertEqual(prov_data["sha256"], const_hex)
                self.assertEqual(_sha256_hex(wrapper_path), const_hex)

        # Firecracker helper / vsock proxy constants vs PROVENANCE.json and disk
        fc_deps = manifests["firecracker-snap-v1"][1]["dependencies"]
        fc_api_hex = _strip_sha256_prefix(orch_mod.PROFILE_FC_API_EXEC_SHA256)
        self.assertEqual(fc_deps["mandala-fc-api-exec.py"], fc_api_hex)
        self.assertEqual(
            _sha256_hex(RUNNERS_DIR / "firecracker-snap-v1" / "mandala-fc-api-exec.py"),
            fc_api_hex,
        )

        vsock_hex = _strip_sha256_prefix(orch_mod.PROFILE_VSOCK_EGRESS_PROXY_SHA256)
        self.assertEqual(fc_deps["mandala-vsock-egress-proxy.py"], vsock_hex)
        self.assertEqual(_sha256_hex(TOOLS_DIR / "mandala-vsock-egress-proxy.py"), vsock_hex)

        # Egress wrapper + sidecar + dialout worker constants vs tools/* on disk
        self.assertEqual(
            _sha256_hex(TOOLS_DIR / "mandala-sandbox-egress"),
            _strip_sha256_prefix(orch_mod.PROFILE_WRAPPER_EGRESS_SHA256),
        )
        self.assertEqual(
            set(orch_mod.PROFILE_EGRESS_SIDECAR_SHA256.keys()),
            {"mandala-egress-proxy.py", "mandala-fetch.py"},
        )
        for tool_name, pinned_digest in orch_mod.PROFILE_EGRESS_SIDECAR_SHA256.items():
            with self.subTest(tool=tool_name):
                self.assertEqual(
                    _sha256_hex(TOOLS_DIR / tool_name),
                    _strip_sha256_prefix(pinned_digest),
                )

        dialout_hex = _strip_sha256_prefix(orch_mod.PROFILE_DIALOUT_WORKER_SHA256)
        self.assertEqual(_sha256_hex(TOOLS_DIR / "mandala-dialout-worker.py"), dialout_hex)
        self.assertEqual(
            orch_mod.PROFILE_AUX_SERVICE_SHA256.get("mandala-dialout-worker.py"),
            orch_mod.PROFILE_DIALOUT_WORKER_SHA256,
        )

        # Reviewed baseline host binary sets include the primary pinned digest
        self.assertIn(orch_mod.PROFILE_BWRAP_SHA256, orch_mod.PROFILE_BWRAP_REVIEWED_SHA256S)
        self.assertIn(orch_mod.PROFILE_JQ_SHA256, orch_mod.PROFILE_JQ_REVIEWED_SHA256S)


if __name__ == "__main__":
    unittest.main(verbosity=2)
