"""Smoke tests for zero-ptrace read-set observer prototypes."""
from __future__ import annotations

import os
import platform
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.read_set_observers_proto import (  # noqa: E402
    FanotifyDfidObserver,
    build_openat_unotify_bpf,
    install_seccomp_unotify,
    name_to_handle_bytes,
    probe_fanotify_capabilities,
    serve_seccomp_unotify,
)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux-only syscall prototypes")
class TestReadSetObserversProto(unittest.TestCase):
    def test_fanotify_probe_and_dfid_observer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-fanotify-test-") as td:
            ws = Path(td)
            sub = ws / "sub"
            sub.mkdir()
            f_top = ws / "top.txt"
            f_sub = sub / "nested.txt"
            f_top.write_text("top\n", encoding="utf-8")
            f_sub.write_text("nested\n", encoding="utf-8")

            caps = probe_fanotify_capabilities(sample_dir=ws)
            self.assertEqual(caps["observer"], "fanotify")
            self.assertIn("FAN_REPORT_DFID_NAME", caps["probes"])
            self.assertIsNotNone(name_to_handle_bytes(ws))

            if not caps["probes"]["FAN_REPORT_DFID_NAME"]["permitted"]:
                self.skipTest("FAN_REPORT_DFID_NAME not permitted on this host")

            obs = FanotifyDfidObserver(ws, walk_subdirs=True)
            try:
                self.assertGreaterEqual(obs.marked_dirs, 2)
                self.assertEqual(f_top.read_text(encoding="utf-8"), "top\n")
                self.assertEqual(f_sub.read_text(encoding="utf-8"), "nested\n")
                time.sleep(0.005)
                events = obs.drain_events()
                rels = {e["relpath"] for e in events}
                self.assertIn("top.txt", rels)
                self.assertIn(os.path.join("sub", "nested.txt"), rels)
            finally:
                obs.close()

    @unittest.skipUnless(platform.machine() in ("x86_64", "AMD64"), "x86_64 cBPF filter")
    def test_seccomp_unotify_continue_and_addfd(self) -> None:
        bpf = build_openat_unotify_bpf(trap_openat2=True)
        self.assertGreater(len(bpf), 0)
        self.assertEqual(len(bpf) % 8, 0)

        with tempfile.TemporaryDirectory(prefix="mandala-seccomp-test-") as td:
            ws = Path(td)
            target = ws / "hello.txt"
            target.write_text("HELLO-SECCOMP\n", encoding="utf-8")

            for mode in ("continue", "addfd"):
                with self.subTest(mode=mode):
                    s_parent, s_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                    pid = os.fork()
                    if pid == 0:
                        s_parent.close()
                        try:
                            lfd = install_seccomp_unotify(bpf)
                            s_child.sendmsg(
                                [b"OK"],
                                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", lfd))],
                            )
                            os.close(lfd)
                            s_child.recv(16)
                            # Trigger openat on a /workspace-prefixed path or direct path
                            with open(target, "r", encoding="utf-8") as fh:
                                data = fh.read().strip()
                            os._exit(0 if data == "HELLO-SECCOMP" else 2)
                        except Exception:
                            os._exit(3)
                        finally:
                            s_child.close()

                    s_child.close()
                    _msg, anc, _fl, _ad = s_parent.recvmsg(
                        64, socket.CMSG_SPACE(struct.calcsize("i"))
                    )
                    lfd = struct.unpack("i", anc[0][2][:4])[0]
                    res_box: dict[str, object] = {}
                    t = threading.Thread(
                        target=lambda: res_box.update(
                            serve_seccomp_unotify(
                                lfd,
                                mode=mode,
                                host_workspace=ws,
                                mount_prefix=str(ws),
                            )
                        ),
                        daemon=True,
                    )
                    t.start()
                    s_parent.send(b"GO")
                    s_parent.close()
                    _, status = os.waitpid(pid, 0)
                    t.join(timeout=5.0)
                    os.close(lfd)

                    self.assertEqual(os.waitstatus_to_exitcode(status), 0)
                    observed_paths = [e["path"] for e in res_box.get("observed", [])]  # type: ignore[union-attr]
                    self.assertIn(str(target), observed_paths)
                    if mode == "addfd":
                        self.assertGreaterEqual(res_box.get("addfd_count", 0), 1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
