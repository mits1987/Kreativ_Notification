# ---------------------------------------------------------------------------
# MERGE NOTE: this file was reconstructed during the WhatsApp-stack
# consolidation. Before replacing your current hooks.py, diff it against
# this one — if your version has extra sections not shown here (fixtures,
# website context, extra patches), KEEP those sections and merge these
# changes in. Everything below that is new/changed is marked with  # NEW /
# # CHANGED comments.
# ---------------------------------------------------------------------------

app_name = "kreativ_notification"
app_title = "Kreativ Notification"
app_publisher = "Mitesh"
app_description = "Multi-channel notification platform for ERPNext (WhatsApp, Email, extensible)"
app_email = "info@kreativ.com"
app_license = "MIT"

# Desk JS
# Cache busting: bump ?v= date when pushing JS changes through Cloudflare.
# Frappe v16 include_script() does NOT auto-append a version query, so we add it manually.
app_include_js = [
    "/assets/kreativ_notification/js/kreativ_notification.js?v=20260720",
    "/assets/kreativ_notification/js/print_whatsapp_v4.js?v=20260720",
]

# ---------------------------------------------------------------------------
# Doc events
#
# 1. Rules engine — ONE generic handler for no-code Notification Rules.
# 2. Employee Checkin / Salary Slip — the platform now OWNS these hooks.   # NEW
#    They used to be wired from kreativ_attendance/hooks.py, which created
#    a cross-app path ("kreativ_notification.notification.hooks.*") that
#    broke whenever the two apps were installed independently. Each app
#    now wires only its own handlers; Frappe merges doc_events across
#    installed apps, so attendance recalc AND notification both fire.
# ---------------------------------------------------------------------------
doc_events = {
    "*": {
        "after_insert": "kreativ_notification.notification.rules_engine.handle_doc_event",
        "on_submit": "kreativ_notification.notification.rules_engine.handle_doc_event",
        "on_cancel": "kreativ_notification.notification.rules_engine.handle_doc_event",
        "on_update": "kreativ_notification.notification.rules_engine.handle_doc_event",
        "on_update_after_submit": "kreativ_notification.notification.rules_engine.handle_doc_event",
    },
    "Notification Rule": {
        "on_update": "kreativ_notification.notification.rules_engine.clear_rule_cache",
        "on_trash": "kreativ_notification.notification.rules_engine.clear_rule_cache",
    },
    "Salary Slip": {
        "on_submit": "kreativ_notification.notification.hooks.on_salary_slip_whatsapp",
    },
    "Employee Checkin": {
        "after_insert": "kreativ_notification.notification.employee_notifications.notify_checkin",
    },
}

# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------
scheduler_events = {
    "cron": {
        # dispatcher safety net: due retries + stuck rows + stuck processing recovery
        "*/2 * * * *": [
            "kreativ_notification.notification.dispatcher.process_due_retries",
            "kreativ_notification.notification.dispatcher.recover_stuck_processing",
        ],
        # fallback channel escalation + channel health + delivery-status sync
        "*/5 * * * *": [
            "kreativ_notification.notification.dispatcher.process_fallbacks",
            "kreativ_notification.kreativ_notification.doctype.notification_channel.notification_channel.check_all_channels",
            "kreativ_notification.notification.dispatcher.sync_delivery_status",
        ],
        # OpenWA session housekeeping + missed-punch notification safety net.
        #
        # NOTE: every cron expression must appear EXACTLY ONCE in this dict.
        # This file used to list "*/5 * * * *" and "*/10 * * * *" twice each,
        # and a Python dict literal silently keeps only the LAST one - so
        # `check_all_channels`, `auto_refresh_session_status` and anything
        # added under a repeated key were dropped from the hook config and
        # never installed as a Scheduled Job Type. They kept running only
        # because older rows survive in the database. Keep one list per
        # expression and add to it.
        "*/10 * * * *": [
            # Auto-refresh OpenWA session status (updates session_status field in OpenWA Settings)
            "kreativ_notification.kreativ_notification.doctype.openwa_settings.openwa_settings.auto_refresh_session_status",
            # A `failed` OpenWA session is TERMINAL in OpenWA - its own liveness
            # watchdog never reconnects one. Without this, the WhatsApp channel
            # stays dead until a human notices: kreativ316 sat failed for 24h on
            # 2026-12-12 and kreativ216 for four days, silently swallowing every
            # employee punch confirmation. The saved credentials survive, so a
            # plain start brings it back - no QR scan needed.
            "kreativ_notification.notification.session_watchdog.restart_failed_sessions",
            # Safety net for checkin notifications whose original enqueue was
            # lost. Transport retries are handled by the dispatcher; this only
            # re-feeds punches that never reached dispatch(). Idempotent
            # (dispatch dedupes on checkin:{name}).
            "kreativ_notification.notification.employee_notifications.retry_missed_notifications",
        ],
        # Inbound webhook health check - verify OpenWA gateway is reachable
        "0 * * * *": [
            "kreativ_notification.notification.inbound.check_inbound_webhook_health",
        ],
    },
    "daily": [
        # Days Before / Days After rules (payment reminders etc.)
        "kreativ_notification.notification.rules_engine.evaluate_date_rules",
    ],
}

# Install
after_install = "kreativ_notification.install.after_install"

# Patches
patches = [
    "kreativ_notification.patches.v16_0.migrate_openwa_settings_fields",
    "kreativ_notification.patches.v16_0.migrate_whatsapp_send_log",
    "kreativ_notification.patches.v16_0.add_platform_fields_to_send_log",
    "kreativ_notification.patches.v16_0.production_defaults",
    "kreativ_notification.patches.v16_0.fix_checkin_label_and_openwa_defaults",
    "kreativ_notification.patches.v16_0.seed_bot_commands",
]

# Fixtures — ship the default bot commands and custom field
fixtures = [
	{"dt": "Custom Field", "filters": [["fieldname", "=", "whatsapp_sent"], ["dt", "=", "Employee Checkin"]]},
]

# Extensibility — other apps can add channel drivers and bot commands
# via these hooks in THEIR hooks.py:
#
#   notification_channel_drivers = {"Telegram": "my_app.drivers.TelegramDriver"}
#   whatsapp_bot_commands = ["my_app.bot.leave_balance_command"]

# Bench commands
commands = "kreativ_notification.commands"