"""The dashboard starts slow-track capture without extra command-line flags."""

import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import fund_market_replay
import realtime_dashboard as dashboard


class DashboardCaptureStartupTests(unittest.TestCase):
    def start_scheduler(self):
        scheduler = object.__new__(dashboard.ScreeningScheduler)
        scheduler._loop = Mock()
        scheduler._initial_run = Mock()
        scheduler.fast_track = Mock()
        with patch.object(dashboard.threading, "Thread"):
            scheduler.start()

    def test_default_capture_directory_is_enabled(self):
        with patch.dict(os.environ):
            os.environ.pop(fund_market_replay.CAPTURE_DIR_ENV, None)
            self.start_scheduler()
            self.assertEqual(
                os.environ[fund_market_replay.CAPTURE_DIR_ENV],
                str(fund_market_replay.DEFAULT_CAPTURE_DIR),
            )

    def test_explicit_capture_directory_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {fund_market_replay.CAPTURE_DIR_ENV: directory}):
                self.start_scheduler()
                self.assertEqual(os.environ[fund_market_replay.CAPTURE_DIR_ENV], directory)

    def test_blank_capture_directory_uses_default(self):
        with patch.dict(os.environ, {fund_market_replay.CAPTURE_DIR_ENV: " "}):
            self.start_scheduler()
            self.assertEqual(
                os.environ[fund_market_replay.CAPTURE_DIR_ENV],
                str(fund_market_replay.DEFAULT_CAPTURE_DIR),
            )


if __name__ == "__main__":
    unittest.main()
