# Copyright (c) 2026, Kreativ Gravures
# License: MIT

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class NotificationChannel(Document):
    def validate(self):
        self._ensure_single_default()
        self._validate_quiet_hours()

    def _ensure_single_default(self):
        if not self.is_default:
            return
        others = frappe.get_all(
            "Notification Channel",
            filters={"is_default": 1, "name": ["!=", self.name]},
            pluck="name",
        )
        for name in others:
            frappe.db.set_value("Notification Channel", name, "is_default", 0)

    def _validate_quiet_hours(self):
        if bool(self.quiet_hours_start) != bool(self.quiet_hours_end):
            frappe.throw(_("Set both Quiet Hours Start and End, or neither."))


@frappe.whitelist()
def run_health_check(channel: str) -> dict:
    """Health-check one channel and persist the result (used by form button + cron)."""
    frappe.only_for(("System Manager", "WhatsApp Manager"))
    return _check_and_store(channel)


def _check_and_store(channel: str) -> dict:
    from kreativ_notification.notification.channels import get_driver

    try:
        driver = get_driver(channel)
        health = driver.get_health()
    except Exception as e:
        health = {"healthy": False, "status": "error", "detail": str(e)}

    frappe.db.set_value("Notification Channel", channel, {
        "health_status": health.get("status", "unknown"),
        "health_detail": (health.get("detail") or "")[:400],
        "last_health_check": now_datetime(),
    }, update_modified=False)
    frappe.db.commit()
    return health


def check_all_channels():
    """Cron: health-check every enabled channel; alert admin via a healthy
    fallback channel if one goes down."""
    channels = frappe.get_all("Notification Channel", filters={"enabled": 1}, pluck="name")
    unhealthy = []
    indeterminate = []
    for name in channels:
        health = _check_and_store(name)
        if health.get("healthy"):
            continue
        status = (health.get("status") or "").strip().lower()
        if status in ("unknown", ""):
            # We could not determine the state. That is NOT the same as
            # "down" - a check that cannot read the gateway must not be
            # reported to the admin as an outage, hour after hour. It is
            # logged instead, where it is visible but does not cry wolf.
            indeterminate.append((name, health))
        else:
            unhealthy.append((name, health))

    if unhealthy:
        _alert_admin(unhealthy)

    if indeterminate:
        frappe.log_error(
            title="Notification channel health indeterminate",
            message="\n".join(
                "- {0}: {1} {2}".format(
                    name, h.get("status"), h.get("detail", "")
                )
                for name, h in indeterminate
            ),
        )


def _alert_admin(unhealthy: list):
    """Email the admin about down channels — deliberately NOT via the
    broken channel itself."""
    lines = [f"- {name}: {h.get('status')} {h.get('detail', '')}".strip() for name, h in unhealthy]
    subject = "Notification channel unhealthy: " + ", ".join(n for n, _h in unhealthy)

    # Throttle: one alert per hour per set of down channels
    cache_key = "notif_channel_alert:" + ",".join(sorted(n for n, _h in unhealthy))
    if frappe.cache().get_value(cache_key):
        return

    try:
        from frappe.utils.user import get_system_managers
        recipients = get_system_managers(only_name=False)
        if not recipients:
            return
        frappe.sendmail(
            recipients=recipients,
            subject=subject,
            message="<br>".join(lines),
            delayed=False,
        )
    except Exception:
        frappe.log_error(title="Channel health alert failed",
                         message=frappe.get_traceback())
        return

    # Only start the throttle once the alert has actually been sent, so a
    # failed send is retried on the next tick instead of being swallowed
    # for an hour.
    frappe.cache().set_value(cache_key, 1, expires_in_sec=3600)


@frappe.whitelist()
def send_test_message(channel: str, recipient: str, text: str = None) -> dict:
    """Send a test through the full pipeline (dispatcher → driver)."""
    frappe.only_for(("System Manager", "WhatsApp Manager"))
    from kreativ_notification.notification.dispatcher import dispatch

    return dispatch(
        channel=channel,
        recipient=recipient,
        message_type="Test",
        text=text or _("Test message from kreativ_notification."),
        source_doctype="Notification Channel",
        source_docname=channel,
        priority="Urgent",  # bypass quiet hours
    )
