"""When a bot run stops: never during the evening peak (Beijing 19:00-24:00, 11:00-16:00 UTC).

Runs last about 5 hours and hand over to the next one, so the hand-over time drifts by about an
hour a day. On 2026-12-06 it fell at 21:41 Beijing, mid-evening: the new run had forgotten every
list the groups were looking at, so their follow-ups found nothing to refer to.
"""
from __future__ import annotations

import datetime as dt
import re
import unittest
from pathlib import Path

from coop_night_picker import kook_bot

DAY = dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc)
PEAK = (11 * 3600, 16 * 3600)  # Beijing 19:00-24:00, in seconds after UTC midnight


def at(hour: int, minute: int = 0) -> float:
    return (DAY + dt.timedelta(hours=hour, minutes=minute)).timestamp()


def utc_seconds(ts: float) -> float:
    return ts % 86400.0


class PlanRuntimeTest(unittest.TestCase):
    def test_a_run_that_ends_outside_the_peak_keeps_its_length(self):
        self.assertEqual(kook_bot.plan_runtime(18000, at(16, 10)), 18000)
        self.assertEqual(kook_bot.plan_runtime(18000, at(12)), 18000)  # starts in it, ends at 17:00 UTC

    def test_a_run_that_would_stop_in_the_evening_stops_before_it(self):
        self.assertEqual(kook_bot.plan_runtime(18000, at(6)), 4 * 3600 + 55 * 60)  # until 10:55 UTC
        self.assertEqual(kook_bot.plan_runtime(18000, at(10, 40)), 15 * 60)  # 5 h 25 min to 16:05 is too long

    def test_a_run_that_starts_just_before_the_evening_runs_through_it(self):
        self.assertEqual(kook_bot.plan_runtime(18000, at(10, 56)), 5 * 3600 + 9 * 60)  # until 16:05 UTC
        self.assertEqual(kook_bot.plan_runtime(19000, at(10, 46)), 5 * 3600 + 19 * 60)

    def test_a_short_run_started_during_the_evening_lasts_until_it_is_over(self):
        self.assertEqual(kook_bot.plan_runtime(3600, at(12)), 4 * 3600 + 5 * 60)

    def test_non_positive_requests_are_left_alone(self):
        self.assertEqual(kook_bot.plan_runtime(0, at(12)), 0)

    def test_every_start_time_has_a_way_out(self):
        window = kook_bot.PEAK_STOP_AFTER_UTC - kook_bot.PEAK_STOP_BEFORE_UTC
        self.assertGreaterEqual(kook_bot.RUNTIME_MAX_SECONDS - kook_bot.RUNTIME_MIN_SECONDS, window)

    def test_a_month_of_hand_overs_never_stops_the_bot_in_the_evening(self):
        for offset_minutes in range(0, 24 * 60, 7):
            now = at(0) + offset_minutes * 60.0
            for _ in range(150):  # about a month of 5-hour runs
                runtime = kook_bot.plan_runtime(18000, now)
                stop = now + runtime
                self.assertFalse(
                    PEAK[0] <= utc_seconds(stop) < PEAK[1],
                    f"stops at {dt.datetime.fromtimestamp(stop, dt.timezone.utc):%H:%M} UTC",
                )
                self.assertLessEqual(runtime, max(18000, kook_bot.RUNTIME_MAX_SECONDS))
                self.assertGreaterEqual(runtime, kook_bot.RUNTIME_MIN_SECONDS)
                now = stop + 75.0  # the next run queues, then needs about a minute to start

    def test_the_job_timeout_leaves_room_for_the_longest_run(self):
        workflow = (Path(__file__).parents[1] / ".github" / "workflows" / "kook_bot.yml").read_text(encoding="utf-8")
        job = workflow.split("\n  kook-bot:", 1)[1].split("\n  guard:", 1)[0]
        minutes = int(re.search(r"timeout-minutes:\s*(\d+)", job).group(1))
        self.assertGreaterEqual(minutes * 60, kook_bot.RUNTIME_MAX_SECONDS + 10 * 60)


if __name__ == "__main__":
    unittest.main()
