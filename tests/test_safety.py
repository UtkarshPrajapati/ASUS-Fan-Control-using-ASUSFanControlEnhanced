"""Safety regression tests for the fan controller.

Run from the repository root:

    python -m unittest discover -s tests -v

These tests never touch real hardware: every method that would launch
``AsusFanControl.exe`` is replaced with an in-process stub.
"""

import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Prevent main.py's early console-hide from hiding the test console.
sys.argv = ["main.py", "--no-tray"]

import main  # noqa: E402


CURVE = [[0, 70], [40, 70], [60, 100]]


def make_config(**overrides):
    cfg = main.DEFAULT_CONFIG.copy()
    cfg.update(
        {
            "min_speed": 70,
            "max_speed": 100,
            "profile": "curve",
            "curve": [list(point) for point in CURVE],
            "fan_heartbeat_seconds": 30,
            "enable_notifications": False,
            "tool_executable": str(
                REPO_ROOT / "runtime" / "bin" / "AsusFanControl.exe"
            ),
        }
    )
    cfg.update(overrides)
    return main._prepare_runtime_paths(cfg)


def make_controller(**overrides):
    logger = logging.getLogger("safety-test")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.setLevel(logging.CRITICAL)
    logger.propagate = False
    return main.FanController(make_config(**overrides), logger)


class FloorTests(unittest.TestCase):
    def test_custom_curve_holds_floor_then_ramps(self):
        controller = make_controller()
        self.assertEqual(controller.decide_fan_speed(10), 70)
        self.assertEqual(controller.decide_fan_speed(20), 70)
        self.assertEqual(controller.decide_fan_speed(50), 85)
        self.assertEqual(controller.decide_fan_speed(60), 100)

    def test_profiles_cannot_undercut_floor(self):
        for profile in ("silent", "balanced", "performance"):
            with self.subTest(profile=profile):
                controller = make_controller()
                self.assertTrue(controller.set_profile(profile))
                self.assertEqual(controller.decide_fan_speed(0), 70)
                self.assertEqual(controller.decide_fan_speed(20), 70)

    def test_set_fan_speed_clamps_low_requests(self):
        controller = make_controller()
        calls = []

        def fake_run(args):
            calls.append(args)
            return "New fan speeds: 70%"

        controller._run_command = fake_run
        controller.current_set_fan_percentage = None

        self.assertTrue(controller.set_fan_speed(5))
        self.assertEqual(calls[-1], ["--set-fan-speeds=70"])

        # A cached equal value is skipped unless explicitly forced.
        before = len(calls)
        controller.set_fan_speed(70)
        self.assertEqual(len(calls), before)

        controller.set_fan_speed(70, force=True)
        self.assertEqual(len(calls), before + 1)


class FakeClock:
    """A fake clock with deliberately different wall/monotonic bases.

    Mixing ``time.time()`` into the monotonic heartbeat timer then produces
    either a huge positive or a huge negative delta and fails the test.
    """

    def __init__(self, step=10.0):
        self.offset = 0.0
        self.step = step
        self.sleeps = 0
        self.on_sleep = None

    def time(self):
        return 1_700_000_000.0 + self.offset

    def monotonic(self):
        return 1_000.0 + self.offset

    def sleep(self, _seconds):
        self.offset += self.step
        self.sleeps += 1
        if self.on_sleep is not None:
            self.on_sleep(self.sleeps)


class HeartbeatTests(unittest.TestCase):
    def test_failed_forced_reapply_retries_on_next_loop(self):
        controller = make_controller()
        clock = FakeClock()
        set_times = []

        def fake_run(_args):
            # Only set commands reach here; readers are stubbed below.
            set_times.append(clock.monotonic())
            # Second call is the first forced heartbeat; fail it so the retry
            # path is exercised. Everything else succeeds.
            if len(set_times) == 2:
                return None
            return "New fan speeds: 70%"

        controller._run_command = fake_run
        controller.get_cpu_temp = lambda: 30
        controller.get_current_fan_speeds = lambda: "4000 4000 RPM"
        controller.adaptive_sleep = lambda _temp: 10

        def stop_after_eight(iterations):
            if iterations >= 8:
                controller.running = False

        clock.on_sleep = stop_after_eight

        with mock.patch.object(main, "time", clock):
            controller.run()

        # Initial set at t=0, forced heartbeat at t=30 (fails), retry at t=40.
        self.assertIn(1000.0, set_times)
        self.assertIn(1030.0, set_times)
        self.assertIn(1040.0, set_times)

        # After the retry succeeds, the next heartbeat is a full interval later
        # (t=70), not on every loop.
        self.assertNotIn(1050.0, set_times)
        self.assertIn(1070.0, set_times)


if __name__ == "__main__":
    unittest.main()
