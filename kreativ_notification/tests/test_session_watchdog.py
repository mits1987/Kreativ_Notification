"""Tests for the OpenWA session watchdog.

The pure helpers are what matter here: they decide which session gets
restarted. A wrong decision either leaves a dead channel dead, or restarts a
session that needed a human.
"""
import unittest
from datetime import datetime, timedelta, timezone

from kreativ_notification.notification.session_watchdog import (
    MIN_FAILED_AGE_SECONDS,
    parse_timestamp,
    plan_restarts,
    session_failed_at,
    sessions_from_payload,
)


class TestParseTimestamp(unittest.TestCase):
    def test_iso_with_zulu(self):
        parsed = parse_timestamp("2026-12-11T15:31:43.000Z")
        self.assertEqual(parsed.year, 2026)
        self.assertEqual(parsed.month, 12)
        self.assertEqual(parsed.day, 11)
        self.assertIsNotNone(parsed.tzinfo)

    def test_iso_with_offset(self):
        parsed = parse_timestamp("2026-12-11T20:01:43+05:30")
        self.assertIsNotNone(parsed)

    def test_naive_iso_gets_utc(self):
        parsed = parse_timestamp("2026-12-11T15:31:43")
        self.assertIsNotNone(parsed.tzinfo)

    def test_garbage_returns_none(self):
        self.assertIsNone(parse_timestamp("not a date"))
        self.assertIsNone(parse_timestamp(""))
        self.assertIsNone(parse_timestamp(None))


class TestSessionFailedAt(unittest.TestCase):
    def test_prefers_updated_at(self):
        session = {
            "updatedAt": "2026-12-11T15:31:43.000Z",
            "connectedAt": "2026-12-11T15:00:30.532Z",
        }
        self.assertEqual(session_failed_at(session).minute, 31)

    def test_falls_back_to_connected_at(self):
        session = {"connectedAt": "2026-12-11T15:00:30.532Z"}
        self.assertEqual(session_failed_at(session).minute, 0)

    def test_no_timestamp_is_none(self):
        self.assertIsNone(session_failed_at({}))


class TestPlanRestarts(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 12, 14, 0, 0, tzinfo=timezone.utc)

    def _failed(self, minutes_ago=60, sid="s1", name="kreativ316"):
        stamp = (self.now - timedelta(minutes=minutes_ago)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        )
        return {"id": sid, "name": name, "status": "failed", "updatedAt": stamp}

    def test_a_failed_session_is_restarted(self):
        plan = plan_restarts([self._failed()], now=self.now)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["name"], "kreativ316")
        self.assertEqual(plan[0]["reason"], "failed")

    def test_a_ready_session_is_left_alone(self):
        session = self._failed()
        session["status"] = "ready"
        self.assertEqual(plan_restarts([session], now=self.now), [])

    def test_qr_ready_is_never_touched(self):
        """A session waiting for a human to scan must never be looped on."""
        session = self._failed()
        session["status"] = "qr_ready"
        self.assertEqual(plan_restarts([session], now=self.now), [])

    def test_authenticating_is_left_alone(self):
        session = self._failed()
        session["status"] = "authenticating"
        self.assertEqual(plan_restarts([session], now=self.now), [])

    def test_stopped_is_left_alone(self):
        session = self._failed()
        session["status"] = "stopped"
        self.assertEqual(plan_restarts([session], now=self.now), [])

    def test_a_just_failed_session_is_skipped(self):
        """A start that is already in flight must not be restarted underneath."""
        session = self._failed(minutes_ago=0.5)
        plan = plan_restarts([session], now=self.now)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["reason"], "failed_too_recently")

    def test_the_age_threshold_is_the_documented_one(self):
        self.assertEqual(MIN_FAILED_AGE_SECONDS, 120)

    def test_a_session_just_over_the_threshold_is_restarted(self):
        session = self._failed(minutes_ago=3)
        plan = plan_restarts([session], now=self.now)
        self.assertEqual(plan[0]["reason"], "failed")

    def test_a_session_without_an_id_is_ignored(self):
        session = self._failed()
        session["id"] = ""
        self.assertEqual(plan_restarts([session], now=self.now), [])

    def test_non_dict_entries_are_ignored(self):
        self.assertEqual(plan_restarts(["nonsense", None, 42], now=self.now), [])

    def test_empty_list(self):
        self.assertEqual(plan_restarts([], now=self.now), [])

    def test_none(self):
        self.assertEqual(plan_restarts(None, now=self.now), [])

    def test_only_the_failed_one_is_selected(self):
        sessions = [
            self._failed(sid="s1", name="kreativ316"),
            {"id": "s2", "name": "kreativ216", "status": "ready",
             "updatedAt": "2026-12-12T14:00:00.000Z"},
            self._failed(sid="s3", name="other"),
        ]
        plan = plan_restarts(sessions, now=self.now)
        self.assertEqual({p["name"] for p in plan}, {"kreativ316", "other"})

    def test_a_failed_session_with_no_timestamp_is_still_planned(self):
        """No timestamp means we cannot prove it is fresh - err on restarting."""
        session = {"id": "s9", "name": "kreativ316", "status": "failed"}
        plan = plan_restarts([session], now=self.now)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["reason"], "failed")


class TestSessionsFromPayload(unittest.TestCase):
    def test_bare_list(self):
        sessions = [{"id": "a"}]
        self.assertEqual(sessions_from_payload(sessions), sessions)

    def test_sessions_key(self):
        self.assertEqual(sessions_from_payload({"sessions": [{"id": "a"}]}),
                         [{"id": "a"}])

    def test_data_key(self):
        self.assertEqual(sessions_from_payload({"data": [{"id": "a"}]}),
                         [{"id": "a"}])

    def test_unknown_shape(self):
        self.assertEqual(sessions_from_payload({"whatever": 1}), [])
        self.assertEqual(sessions_from_payload(None), [])
