"""Qualified Agent Airlock v1 Landlock positive/negative errno controls.

Collected by ``unittest discover`` and by pytest. Live Landlock syscalls skip
when the kernel or a parent bwrap/Landlock domain refuses a nested ruleset.
Policy construction, secret scrubbing, ``--net=none`` argv, and
``continuity-receipt/0.5`` attestation checks always run.
"""
from __future__ import annotations

import errno
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite import landlock_airlock  # noqa: E402
from gate_lite.landlock_airlock import (  # noqa: E402
    AIRLOCK_PROFILE_IDS,
    LANDLOCK_ACCESS_FS_MAKE_REG,
    LANDLOCK_ACCESS_FS_READ_DIR,
    LANDLOCK_ACCESS_FS_READ_FILE,
    LANDLOCK_ACCESS_FS_REMOVE_FILE,
    LANDLOCK_ACCESS_FS_TRUNCATE,
    LANDLOCK_ACCESS_FS_WRITE_FILE,
    LANDLOCK_ACCESS_NET_BIND_TCP,
    LANDLOCK_ACCESS_NET_CONNECT_TCP,
    LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET,
    LANDLOCK_SCOPE_SIGNAL,
    RECEIPT_SPEC,
    AirlockError,
    AttestationSchemaError,
    LandlockUnavailable,
    build_airlock_invocation,
    build_landlock_policy,
    classify_confinement_errno,
    run_paired_landlock_controls,
    scrub_secret_env,
    validate_continuity_receipt_attestation,
)

_WRITE_BITS = (
    LANDLOCK_ACCESS_FS_WRITE_FILE
    | LANDLOCK_ACCESS_FS_TRUNCATE
    | LANDLOCK_ACCESS_FS_MAKE_REG
    | LANDLOCK_ACCESS_FS_REMOVE_FILE
)
_BWRAP_EVIDENCE = ROOT / "evidence/state-commitment-05-local-2026-09-28/bundle.json"


def _digest(fill: str = "ab") -> str:
    return "sha256:" + (fill * 64)[:64]


def _execution_bundle(*, sandbox_class: str, profile_id: str, **profile_overrides: object) -> dict:
    profile = {
        "profile_id": profile_id,
        "executable_digest": _digest("ab"),
        "invocation_digest": _digest("cd"),
    }
    profile.update(profile_overrides)
    return {
        "spec": RECEIPT_SPEC,
        "receipts": [
            {
                "spec": RECEIPT_SPEC,
                "type": "task.decision",
                "body": {"decision": "allow"},
            },
            {
                "spec": RECEIPT_SPEC,
                "type": "task.execution",
                "body": {
                    "sandbox_class": sandbox_class,
                    "runner_profile": profile,
                    "exit_code": 0,
                },
            },
        ],
    }


class ErrnoClassificationTests(unittest.TestCase):
    def test_linux_eacces_and_erofs_numbers(self):
        self.assertEqual(errno.EACCES, 13)
        self.assertEqual(errno.EROFS, 30)

    def test_explicit_eacces_and_erofs_are_kernel_blocks(self):
        for number, name in ((errno.EACCES, "EACCES"), (errno.EROFS, "EROFS")):
            with self.subTest(errno_name=name):
                for exit_code in (0, 1, number):
                    result = classify_confinement_errno(exit_code=exit_code, errno_value=number)
                    self.assertTrue(result.kernel_blocked)
                    self.assertEqual(result.errno, number)
                    self.assertEqual(result.errno_name, name)
                    self.assertEqual(result.reason, f"explicit-{name}")

    def test_generic_nonzero_exit_is_not_a_kernel_block(self):
        for exit_code in (1, 2, 13, 30, 126, 127, 255):
            with self.subTest(exit_code=exit_code):
                result = classify_confinement_errno(
                    exit_code=exit_code,
                    errno_value=None,
                    stderr="command failed",
                )
                self.assertFalse(result.kernel_blocked)
                self.assertIsNone(result.errno)
                self.assertEqual(result.reason, "generic-nonzero-exit")

    def test_exit_status_equal_to_errno_number_is_not_explicit(self):
        for exit_code in (errno.EACCES, errno.EROFS):
            result = classify_confinement_errno(exit_code=exit_code, stderr="Permission denied")
            self.assertFalse(result.kernel_blocked)
            self.assertEqual(result.reason, "generic-nonzero-exit")

    def test_strerror_text_without_errno_is_not_explicit(self):
        for text in ("Permission denied", "Read-only file system", "Operation not permitted"):
            result = classify_confinement_errno(exit_code=1, stderr=text)
            self.assertFalse(result.kernel_blocked, text)
            self.assertEqual(result.reason, "generic-nonzero-exit")

    def test_structured_stderr_errno_is_explicit(self):
        cases = (
            ("OSError: [Errno 13] Permission denied", errno.EACCES, "EACCES"),
            ("[Errno 30] Read-only file system", errno.EROFS, "EROFS"),
            ("landlock: errno=13", errno.EACCES, "EACCES"),
            ("errno: 30", errno.EROFS, "EROFS"),
            ("write failed: EROFS", errno.EROFS, "EROFS"),
            (b"EACCES\n", errno.EACCES, "EACCES"),
        )
        for stderr, number, name in cases:
            with self.subTest(stderr=stderr):
                result = classify_confinement_errno(exit_code=1, stderr=stderr)
                self.assertTrue(result.kernel_blocked)
                self.assertEqual(result.errno, number)
                self.assertEqual(result.errno_name, name)

    def test_other_errnos_are_not_kernel_blocks(self):
        for number in (
            errno.EPERM,
            errno.ENOENT,
            errno.EIO,
            errno.EAGAIN,
            errno.EXDEV,
            errno.ENOSYS,
            errno.EOPNOTSUPP,
        ):
            with self.subTest(errno_value=number):
                result = classify_confinement_errno(exit_code=1, errno_value=number)
                self.assertFalse(result.kernel_blocked)
                self.assertEqual(result.errno, number)
                self.assertEqual(result.reason, "non-blocking-errno")

    def test_conflicting_errno_evidence_is_not_a_kernel_block(self):
        result = classify_confinement_errno(
            exit_code=1,
            errno_value=errno.EACCES,
            stderr="EROFS",
        )
        self.assertFalse(result.kernel_blocked)
        self.assertEqual(result.reason, "conflicting-errno-evidence")
        both = classify_confinement_errno(exit_code=2, stderr="EACCES then EROFS")
        self.assertFalse(both.kernel_blocked)
        self.assertEqual(both.reason, "conflicting-errno-evidence")

    def test_success_without_errno_is_not_a_kernel_block(self):
        result = classify_confinement_errno(exit_code=0, errno_value=0, stderr="")
        self.assertFalse(result.kernel_blocked)
        self.assertEqual(result.reason, "success-without-errno")

    def test_classifier_rejects_non_integer_status(self):
        with self.assertRaises(AirlockError):
            classify_confinement_errno(exit_code=True)  # type: ignore[arg-type]
        with self.assertRaises(AirlockError):
            classify_confinement_errno(exit_code=1, errno_value=-1)


class PolicyBuilderTests(unittest.TestCase):
    def test_abi8_net_none_handles_tcp_and_scopes_without_grants(self):
        policy = build_landlock_policy(
            abi_version=8,
            read_only=["/workspace"],
            read_write=["/tmp/scratch"],
            net_none=True,
        )
        self.assertEqual(policy["schema"], "mandala.airlock.landlock_policy.v1")
        self.assertEqual(policy["abi_version"], 8)
        self.assertEqual(policy["net"], "none")
        self.assertEqual(policy["net_rules"], [])
        self.assertEqual(
            policy["handled_access_net"],
            LANDLOCK_ACCESS_NET_BIND_TCP | LANDLOCK_ACCESS_NET_CONNECT_TCP,
        )
        self.assertEqual(
            policy["scoped"],
            LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET | LANDLOCK_SCOPE_SIGNAL,
        )
        self.assertEqual(policy["ruleset_attr_size"], 24)
        self.assertTrue(policy["no_new_privs"])
        by_mode = {rule["mode"]: rule for rule in policy["rules"]}
        self.assertEqual(by_mode["ro"]["allowed_access_fs"] & _WRITE_BITS, 0)
        self.assertEqual(
            by_mode["ro"]["allowed_access_fs"],
            LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR,
        )
        rw_bits = by_mode["rw"]["allowed_access_fs"]
        self.assertEqual(
            rw_bits & (LANDLOCK_ACCESS_FS_WRITE_FILE | LANDLOCK_ACCESS_FS_MAKE_REG | LANDLOCK_ACCESS_FS_TRUNCATE),
            LANDLOCK_ACCESS_FS_WRITE_FILE | LANDLOCK_ACCESS_FS_MAKE_REG | LANDLOCK_ACCESS_FS_TRUNCATE,
        )
        self.assertEqual(rw_bits & ~policy["handled_access_fs"], 0)

    def test_abi_below_4_refuses_unenforced_net_none(self):
        with self.assertRaisesRegex(AirlockError, "ABI < 4"):
            build_landlock_policy(abi_version=3, read_only=["/workspace"], net_none=True)
        fs_only = build_landlock_policy(abi_version=3, read_only=["/workspace"], net_none=False)
        self.assertEqual(fs_only["handled_access_net"], 0)
        self.assertEqual(fs_only["scoped"], 0)
        self.assertEqual(fs_only["ruleset_attr_size"], 8)
        self.assertEqual(fs_only["net"], "unhandled")
        self.assertEqual(fs_only["rules"][0]["allowed_access_fs"] & LANDLOCK_ACCESS_FS_TRUNCATE, 0)

    def test_abi4_net_none_has_no_scoped_field(self):
        policy = build_landlock_policy(abi_version=4, read_only=["/var/task"], net_none=True)
        self.assertEqual(policy["ruleset_attr_size"], 16)
        self.assertEqual(policy["scoped"], 0)
        self.assertEqual(policy["net"], "none")
        self.assertEqual(policy["handled_access_fs"] & (1 << 15), 0)

    def test_policy_rejects_relative_duplicate_and_out_of_range_abi(self):
        with self.assertRaises(AirlockError):
            build_landlock_policy(abi_version=8, read_only=["workspace"])
        with self.assertRaises(AirlockError):
            build_landlock_policy(abi_version=8, read_only=["/tmp", "/tmp"])
        with self.assertRaises(AirlockError):
            build_landlock_policy(abi_version=0, net_none=False)
        with self.assertRaises(AirlockError):
            build_landlock_policy(abi_version=9, net_none=True)
        with self.assertRaises(AirlockError):
            build_landlock_policy(abi_version=True, net_none=True)  # type: ignore[arg-type]
        with self.assertRaises(AirlockError):
            build_landlock_policy(abi_version=8, read_only=["/tmp\x00"])


class SecretEnvScrubTests(unittest.TestCase):
    def test_secret_names_and_token_values_are_removed(self):
        source = {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "WM_SANDBOXED": "1",
            "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
            "NOTES": "hello",
            "TOKENIZER": "kept",
            "GH_TOKEN": "ghp_abcdefghij1234567890",
            "github_token": "also-secret",
            "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI",
            "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
            "AWS_SESSION_TOKEN": "session",
            "OPENAI_API_KEY": "sk-abcdefghij1234567890",
            "ANTHROPIC_API_KEY": "sk-ant-abcdefghij1234567890",
            "HF_TOKEN": "hf_abcdefghij1234567890",
            "CUSTOM_API_KEY": "not-a-prefix-but-named",
            "DB_PASSWORD": "hunter2",
            "SIGNING_SECRET": "s3cr3t",
            "DATABASE_URL": "postgres://app:hunter2@db.internal/app",
            "NOTES_URL": "https://user:pass@proxy.example:8080",
            "LEAKED": "ghp_zzzzzzzzzz1234567890",
            "PATH_TOKEN_SHAPED": "sk-abcdefghij1234567890",
        }
        snapshot = dict(source)
        cleaned = scrub_secret_env(source)
        self.assertEqual(source, snapshot)
        self.assertIsNot(cleaned, source)
        for kept in ("PATH", "LANG", "WM_SANDBOXED", "SSL_CERT_FILE", "NOTES", "TOKENIZER"):
            self.assertEqual(cleaned[kept], source[kept])
        self.assertNotIn("GH_TOKEN", cleaned)
        self.assertNotIn("github_token", cleaned)
        for key in (
            "AWS_SECRET_ACCESS_KEY",
            "AWS_ACCESS_KEY_ID",
            "AWS_SESSION_TOKEN",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "HF_TOKEN",
            "CUSTOM_API_KEY",
            "DB_PASSWORD",
            "SIGNING_SECRET",
            "DATABASE_URL",
            "NOTES_URL",
            "LEAKED",
            "PATH_TOKEN_SHAPED",
        ):
            self.assertNotIn(key, cleaned)
        blob = json.dumps(cleaned)
        for secret in (
            "ghp_abcdefghij1234567890",
            "wJalrXUtnFEMI",
            "AKIAIOSFODNN7EXAMPLE",
            "hunter2",
            "user:pass@",
        ):
            self.assertNotIn(secret, blob)

    def test_operational_token_value_is_dropped_and_none_env_is_empty(self):
        cleaned = scrub_secret_env({"PATH": "ghp_abcdefghij1234567890", "LANG": "C"})
        self.assertNotIn("PATH", cleaned)
        self.assertEqual(cleaned["LANG"], "C")
        self.assertEqual(scrub_secret_env(None), {})

    def test_non_string_env_fails_closed_without_echoing_the_value(self):
        with self.assertRaises(AirlockError) as raised:
            scrub_secret_env({"TOKEN": 1})  # type: ignore[dict-item]
        self.assertNotIn("1", str(raised.exception))


class NetNoneArgvTests(unittest.TestCase):
    def test_default_deny_places_one_net_none_argument(self):
        env = {
            "PATH": "/usr/bin",
            "GH_TOKEN": "ghp_abcdefghij1234567890",
            "LANG": "C",
        }
        for sandbox_class in ("landlock", "bwrap"):
            with self.subTest(sandbox_class=sandbox_class):
                invocation = build_airlock_invocation(
                    sandbox_class=sandbox_class,
                    program="/bin/tool",
                    args=["", "line1\nline2", "tab\tvalue"],
                    workspace="/workspace",
                    rw=False,
                    net=False,
                    env=env,
                )
                self.assertEqual(invocation.net, "none")
                self.assertEqual(invocation.argv.count("--net=none"), 1)
                self.assertNotIn("--share-net", invocation.argv)
                expected_args = ["", "line1\nline2", "tab\tvalue"]
                if sandbox_class == "bwrap":
                    self.assertEqual(invocation.argv[-4:], ("/bin/tool", *expected_args))
                else:
                    envelope = json.loads(invocation.argv[-1])
                    self.assertEqual(envelope["program"], "/bin/tool")
                    self.assertEqual(envelope["args"], expected_args)
                    self.assertFalse(envelope["net"])
                self.assertNotIn("GH_TOKEN", invocation.env)
                self.assertEqual(invocation.env["PATH"], "/usr/bin")
                rendered = json.dumps(invocation.argv)
                self.assertNotIn("ghp_abcdefghij1234567890", rendered)
                self.assertNotIn("GH_TOKEN", rendered)

    def test_landlock_envelope_net_matches_the_argument(self):
        denied = build_airlock_invocation(
            sandbox_class="landlock",
            program="tool",
            args=["--flag"],
            workspace="/workspace",
            rw=True,
            net=False,
        )
        self.assertEqual(denied.argv[0], "mandala-sandbox-landlock")
        self.assertEqual(denied.argv[1], "--net=none")
        envelope = json.loads(denied.argv[3])
        self.assertFalse(envelope["net"])
        self.assertEqual(envelope["args"], ["--flag"])
        self.assertTrue(envelope["rw"])
        self.assertEqual(envelope["schema"], "wm-sandbox-exec-v1")

        granted = build_airlock_invocation(
            sandbox_class="landlock",
            program="tool",
            workspace="/workspace",
            net=True,
        )
        self.assertNotIn("--net=none", granted.argv)
        self.assertEqual(granted.argv[1], "--net")
        self.assertTrue(json.loads(granted.argv[3])["net"])

    def test_bwrap_bind_mode_and_share_net(self):
        read_only = build_airlock_invocation(
            sandbox_class="bwrap",
            program="/bin/echo",
            args=["ok"],
            workspace="/workspace",
            rw=False,
            net=False,
        )
        self.assertEqual(
            read_only.argv[:8],
            ("bwrap", "--unshare-all", "--die-with-parent", "--net=none", "--ro-bind", "/workspace", "/workspace", "--"),
        )
        writable = build_airlock_invocation(
            sandbox_class="bwrap",
            program="/bin/echo",
            workspace="/workspace",
            rw=True,
            net=True,
        )
        self.assertIn("--bind", writable.argv)
        self.assertNotIn("--ro-bind", writable.argv)
        self.assertIn("--share-net", writable.argv)
        self.assertNotIn("--net=none", writable.argv)
        self.assertEqual(writable.argv[writable.argv.index("--") + 1 :], ("/bin/echo",))

    def test_argv_rejects_shell_unsafe_inputs(self):
        with self.assertRaises(AirlockError):
            build_airlock_invocation(sandbox_class="podman", program="tool", workspace="/workspace")
        with self.assertRaises(AirlockError):
            build_airlock_invocation(sandbox_class="landlock", program="tool\x00", workspace="/workspace")
        with self.assertRaises(AirlockError):
            build_airlock_invocation(
                sandbox_class="bwrap",
                program="tool",
                args=["ok\x00"],
                workspace="/workspace",
            )
        with self.assertRaises(AirlockError):
            build_airlock_invocation(sandbox_class="bwrap", program="tool", workspace="relative")


class AttestationSchemaTests(unittest.TestCase):
    def test_landlock_and_bwrap_profiles_pass(self):
        for sandbox_class, profile_id in (
            ("landlock", "urn:mandala:runner-profile:landlock-wm-v1"),
            ("landlock", "urn:mandala:runner-profile:landlock-wm-direct-v1"),
            ("bwrap", "urn:mandala:runner-profile:bwrap-v1"),
            ("bwrap", "urn:mandala:runner-profile:bwrap-egress-v1"),
        ):
            with self.subTest(profile_id=profile_id):
                attested = validate_continuity_receipt_attestation(
                    _execution_bundle(sandbox_class=sandbox_class, profile_id=profile_id)
                )
                self.assertEqual(attested["spec"], RECEIPT_SPEC)
                self.assertEqual(attested["sandbox_class"], sandbox_class)
                self.assertEqual(set(attested["runner_profile"]), {"profile_id", "executable_digest", "invocation_digest"})
                self.assertIn(profile_id, AIRLOCK_PROFILE_IDS[sandbox_class])

    def test_shipped_bwrap_evidence_bundle_matches_schema(self):
        bundle = json.loads(_BWRAP_EVIDENCE.read_text(encoding="utf-8"))
        attested = validate_continuity_receipt_attestation(bundle)
        self.assertEqual(attested["spec"], "continuity-receipt/0.5")
        self.assertEqual(attested["sandbox_class"], "bwrap")
        self.assertEqual(attested["runner_profile"]["profile_id"], "urn:mandala:runner-profile:bwrap-v1")
        self.assertTrue(attested["runner_profile"]["executable_digest"].startswith("sha256:"))
        self.assertTrue(attested["runner_profile"]["invocation_digest"].startswith("sha256:"))

    def test_schema_rejects_wrong_spec_class_and_profile_shape(self):
        valid = _execution_bundle(
            sandbox_class="landlock",
            profile_id="urn:mandala:runner-profile:landlock-wm-v1",
        )
        wrong_spec = json.loads(json.dumps(valid))
        wrong_spec["spec"] = "continuity-receipt/0.4"
        wrong_package_spec = json.loads(json.dumps(valid))
        wrong_package_spec["spec"] = "continuity-receipt/0.5.0"
        missing_profile = json.loads(json.dumps(valid))
        del missing_profile["receipts"][1]["body"]["runner_profile"]
        extra_key = json.loads(json.dumps(valid))
        extra_key["receipts"][1]["body"]["runner_profile"]["sandbox_class"] = "landlock"
        uppercase = json.loads(json.dumps(valid))
        uppercase["receipts"][1]["body"]["runner_profile"]["executable_digest"] = "sha256:" + ("AB" * 32)
        mismatched = _execution_bundle(
            sandbox_class="landlock",
            profile_id="urn:mandala:runner-profile:bwrap-v1",
        )
        other_class = _execution_bundle(
            sandbox_class="bwrap-landlock",
            profile_id="urn:mandala:runner-profile:bwrap-landlock-v1",
        )
        microvm = _execution_bundle(
            sandbox_class="microvm-fc",
            profile_id="urn:mandala:runner-profile:firecracker-snap-v1",
        )
        cases = (
            (wrong_spec, "spec"),
            (wrong_package_spec, "spec"),
            (missing_profile, "runner_profile"),
            (extra_key, "runner_profile"),
            (uppercase, "executable_digest"),
            (mismatched, "profile_id"),
            (other_class, "sandbox_class"),
            (microvm, "sandbox_class"),
            ({"spec": RECEIPT_SPEC, "receipts": []}, "receipts"),
        )
        for bundle, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(AttestationSchemaError) as raised:
                    validate_continuity_receipt_attestation(bundle)
                self.assertEqual(raised.exception.field, field)


class PairedLandlockControlTests(unittest.TestCase):
    def test_nested_landlock_refusal_is_unavailable_not_a_deny(self):
        """Setup failures skip the live pair. They are not a payload EACCES/EROFS deny."""
        for number in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES, errno.EINVAL):
            with self.subTest(errno_value=number):
                with self.assertRaises(LandlockUnavailable) as raised:
                    landlock_airlock._raise_if_restricted("landlock_restrict_self", number)
                self.assertEqual(raised.exception.errno, number)
        harness = classify_confinement_errno(
            exit_code=1,
            errno_value=None,
            stderr="landlock_restrict_self refused",
        )
        self.assertFalse(harness.kernel_blocked)
        self.assertEqual(harness.reason, "generic-nonzero-exit")

    def test_unconfined_pass_and_confined_deny(self):
        with tempfile.TemporaryDirectory(prefix="mandala-airlock-") as tmp:
            try:
                report = run_paired_landlock_controls(tmp)
            except LandlockUnavailable as exc:
                self.skipTest(f"live Landlock syscall unavailable: {exc}")

            self.assertTrue(report.unconfined.created)
            self.assertEqual(report.unconfined.exit_code, 0)
            unconfined = classify_confinement_errno(
                exit_code=report.unconfined.exit_code,
                errno_value=report.unconfined.errno,
                stderr=report.unconfined.stderr,
            )
            self.assertFalse(unconfined.kernel_blocked)
            self.assertEqual(unconfined.reason, "success-without-errno")

            self.assertFalse(report.confined.created)
            self.assertFalse((Path(tmp) / "confined-deny.txt").exists())
            self.assertIn(report.confined.errno, (errno.EACCES, errno.EROFS))
            # The child reports errno out of band and exits 0. Exit status alone
            # must not become the kernel-block signal.
            self.assertEqual(report.confined.exit_code, 0)
            by_exit_only = classify_confinement_errno(
                exit_code=report.confined.exit_code,
                errno_value=None,
                stderr="nonzero would still not be enough",
            )
            self.assertFalse(by_exit_only.kernel_blocked)
            confined = classify_confinement_errno(
                exit_code=report.confined.exit_code,
                errno_value=report.confined.errno,
                stderr=report.confined.stderr,
            )
            self.assertTrue(confined.kernel_blocked)
            self.assertIn(confined.errno_name, {"EACCES", "EROFS"})

            self.assertEqual(report.policy["net"], "none")
            self.assertEqual(report.policy["net_rules"], [])
            self.assertGreaterEqual(report.abi_version, 4)
            ro_rules = [rule for rule in report.policy["rules"] if rule["mode"] == "ro"]
            self.assertEqual(len(ro_rules), 1)
            self.assertEqual(ro_rules[0]["allowed_access_fs"] & _WRITE_BITS, 0)
            self.assertIn("--net=none", build_airlock_invocation(
                sandbox_class="landlock",
                program="/bin/true",
                workspace=str(Path(tmp)),
                net=False,
            ).argv)


if __name__ == "__main__":
    unittest.main()
