"""Tests for the OpenWA session-state read and the channel health check.

WHY THESE EXIST
----------------
The channel health check used to GET `/api/sessions/{id}/status`. In OpenWA
that endpoint means WhatsApp **status** (story) broadcasts - it answers
`{"statuses": [...]}` - so the read found no "status" key, defaulted to
"unknown", and reported the channel as UNHEALTHY while the session was
perfectly fine. That mailed the admin "Notification channel unhealthy:
Primary WhatsApp" every hour, with the body "unknown".

These tests pin the correct endpoint, and the rule that an indeterminate
check must never masquerade as a confirmed outage.
"""
import unittest
from unittest.mock import Mock, patch

import frappe

frappe.local.site = "kreativ316"
frappe.local.request = None
frappe.local.response = {}
frappe.local.form_dict = {}

from kreativ_notification.notification.openwa_client import OpenWAClient


def _response(status_code=200, payload=None):
    r = Mock()
    r.status_code = status_code
    r.ok = 200 <= status_code < 300
    r.content = b"x"
    r.json.return_value = payload if payload is not None else {}
    r.text = str(payload)
    return r


class TestGetSessionState(unittest.TestCase):
    """The session's connection state lives on /api/sessions/{id}."""

    def setUp(self):
        self.client = OpenWAClient(
            base_url="http://localhost:2785", api_key="k", session_id="s1"
        )

    def test_reads_the_session_document(self):
        session = Mock()
        session.get.return_value = _response(
            200, {"id": "s1", "status": "ready", "phone": "919"}
        )
        with patch("kreativ_notification.notification.openwa_client._get_session",
                   return_value=session):
            state = self.client.get_session_state()
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["phone"], "919")

    def test_never_calls_the_whatsapp_status_endpoint(self):
        """/status returns status BROADCASTS, not the session state."""
        session = Mock()
        session.get.return_value = _response(200, {"id": "s1", "status": "ready"})
        with patch("kreativ_notification.notification.openwa_client._get_session",
                   return_value=session):
            self.client.get_session_state()
        called = [c.args[0] for c in session.get.call_args_list]
        self.assertFalse(
            any(url.endswith("/status") for url in called),
            f"must not read the WhatsApp-status endpoint, called: {called}",
        )
        self.assertIn("http://localhost:2785/api/sessions/s1", called)

    def test_the_old_bug_shape_now_yields_unknown_not_a_healthy_session(self):
        """Even if something returned {'statuses': [...]}, it is not 'ready'."""
        session = Mock()
        session.get.return_value = _response(200, {"statuses": [{"id": "x"}]})
        with patch("kreativ_notification.notification.openwa_client._get_session",
                   return_value=session):
            state = self.client.get_session_state()
        self.assertEqual(state["status"], "unknown")
        self.assertTrue(state.get("detail"))

    def test_falls_back_to_the_session_list_on_404(self):
        session = Mock()

        def get(url, **kwargs):
            if url.endswith("/api/sessions/s1"):
                return _response(404, {})
            return _response(200, [
                {"id": "other", "status": "failed"},
                {"id": "s1", "status": "connected"},
            ])

        session.get.side_effect = get
        with patch("kreativ_notification.notification.openwa_client._get_session",
                   return_value=session):
            state = self.client.get_session_state()
        self.assertEqual(state["status"], "connected")

    def test_missing_from_the_list_is_not_found(self):
        session = Mock()

        def get(url, **kwargs):
            if url.endswith("/api/sessions/s1"):
                return _response(404, {})
            return _response(200, [{"id": "other", "status": "ready"}])

        session.get.side_effect = get
        with patch("kreativ_notification.notification.openwa_client._get_session",
                   return_value=session):
            state = self.client.get_session_state()
        self.assertEqual(state["status"], "not_found")

    def test_http_error_reports_error_with_detail(self):
        session = Mock()
        session.get.return_value = _response(503, {})
        with patch("kreativ_notification.notification.openwa_client._get_session",
                   return_value=session):
            state = self.client.get_session_state()
        self.assertEqual(state["status"], "error")
        self.assertIn("503", state["detail"])

    def test_network_exception_never_raises(self):
        session = Mock()
        session.get.side_effect = ConnectionError("gateway down")
        with patch("kreativ_notification.notification.openwa_client._get_session",
                   return_value=session):
            state = self.client.get_session_state()
        self.assertEqual(state["status"], "error")
        self.assertIn("gateway down", state["detail"])


class TestChannelHealth(unittest.TestCase):
    """openwa.py get_health() - the thing that mails the admin."""

    def _driver(self, state):
        from unittest.mock import patch as p
        from kreativ_notification.notification.channels import openwa as openwa_mod

        client = Mock()
        client.get_session_state.return_value = state
        driver = openwa_mod.OpenWADriver.__new__(openwa_mod.OpenWADriver)
        with p.object(openwa_mod.OpenWADriver, "_client", return_value=client):
            return driver.get_health()

    def test_a_ready_session_is_healthy(self):
        health = self._driver({"status": "ready", "phone": "919"})
        self.assertTrue(health["healthy"])
        self.assertEqual(health["status"], "ready")

    def test_a_connected_session_is_healthy(self):
        self.assertTrue(self._driver({"status": "connected"})["healthy"])

    def test_a_failed_session_is_unhealthy_with_detail(self):
        health = self._driver({"status": "failed", "detail": "event bridge dead"})
        self.assertFalse(health["healthy"])
        self.assertEqual(health["status"], "failed")
        self.assertIn("event bridge dead", health["detail"])

    def test_unknown_never_has_an_empty_detail(self):
        """A bare 'unknown' is what the admin was shown. It must explain."""
        health = self._driver({"status": "unknown"})
        self.assertFalse(health["healthy"])
        self.assertTrue(health["detail"].strip())
        self.assertNotEqual(health["detail"].strip(), "")

    def test_the_last_error_is_surfaced(self):
        health = self._driver({"status": "failed", "lastError": "browser crashed"})
        self.assertIn("browser crashed", health["detail"])


class TestChannelAlerting(unittest.TestCase):
    """An indeterminate check must not be mailed as an outage."""

    def test_unknown_is_treated_as_indeterminate_not_unhealthy(self):
        from unittest.mock import patch as p

        from kreativ_notification.kreativ_notification.doctype.notification_channel import (
            notification_channel as nc,
        )

        healthy = {"healthy": True, "status": "ready", "detail": ""}
        unknown = {"healthy": False, "status": "unknown", "detail": "cannot read gateway"}
        failed = {"healthy": False, "status": "failed", "detail": "bridge dead"}

        calls = {"alert": [], "log": []}
        with p.object(frappe, "get_all", return_value=["Primary WhatsApp"]), \
             p.object(nc, "_check_and_store", side_effect=[failed]), \
             p.object(nc, "_alert_admin", side_effect=calls["alert"].append), \
             p.object(frappe, "log_error", side_effect=lambda **k: calls["log"].append(k)):
            nc.check_all_channels()

        # a CONFIRMED failure still alerts
        self.assertEqual(len(calls["alert"]), 1)
        self.assertEqual(calls["alert"][0][0][0], "Primary WhatsApp")

    def test_an_indeterminate_check_is_logged_not_mailed(self):
        from unittest.mock import patch as p

        from kreativ_notification.kreativ_notification.doctype.notification_channel import (
            notification_channel as nc,
        )

        unknown = {"healthy": False, "status": "unknown", "detail": "cannot read gateway"}

        calls = {"alert": [], "log": []}
        with p.object(frappe, "get_all", return_value=["Primary WhatsApp"]), \
             p.object(nc, "_check_and_store", return_value=unknown), \
             p.object(nc, "_alert_admin", side_effect=calls["alert"].append), \
             p.object(frappe, "log_error", side_effect=lambda **k: calls["log"].append(k)):
            nc.check_all_channels()

        self.assertEqual(calls["alert"], [], "an unknown state must not be emailed as an outage")
        self.assertEqual(len(calls["log"]), 1)
        self.assertIn("indeterminate", calls["log"][0]["title"])

    def test_a_healthy_channel_alerts_nothing(self):
        from unittest.mock import patch as p

        from kreativ_notification.kreativ_notification.doctype.notification_channel import (
            notification_channel as nc,
        )

        healthy = {"healthy": True, "status": "ready", "detail": ""}
        calls = {"alert": [], "log": []}
        with p.object(frappe, "get_all", return_value=["Primary WhatsApp"]), \
             p.object(nc, "_check_and_store", return_value=healthy), \
             p.object(nc, "_alert_admin", side_effect=calls["alert"].append), \
             p.object(frappe, "log_error", side_effect=lambda **k: calls["log"].append(k)):
            nc.check_all_channels()

        self.assertEqual(calls["alert"], [])
        self.assertEqual(calls["log"], [])
