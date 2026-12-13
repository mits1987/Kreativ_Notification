# -*- coding: utf-8 -*-
# Copyright (c) 2026, Kreativ Gravures and contributors
# For license information, please see license.txt

"""Canonical OpenWA Client with Circuit Breaker."""

import frappe
from frappe import _
from frappe.utils import now_datetime
import requests
import base64
from typing import Any, Dict, List

# ---------------------------------------------------------------------------
# Connection Pool — shared requests.Session with HTTPAdapter
# ---------------------------------------------------------------------------

# Module-level session with connection pooling
_requests_session = None


def _get_session() -> requests.Session:
    """Get or create a pooled requests session."""
    global _requests_session
    if _requests_session is None:
        _requests_session = requests.Session()
        # Configure connection pooling via HTTPAdapter
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=10,
            pool_maxsize=20,
            max_retries=0,  # We handle retries at application level
            pool_block=False,
        )
        _requests_session.mount("http://", adapter)
        _requests_session.mount("https://", adapter)
    return _requests_session


# ---------------------------------------------------------------------------
# Circuit Breaker — single source of truth
# ---------------------------------------------------------------------------

CIRCUIT_BREAKER_THRESHOLD = 3


def _breaker_key(suffix: str) -> str:
    """Per-site cache key so sites don't share breaker state."""
    site = frappe.local.site or "default"
    return f"openwa:{suffix}:{site}"


def check_circuit_breaker() -> None:
    """Fail-fast if OpenWA has been failing consecutively >= threshold."""
    streak = int(frappe.cache().get_value(_breaker_key("streak")) or 0)
    if streak >= CIRCUIT_BREAKER_THRESHOLD:
        frappe.throw(
            _("WhatsApp service is temporarily unavailable (circuit breaker open). "
              "Please try again later. If the issue persists, check OpenWA health.")
        )


def increment_circuit_breaker() -> int:
    streak = _get_failure_streak() + 1
    frappe.cache().set_value(_breaker_key("streak"), streak, expires_in_sec=86400)
    if streak == CIRCUIT_BREAKER_THRESHOLD:
        frappe.cache().set_value(
            _breaker_key("tripped"), str(now_datetime()), expires_in_sec=86400)
    return streak


def reset_circuit_breaker() -> None:
    frappe.cache().delete_value(_breaker_key("streak"))
    frappe.cache().delete_value(_breaker_key("tripped"))
    frappe.cache().delete_value(_breaker_key("probe"))


def _get_failure_streak() -> int:
    return int(frappe.cache().get_value(_breaker_key("streak")) or 0)


# ---------------------------------------------------------------------------
# OpenWA Config — shared helper
# ---------------------------------------------------------------------------

def get_openwa_config() -> tuple[str, str, str]:
    """Return (base_url, api_key, session_id) — any may be blank."""
    try:
        settings = frappe.get_cached_doc("OpenWA Settings")
        base_url = (settings.get("base_url") or "").strip().rstrip("/")
        api_key = settings.get_password("api_key", raise_exception=False) or ""
        session_id = (settings.get("session_id") or "default").strip()
        return base_url, api_key, session_id
    except frappe.DoesNotExistError:
        return "", "", ""


def _get_openwa_client() -> "OpenWAClient":
    """Create an OpenWAClient with settings from OpenWA Settings."""
    return OpenWAClient()


# ---------------------------------------------------------------------------
# OpenWAClient — single code path for all OpenWA HTTP calls
# ---------------------------------------------------------------------------

class OpenWAClient:
    """Consolidated OpenWA gateway client.

    Usage::

        client = OpenWAClient()
        result = client.send_text(chat_id, text="Hello")
        result = client.send_document(chat_id, pdf_b64, "invoice.pdf")

    """

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 session_id: str | None = None):
        """Explicit args win; anything blank falls back to OpenWA Settings.

        Supports every historical call style:
            OpenWAClient()                          # settings-driven (legacy)
            OpenWAClient(base_url, api_key)         # api.py style
            OpenWAClient(base_url, api_key, sid)    # per-channel (driver)
        """
        cfg_url, cfg_key, cfg_session = get_openwa_config()
        url = base_url or cfg_url
        self.base_url = url.rstrip("/") if url else ""
        self.api_key = api_key or cfg_key
        self.session_id = session_id or cfg_session or "default"

    def _ensure_configured(self) -> None:
        if not self.base_url:
            frappe.throw(_("OpenWA Base URL is not configured."))
        if not self.api_key:
            frappe.throw(_("OpenWA API Key is not configured."))

    @staticmethod
    def _classify_error(error: str) -> dict:
        """Classify an error message to detect permanent vs transient failures.

        Returns dict with keys: success (bool), error (str), permanent (bool).
        """
        error_lower = error.lower()
        # Permanent: contact not on WhatsApp (OpenWA "No LID for user" -> HTTP 500)
        if "no lid for user" in error_lower:
            return {"success": False, "error": error, "permanent": True}

        # Transient: gateway down, timeout, 5xx server errors, 409 session not ready
        if any(keyword in error_lower for keyword in [
            "cannot connect", "connection", "timeout", "timed out",
            "http 500", "http 502", "http 503", "http 504",
            "http 409", "session is not connected", "client is not ready",
        ]):
            return {"success": False, "error": error, "permanent": False}

        # Permanent: invalid number, not registered, auth failure, not found
        if any(keyword in error_lower for keyword in [
            "invalid number", "not registered", "not on whatsapp",
            "http 400", "http 401", "http 404",
            "unauthorized", "auth", "permission",
        ]):
            return {"success": False, "error": error, "permanent": True}

        # Unknown: treat as transient (safer to retry)
        return {"success": False, "error": error, "permanent": False}

    def _post(self, endpoint: str, payload: dict, timeout: int = 30) -> dict[str, Any]:
        self._ensure_configured()
        url = "{0}/api/sessions/{1}/messages/{2}".format(
            self.base_url, self.session_id, endpoint,
        )
        headers = {"X-API-Key": self.api_key}
        session = _get_session()
        try:
            r = session.post(url, json=payload, headers=headers, timeout=timeout)
            if r.ok:
                return {"success": True, "data": r.json() if r.content else {}, "permanent": False}
            _log_error("OpenWA HTTP {0}".format(r.status_code),
                       "URL: {0}\nStatus: {1}\nResponse: {2}".format(url, r.status_code, r.text[:500]))
            return self._classify_error("HTTP {0}: {1}".format(r.status_code, r.text[:200]))
        except requests.exceptions.ConnectionError:
            return self._classify_error("Cannot connect to OpenWA at {0}. Is it running?".format(self.base_url))
        except requests.exceptions.Timeout:
            return self._classify_error("OpenWA timed out after {0}s".format(timeout))
        except Exception as e:
            _log_error("OpenWA exception", frappe.get_traceback())
            return self._classify_error("Unexpected error — check Error Log: {0}".format(e))

    # ------------------------------------------------------------------
    # LID Resolution — pre-resolve @c.us → @lid before sending
    # ------------------------------------------------------------------

    def _resolve_chat_id(self, chat_id: str) -> str:
        """Resolve @c.us to @lid if WhatsApp has migrated the contact.

        Some contacts require @lid format instead of @c.us.
        We bypass this by calling /contacts/check/{phone}
        which returns the correct @lid format.
        """
        if not chat_id or not chat_id.endswith("@c.us"):
            return chat_id

        phone = chat_id.split("@")[0]
        cache_key = "openwa_lid:{}:{}".format(frappe.local.site, phone)

        cached = frappe.cache().get_value(cache_key)
        if cached is not None:
            return cached if cached else chat_id

        try:
            url = "{}/api/sessions/{}/contacts/check/{}".format(
                self.base_url, self.session_id, phone
            )
            r = _get_session().get(url, headers={"X-API-Key": self.api_key}, timeout=10)
            if r.ok:
                data = r.json()
                lid = data.get("whatsappId", "")
                if lid and lid.endswith("@lid"):
                    frappe.cache().set_value(cache_key, lid, expires_in_sec=86400)
                    return lid
        except Exception:
            pass

        frappe.cache().set_value(cache_key, "", expires_in_sec=3600)
        return chat_id

    def send_text(self, chat_id: str, text: str) -> dict:
        resolved = self._resolve_chat_id(chat_id)
        return self._post("send-text", {"chatId": resolved, "text": text})

    def send_document(self, chat_id: str, base64_data: str, filename: str,
                      mimetype: str = "application/pdf", caption: str = "") -> dict:
        resolved = self._resolve_chat_id(chat_id)
        return self._post("send-document", {
            "chatId": resolved,
            "base64": base64_data,
            "mimetype": mimetype,
            "filename": filename,
            "caption": caption,
        })

    def send_image(self, chat_id: str, base64_data: str, filename: str, caption: str = "") -> dict:
        resolved = self._resolve_chat_id(chat_id)
        return self._post("send-image", {
            "chatId": resolved,
            "base64": base64_data,
            "mimetype": "image/jpeg",
            "filename": filename,
            "caption": caption,
        })

    def get_contacts(self, limit: int = 200) -> list:
        self._ensure_configured()
        url = "{0}/api/sessions/{1}/contacts?limit={2}".format(self.base_url, self.session_id, limit)
        session = _get_session()
        try:
            r = session.get(url, headers={"X-API-Key": self.api_key}, timeout=15)
            if r.ok:
                return r.json() if isinstance(r.json(), list) else []
        except Exception:
            pass
        return []

    def get_chats(self, search: str | None = None) -> dict:
        """Fetch recent chats from OpenWA /chats endpoint for contact picker.
        
        Returns:
            {"chats": [...], "groups": [...]} with last message, timestamp, unread count
        """
        self._ensure_configured()
        cache_key = "openwa_chats_list"
        if search:
            cache_key = "openwa_chats_search_{}".format(frappe.safe_encode(search)[:50])
        cached = frappe.cache().get_value(cache_key)
        if cached:
            return cached

        url = "{0}/api/sessions/{1}/chats".format(self.base_url.rstrip("/"), self.session_id)
        session = _get_session()
        try:
            r = session.get(url, headers={"X-API-Key": self.api_key}, timeout=15)
            if r.ok:
                chats = r.json() if isinstance(r.json(), list) else []
                seen = set()
                search_lower = (search or "").lower()
                result = {"chats": [], "groups": []}

                for c in chats:
                    cid = c.get("id", "")
                    if not cid or cid in seen:
                        continue
                    seen.add(cid)

                    name = c.get("name", "") or c.get("pushname", "") or cid
                    is_group = c.get("isGroup", False) or "@g.us" in cid
                    last_msg_raw = c.get("lastMessage", "")
                    if isinstance(last_msg_raw, dict):
                        last_msg = last_msg_raw.get("body", "")
                    else:
                        last_msg = str(last_msg_raw) if last_msg_raw else ""
                    timestamp = c.get("timestamp", 0)
                    unread = c.get("unreadCount", 0)

                    if search and search_lower not in name.lower() and search_lower not in cid and search_lower not in (last_msg or "").lower():
                        continue

                    item = {
                        "id": cid,
                        "name": name,
                        "isGroup": is_group,
                        "lastMessage": last_msg,
                        "timestamp": timestamp,
                        "unreadCount": unread,
                    }
                    if is_group:
                        result["groups"].append(item)
                    else:
                        result["chats"].append(item)

                # Sort by timestamp descending
                result["chats"].sort(key=lambda c: c.get("timestamp") or 0, reverse=True)
                result["groups"].sort(key=lambda g: g.get("timestamp") or 0, reverse=True)

                frappe.cache().set_value(cache_key, result, expires_in_sec=300)
                return result
        except Exception:
            pass

        return {"chats": [], "groups": []}

    def search_contacts(self, query: str) -> dict:
        """Search contacts via OpenWA /chats endpoint with query filter."""
        return self.get_chats(search=query)

    def get_session_status(self) -> dict:
        self._ensure_configured()
        url = "{0}/api/sessions/{1}".format(self.base_url, self.session_id)
        session = _get_session()
        try:
            r = session.get(url, headers={"X-API-Key": self.api_key}, timeout=10)
            if r.status_code == 404:
                return {"status": "not_found", "message": "Session not found on OpenWA."}
            if r.ok:
                data = r.json()
                return {
                    "status": data.get("status", "unknown"),
                    "phone": data.get("phone"),
                    "pushname": data.get("pushname"),
                    "last_active": data.get("lastActive"),
                    "session_id": self.session_id,
                }
            return {"status": "error", "message": "HTTP {0}".format(r.status_code)}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def get_session_state(self) -> dict:
        """The session's connection state. Never throws.

        WHY NOT `/api/sessions/{id}/status`:
        That endpoint means WhatsApp **status** (story) broadcasts, not the
        state of the session. It answers `{"statuses": [...]}` - a list of
        status updates, with no "status" key at all. Reading it as the
        session state made every health check report the channel as
        unhealthy with the status "unknown", which mailed the admin every
        hour while the session was perfectly fine.

        The session's connection state lives on `/api/sessions/{id}`.
        """
        self._ensure_configured()
        session = _get_session()
        headers = {"X-API-Key": self.api_key}

        # 1. the session document itself
        try:
            r = session.get(
                "{0}/api/sessions/{1}".format(self.base_url, self.session_id),
                headers=headers, timeout=10,
            )
            if r.ok:
                data = r.json() if r.content else {}
                if isinstance(data, dict) and data.get("status"):
                    return data
                return {
                    "status": "unknown",
                    "detail": "the session document carried no status field",
                }
            if r.status_code != 404:
                return {"status": "error", "detail": "HTTP {0}".format(r.status_code)}
            # 404 -> the id is unknown; the list endpoint may still have it
        except Exception as e:
            return {"status": "error", "detail": str(e)}

        # 2. fall back to the session list and find ours in it
        try:
            r = session.get(
                "{0}/api/sessions".format(self.base_url), headers=headers, timeout=10
            )
            if not r.ok:
                return {
                    "status": "error",
                    "detail": "HTTP {0} (session list)".format(r.status_code),
                }
            payload = r.json()
            if isinstance(payload, list):
                sessions = payload
            elif isinstance(payload, dict):
                sessions = payload.get("sessions") or payload.get("data") or []
            else:
                sessions = []
            for item in sessions:
                if isinstance(item, dict) and item.get("id") == self.session_id:
                    return item
            return {
                "status": "not_found",
                "detail": "session {0} is not in the session list".format(self.session_id),
            }
        except Exception as e:
            return {"status": "error", "detail": str(e)}

    def get_session_qr(self) -> dict:
        self._ensure_configured()
        url = "{0}/api/sessions/{1}/qr".format(self.base_url, self.session_id)
        session = _get_session()
        try:
            r = session.get(url, headers={"X-API-Key": self.api_key}, timeout=10)
            if r.ok:
                data = r.json()
                return {"status": "ok", "qr": data.get("qrCode", ""),
                        "session_status": data.get("status", "qr_ready")}
            return {"status": "error", "message": "HTTP {0}: {1}".format(r.status_code, r.text[:200])}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def check_contact(self, chat_id: str) -> dict:
        """Check if a contact exists on WhatsApp via OpenWA.

        Returns: {"success": bool, "exists": bool, "error": str|None}
        """
        self._ensure_configured()
        # OpenWA contacts endpoint returns all contacts - we can filter
        # For a more direct check, use the /contacts/{id}/profile-picture endpoint
        # which returns 404 if contact doesn't exist on WhatsApp, or 200 with url=null if no profile pic
        url = "{0}/api/sessions/{1}/contacts/{2}/profile-picture".format(
            self.base_url, self.session_id, chat_id)
        session = _get_session()
        try:
            r = session.get(url, headers={"X-API-Key": self.api_key}, timeout=10)
            if r.status_code == 404:
                return {"success": True, "exists": False, "error": None}
            if r.ok:
                data = r.json()
                # url is null if contact exists on WhatsApp but has no profile picture
                # or if the number is not on WhatsApp
                # We consider it "exists" only if url is not null
                return {"success": True, "exists": data.get("url") is not None, "error": None}
            return self._classify_error("HTTP {0}: {1}".format(r.status_code, r.text[:200]))
        except requests.exceptions.ConnectionError:
            return self._classify_error("Cannot connect to OpenWA at {0}. Is it running?".format(self.base_url))
        except requests.exceptions.Timeout:
            return self._classify_error("OpenWA timed out after 10s")
        except Exception as e:
            _log_error("OpenWA exception", frappe.get_traceback())
            return self._classify_error("Unexpected error — check Error Log: {0}".format(e))

    def start_session(self) -> dict:
        self._ensure_configured()
        url = "{0}/api/sessions/{1}/start".format(self.base_url, self.session_id)
        session = _get_session()
        try:
            r = session.post(url, headers={"X-API-Key": self.api_key}, timeout=15)
            if r.ok:
                return {"status": "ok", "message": "Session start requested."}
            return {"status": "error", "message": "HTTP {0}".format(r.status_code)}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def stop_session(self) -> dict:
        self._ensure_configured()
        url = "{0}/api/sessions/{1}/stop".format(self.base_url, self.session_id)
        session = _get_session()
        try:
            r = session.post(url, headers={"X-API-Key": self.api_key}, timeout=10)
            if r.ok:
                return {"status": "ok", "message": "Session stopped."}
            return {"status": "error", "message": "HTTP {0}".format(r.status_code)}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def create_session(self, name: str = "") -> dict:
        self._ensure_configured()
        name = name or frappe.local.site or "default"
        url = "{0}/api/sessions".format(self.base_url)
        session = _get_session()
        try:
            r = session.post(url,
                              headers={"Content-Type": "application/json", "X-API-Key": self.api_key},
                              json={"name": name}, timeout=15)
            if r.status_code != 201:
                return {"status": "error", "message": "Create returned {0}: {1}".format(r.status_code, r.text[:300])}
            data = r.json()
            new_id = data.get("id")
            if not new_id:
                return {"status": "error", "message": "No session ID returned."}
            settings = frappe.get_single("OpenWA Settings")
            settings.db_set("session_id", new_id, commit=True)
            self.session_id = new_id
            self.start_session()
            return {"status": "ok", "new_session_id": new_id, "session_name": data.get("name")}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def fetch_profile_picture(self, contact_id: str) -> str | None:
        if "@g.us" in contact_id:
            return None
        url = "{0}/api/sessions/{1}/contacts/{2}/profile-picture".format(
            self.base_url, self.session_id, contact_id)
        session = _get_session()
        try:
            r = session.get(url, headers={"X-API-Key": self.api_key}, timeout=10)
            if r.ok:
                return r.json().get("url")
        except Exception:
            pass
        return None

    def mark_chat_as_read(self, chat_id: str) -> dict:
        """Mark a chat as read/seen in OpenWA."""
        self._ensure_configured()
        url = "{0}/api/sessions/{1}/chats/read".format(self.base_url, self.session_id)
        session = _get_session()
        try:
            r = session.post(
                url,
                headers={"X-API-Key": self.api_key, "Content-Type": "application/json"},
                json={"chatId": chat_id},
                timeout=10,
            )
            if r.ok:
                return {"status": "ok", "message": "Chat marked as read"}
            return {"status": "error", "message": "HTTP {0}: {1}".format(r.status_code, r.text[:200])}
        except Exception as e:
            return {"status": "error", "message": str(e)}


def _log_error(title: str, message: str) -> None:
    try:
        frappe.log_error(title=title, message=message)
    except Exception:
        pass