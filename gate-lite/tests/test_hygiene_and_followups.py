"""Focused tests for post-Wave-C hygiene & follow-up contracts."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gate_lite import ctl
from gate_lite.homeostat import (
    actuation_armed,
    evaluate_homeostat,
    karma_actuation_armed,
)
from gate_lite.mcp_server import TOOLS


class TestHygieneAndFollowups(unittest.TestCase):
    def test_wm_actuation_split_contract(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(actuation_armed())
            self.assertFalse(karma_actuation_armed())
            with tempfile.TemporaryDirectory() as td:
                budget = evaluate_homeostat(lakshmi_dir=td)
                self.assertTrue(budget["wm_actuation_armed"])
                self.assertFalse(budget["wm_karma_actuation_armed"])

        with mock.patch.dict(os.environ, {"WM_ACTUATION": "0"}, clear=True):
            self.assertFalse(actuation_armed())
            self.assertFalse(karma_actuation_armed())

        with mock.patch.dict(os.environ, {"WM_ACTUATION": "1"}, clear=True):
            self.assertTrue(actuation_armed())
            self.assertTrue(karma_actuation_armed())

    def test_ebpf_tetragon_exposed_in_mcp_and_ctl(self) -> None:
        exec_tool = next(t for t in TOOLS if t["name"] == "mandala.exec")
        enum_vals = exec_tool["inputSchema"]["properties"]["read_set_observer"]["enum"]
        self.assertIn("ebpf-tetragon", enum_vals)

        # CLI help/parser accepts ebpf-tetragon (verify without executing an action)
        ctl_src = Path(ctl.__file__).read_text(encoding="utf-8")
        self.assertIn('"ebpf-tetragon"', ctl_src)

    def test_tradeoffs_doc_has_no_hardcoded_local_paths_or_dead_links(self) -> None:
        doc = Path(__file__).resolve().parents[1] / "docs" / "read_set_observers_tradeoffs.md"
        text = doc.read_text(encoding="utf-8")
        self.assertNotIn("file:///home/", text)
        self.assertNotIn("MANDALA_OS-wt-", text)
        self.assertIn("PASS** (cached RO only)", text)
        self.assertIn("kernel.yama.ptrace_scope=1", text)


if __name__ == "__main__":
    unittest.main()
