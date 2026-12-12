"""Restart an OpenWA session that has died.

WHY THIS EXISTS
---------------
OpenWA's own liveness watchdog deliberately does NOT reconnect a session whose
status is `failed`:

    "Liveness probe failed while the session awaits operator action; not
     reconnecting it - ..."   (session-liveness-watchdog.service.ts)

That is the right default - a session may be waiting for a QR scan or an
operator decision - but it means a failed session stays dead until a human
notices. On 2026-12-11 the kreativ316 session failed at 21:01 IST and every
employee punch confirmation was silently lost for the next 24 hours. The
kreativ216 session had been dead since 2026-12-08.

The saved credentials are kept, so a plain start is enough: no QR scan is
needed. This module does that start, and only that.

GUARD RAILS
-----------
  * only a session whose status is exactly `failed` is touched. `qr_ready`
    (needs a human to scan), `authenticating`, `ready` and `stopped` are left
    alone - so a session that genuinely needs a QR scan is never looped on.
  * a session that has been failed for less than `MIN_FAILED_AGE_SECONDS` is
    left alone, so a start that is already in flight is not restarted
    underneath itself.
  * the same session is not restarted more than once per `COOLDOWN_SECONDS`,
    so a session that cannot be revived does not become a restart loop.
  * the API key comes from OpenWA Settings through the shared helper, and is
    never printed.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import frappe

# A session that just failed may still be finishing its own teardown.
MIN_FAILED_AGE_SECONDS = 120
# Do not restart the same session more than once per hour.
COOLDOWN_SECONDS = 3600
# The only status we are allowed to act on.
RESTARTABLE_STATUS = "failed"

_CACHE_PREFIX = "openwa_session_restarted:"


# ---------------------------------------------------------------------------
# Pure helpers - no Frappe, no HTTP, so they can be unit tested
# ---------------------------------------------------------------------------

def parse_timestamp(value) -> datetime | None:
    """Parse the timestamps OpenWA returns, in either shape."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def session_failed_at(session: dict) -> datetime | None:
    """When did this session last change? That is when it went to `failed`."""
    for key in ("updatedAt", "connectedAt", "lastActiveAt"):
        parsed = parse_timestamp(session.get(key))
        if parsed:
            return parsed
    return None


def plan_restarts(sessions, now=None, min_age_seconds=MIN_FAILED_AGE_SECONDS):
    """Which sessions should be restarted?

    Returns a list of dicts: {id, name, status, age_seconds, reason}.
    """
    now = now or datetime.now(timezone.utc)
    plan = []
    for session in sessions or []:
        if not isinstance(session, dict):
            continue
        status = (session.get("status") or "").strip().lower()
        if status != RESTARTABLE_STATUS:
            continue
        sid = session.get("id")
        if not sid:
            continue

        failed_at = session_failed_at(session)
        age = None
        reason = "failed"
        if failed_at:
            age = (now - failed_at).total_seconds()
            if age < min_age_seconds:
                plan.append({
                    "id": sid,
                    "name": session.get("name") or sid,
                    "status": status,
                    "age_seconds": age,
                    "reason": "failed_too_recently",
                })
                continue
            reason = "failed"

        plan.append({
            "id": sid,
            "name": session.get("name") or sid,
            "status": status,
            "age_seconds": age,
            "reason": reason,
        })
    return plan


def sessions_from_payload(payload):
    """OpenWA returns either a bare list or {sessions: [...]}."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("sessions", "data", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


# ---------------------------------------------------------------------------
# The scheduled job
# ---------------------------------------------------------------------------

def restart_failed_sessions():
    """Scheduled job: bring any `failed` OpenWA session back up.

    Runs every 10 minutes. Returns a summary dict (also written to the log).
    """
    from kreativ_notification.notification.openwa_client import get_openwa_config

    base_url, api_key, _session_id = get_openwa_config()
    if not base_url or not api_key:
        return {"status": "skipped", "reason": "OpenWA not configured"}

    import requests

    try:
        response = requests.get(
            f"{base_url}/api/sessions",
            headers={"X-API-Key": api_key},
            timeout=20,
        )
        if response.status_code != 200:
            return {"status": "error", "reason": f"HTTP {response.status_code}"}
        payload = response.json()
    except Exception as exc:
        return {"status": "error", "reason": str(exc)}

    sessions = sessions_from_payload(payload)
    plan = plan_restarts(sessions)
    restarted, skipped, failed = [], [], []

    for item in plan:
        sid = item["id"]
        name = item["name"]

        if item["reason"] == "failed_too_recently":
            skipped.append({"name": name, "reason": "failed_too_recently"})
            continue

        # Cooldown: one restart attempt per session per hour.
        cache_key = f"{_CACHE_PREFIX}{sid}"
        if frappe.cache().get_value(cache_key):
            skipped.append({"name": name, "reason": "restarted_recently"})
            continue

        try:
            result = requests.post(
                f"{base_url}/api/sessions/{sid}/start",
                headers={"X-API-Key": api_key, "Content-Type": "application/json"},
                json={},
                timeout=120,
            )
        except Exception as exc:
            failed.append({"name": name, "reason": str(exc)})
            continue

        if result.status_code in (200, 201):
            frappe.cache().set_value(cache_key, True, expires_in_sec=COOLDOWN_SECONDS)
            try:
                new_status = (result.json() or {}).get("status")
            except (ValueError, AttributeError):
                new_status = None
            restarted.append({"name": name, "new_status": new_status})
            frappe.logger().info(
                f"OpenWA session {name} was failed - restarted it (new status: {new_status})"
            )
        else:
            failed.append({"name": name, "reason": f"HTTP {result.status_code}"})

    # Keep the OpenWA Settings field honest: it is what the console shows.
    try:
        own = next(
            (s for s in sessions if s.get("id") == _session_id),
            None,
        )
        if own:
            frappe.db.set_value("OpenWA Settings", "OpenWA Settings", {
                "session_status": own.get("status") or "",
                "session_phone": own.get("phone") or "",
                "session_pushname": own.get("pushname") or own.get("pushName") or "",
            }, update_modified=False)
            frappe.db.commit()
    except Exception:
        pass

    summary = {
        "status": "ok",
        "sessions": len(sessions),
        "restarted": restarted,
        "skipped": skipped,
        "failed": failed,
    }
    if restarted or failed:
        frappe.logger().info(
            "OpenWA session watchdog: "
            + json.dumps(summary, default=str)
        )
    return summary
