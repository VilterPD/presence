from datetime import datetime
import unittest
from unittest.mock import Mock, patch

import watcher


def timestamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=watcher.MAPPING_TIME_ZONE).timestamp()


class ScheduleTests(unittest.TestCase):
    def test_daily_slots_and_daylight_saving(self):
        cases = [
            ("2026-11-26T00:44:59", "2026-11-26T00:45:00"),
            ("2026-11-26T00:45:00", "2026-11-26T12:45:00"),
            ("2026-11-26T12:45:00", "2026-11-27T00:45:00"),
            ("2026-03-29T00:45:00", "2026-03-29T12:45:00"),
            ("2026-10-25T00:45:00", "2026-10-25T12:45:00"),
        ]
        for current, expected in cases:
            with self.subTest(current=current):
                self.assertEqual(watcher.next_mapping_refresh(timestamp(current)), timestamp(expected))
        self.assertEqual(timestamp("2026-03-29T12:45:00") - timestamp("2026-03-29T00:45:00"), 11 * 3600)
        self.assertEqual(timestamp("2026-10-25T12:45:00") - timestamp("2026-10-25T00:45:00"), 13 * 3600)

    def test_startup_due_run_no_overlap_and_failback(self):
        clock = Mock(return_value=timestamp("2026-11-26T00:44:00"))
        with (
            patch.object(watcher.time, "time", clock),
            patch.object(watcher.subprocess, "run") as run,
            patch.object(watcher.subprocess, "Popen") as popen,
        ):
            popen.return_value.poll.return_value = None
            procs = watcher.ManagedProcs()
            procs.refresh_mapping_if_due({})
            popen.assert_not_called()
            procs.start_presence({"ROLE": "primary"})
            run.assert_called_once()
            popen.reset_mock()
            procs.refresh_mapping_if_due({})
            popen.assert_not_called()
            clock.return_value = timestamp("2026-11-26T00:45:03")
            procs.refresh_mapping_if_due({})
            procs.refresh_mapping_if_due({})
            popen.assert_called_once()
            clock.return_value = timestamp("2026-11-26T12:45:03")
            procs.refresh_mapping_if_due({})
            popen.assert_called_once()
            procs.mapping.poll.return_value = 0
            procs.refresh_mapping_if_due({})
            self.assertEqual(popen.call_count, 2)
            procs.mapping.poll.return_value = None
            procs.stop_all()
            clock.return_value = timestamp("2026-11-27T00:45:03")
            procs.refresh_mapping_if_due({})
            self.assertEqual(popen.call_count, 2)
            self.assertIsNone(procs.next_mapping_at)


if __name__ == "__main__":
    unittest.main()
