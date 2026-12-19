"""Offline tests of the same-turn agent-loop entrypoint's inventory checks."""

import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ENTRY = Path(__file__).resolve().parents[1] / "tests_integration" / "test_same_turn_agent_loop.py"
METHOD = "test_A2_loop_off_mid_turn"


def load_entrypoint():
    spec = importlib.util.spec_from_file_location("same_turn_agent_loop", ENTRY)
    assert spec is not None and spec.loader is not None
    suite = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(suite)
    return suite


class InventoryProbes:
    """Record probe identities without starting a host or asserting on synthetic wire data."""

    validation_seconds = 0.0

    def __init__(self):
        self.timings = {}

    def probe(self, scenario, fmt):
        self.timings[scenario, fmt] = (0.0, 0.0)
        return {}


class AgentLoopInventoryTests(unittest.TestCase):
    def run_entrypoint(self, *, omit_alias=None, omit_format=None, explore=None):
        suite = load_entrypoint()
        omitted = f"edit:{omit_alias}" if omit_alias else None
        scenarios = {name: action for name, action in suite.SCENARIOS.items() if name != omitted}
        required = suite.REQUIRED.copy()
        required[METHOD] = tuple(name for name in required[METHOD] if name != omitted)
        formats = tuple(fmt for fmt in suite.harness.FORMATS if fmt != omit_format)
        argv = [str(ENTRY), "--source", "unused", "--revision", "0" * 40, "--dispatch", "dispatch"]
        if explore:
            argv += ["--explore", explore]

        original_each_format = suite.SameTurnAgentLoop.each_format

        def record_each_format(test, scenario, _check):
            # Simulate the same deletion from the edit loop, while keeping the real
            # format iteration, subtest accounting, and run_suite inventory checks.
            if scenario != omitted:
                original_each_format(test, scenario, lambda _observed: None)

        probes = InventoryProbes()
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", argv),
            patch.object(suite, "SCENARIOS", scenarios),
            patch.object(suite, "REQUIRED", required),
            patch.object(suite.harness, "FORMATS", formats),
            patch.object(suite.SameTurnAgentLoop, "each_format", record_each_format),
            patch.object(suite.harness, "ProbeRunner", return_value=probes) as runner,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            status = suite.main()
        return status, stdout.getvalue(), stderr.getvalue(), runner, probes.timings.keys()

    def test_intact_inventory_passes(self):
        status, stdout, stderr, runner, probes = self.run_entrypoint()
        self.assertEqual(status, 0, stderr)
        runner.assert_called_once()
        self.assertIn("probes=30/30", stdout)
        self.assertEqual(
            {case for case in probes if case[0] in {"edit:off", "edit:clear"}},
            {(f"edit:{alias}", fmt) for alias in ("off", "clear") for fmt in ("body", "headers")},
        )

    def test_coordinated_alias_removal_is_rejected_before_runner_setup(self):
        for alias in ("off", "clear"):
            with self.subTest(alias=alias):
                status, stdout, stderr, runner, probes = self.run_entrypoint(omit_alias=alias)
                self.assertEqual(status, 1, stdout)
                for fmt in ("body", "headers"):
                    self.assertIn(repr((f"edit:{alias}", fmt)), stderr)
                runner.assert_not_called()
                self.assertFalse(probes)

    def test_either_missing_format_is_rejected_before_runner_setup(self):
        for fmt in ("body", "headers"):
            with self.subTest(fmt=fmt):
                status, stdout, stderr, runner, probes = self.run_entrypoint(omit_format=fmt)
                self.assertEqual(status, 1, stdout)
                for alias in ("off", "clear"):
                    self.assertIn(repr((f"edit:{alias}", fmt)), stderr)
                runner.assert_not_called()
                self.assertFalse(probes)

    def test_exploration_does_not_require_both_reset_aliases(self):
        for alias in ("off", "clear"):
            with self.subTest(alias=alias):
                status, stdout, stderr, runner, probes = self.run_entrypoint(omit_alias=alias, explore="body")
                self.assertEqual(status, 0, stderr)
                self.assertIn("Exploratory only", stdout)
                runner.assert_called_once()
                self.assertEqual(probes, {("hyai-model-other-provider", "body")})
