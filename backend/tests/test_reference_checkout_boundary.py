"""Delivery selectors must run without an upper-platform checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]

class CheckoutBoundaryTests(unittest.TestCase):
    def invoke(self, *selectors, non1=None):
        env = dict(os.environ)
        env.pop("NON1_SOURCE", None)
        if non1 is not None:
            env["NON1_SOURCE"] = non1
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/qualify_reference_faults.py"),
             "--list", "--output", "unused-list-output", *selectors],
            cwd=ROOT, env=env, text=True, capture_output=True, timeout=30,
        )

    def test_delivery_selectors_without_non1_checkout(self):
        result = self.invoke("--cases", "R07", "R13")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["selected_cases"], ["R07", "R13"])
        self.assertGreater(report["unique_tests"], 0)

    def test_joint_scenario_reports_required_checkout(self):
        result = self.invoke("--governance", "G05")
        self.assertEqual(result.returncode, 2)
        self.assertIn("G05 requires NON1_SOURCE", result.stderr)

    def test_joint_scenario_rejects_wrong_checkout(self):
        result = self.invoke("--governance", "G05", non1=str(ROOT / "scripts"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("does not contain the G05 joint tests", result.stderr)
