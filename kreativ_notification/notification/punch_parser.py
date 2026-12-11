"""Parse WhatsApp punch messages into punches.

Pure - no Frappe imports - so it can be unit-tested without a site.

WHY THIS EXISTS
---------------
The factory floor reports attendance over WhatsApp. The original parser
understood four shapes:

    "in"  "out"  "in 8:20"  "8:20"  "820"

and silently DROPPED everything else. The real traffic is messier. From
the OpenWA message log (Oct-Dec 2026) the shapes actually sent were:

    "In time :10:05 am Out time :08:10 pm"   both punches in ONE message
    "In time 7:38"  "Out time  4.35"  "Out :08:09 pm"
    "out :- 08:46 pm 28.10.2026"  "OUT TIME :- 20.20 PM DATE :- 27.10.2026"
    "6.52 In"  "7.07 out"  "8.54.in"  "6.55 .in"   time first, dot separator
    "શુક્રવાર.... In. 8.30 Out.. 5.33"
    "17.35 out"  "9.20 am in"  "18.25pm out"

Every one of those was thrown away. The cost was real: HR-EMP-8 (Mayank
Dixit) reported 2026-11-02 10:05-20:10 and 2026-11-03 10:00-19:30 in
exactly that format, and both days were paid as ABSENT - 19.58 hours of
work with zero credit, because the webhook never understood the message.

A dropped punch is the worst kind of payroll bug: it is invisible, it
costs the employee a full day's pay, and nothing anywhere reports it.

WHAT THIS MODULE RETURNS
------------------------
A list of punch dicts, one per punch found in the message:

    {"direction": "IN"|"OUT"|None,   # None = infer from the last punch
     "hour": int|None, "minute": int|None,
     "meridian": "am"|"pm"|None,
     "date": "YYYY-MM-DD"|None}     # None = today

A message with no recognisable punch returns an empty list.
"""
import re
from datetime import date

# A punch pair: the direction and the time, in either order.
#
#   keyword first : "In time :10:05 am"   "Out. 5:33"   "In 8.50"
#   time first    : "6.52 In"   "17.35 out"   "8.54.in"
#
# The separator between hour and minute may be ":" or "." (the factory
# writes "8.30" as often as "8:30"), and there may be up to 20
# non-digit characters of noise between the direction and the time
# ("time :", "TIME :-", ".. ").
#
# ONE pattern, not two: with two patterns the same digits get read twice,
# once as "In 8.30" and once as "8.30 Out". A single alternation scans the
# text once, so each stretch of text is claimed exactly once.
_PUNCH_RE = re.compile(
    r"(?i)"
    r"\b(?P<kd>in|out)\b(?P<ksep>[^0-9]{0,20}?)"
    r"(?P<kh>\d{1,2})\s*[:.]\s*(?P<km>\d{2})\s*(?P<kmer>am|pm)?"
    r"|"
    r"(?P<th>\d{1,2})\s*[:.]\s*(?P<tm>\d{2})\s*(?P<tmer>am|pm)?"
    r"\s*\.?\s*\b(?P<td>in|out)\b"
)

# A time with no direction at all: "8:20", "15.50", "820"
_TIME_ONLY = re.compile(r"(?i)^\s*(\d{1,2})\s*[:.]\s*(\d{2})\s*(am|pm)?\s*$")
_BARE_DIGITS = re.compile(r"^\s*(\d{3,4})\s*$")
_BARE_KEYWORD = re.compile(r"(?i)^\s*(in|out)\s*$")

# An explicit date: "dt on :- 25.10.26", "DATE :- 27.10.2026", "28.10.2026"
_DATE_LABELLED = re.compile(
    r"(?i)(?:dt\s*on|date|on)\s*[:\-]?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})"
)
_DATE_BARE = re.compile(r"(?<![\d.])(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})(?![\d.])")
# A day/month with no year: "27/10:-Out time 6:00". The trailing colon or
# dash is required - without it "6.08 pm" would look like a date.
_DATE_DAY_MONTH = re.compile(r"(?<![\d.])(\d{1,2})[./](\d{1,2})[:\-](?!\d)")


def _normalise_meridian(value):
    if not value:
        return None
    v = value.lower().replace(".", "")
    return v if v in ("am", "pm") else None


def _make_date(year, month, day, today=None):
    """Build a date, or None when the parts are not a real date.

    `today` resolves a two-digit year and a missing year. A date that would
    land more than a day after today is taken as last year - "31/12" sent on
    2 January means 31 December.
    """
    year = int(year)
    month = int(month)
    day = int(day)
    if year < 100:
        year += 2000
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _make_date_no_year(month, day, today=None):
    """A day/month with no year, resolved against `today`."""
    month = int(month)
    day = int(day)
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    year = today.year if today else date.today().year
    try:
        candidate = date(year, month, day)
    except ValueError:
        return None
    if today and (candidate - today).days > 1:
        try:
            candidate = date(year - 1, month, day)
        except ValueError:
            return None
    return candidate.isoformat()


def _find_date(text, today=None):
    """The date the message talks about, if it names one."""
    for m in _DATE_LABELLED.finditer(text):
        iso = _make_date(m.group(3), m.group(2), m.group(1), today)
        if iso:
            return iso
    for m in _DATE_BARE.finditer(text):
        iso = _make_date(m.group(3), m.group(2), m.group(1), today)
        if iso:
            return iso
    for m in _DATE_DAY_MONTH.finditer(text):
        iso = _make_date_no_year(m.group(2), m.group(1), today)
        if iso:
            return iso
    return None


def _add(punches, direction, hour, minute, meridian, when):
    """Add a punch, ignoring exact duplicates of one already found."""
    key = (direction, hour, minute)
    for p in punches:
        if (p["direction"], p["hour"], p["minute"]) == key:
            return
    punches.append({
        "direction": direction,
        "hour": hour,
        "minute": minute,
        "meridian": _normalise_meridian(meridian),
        "date": when,
    })


def parse_punches(text, today=None):
    """Return every punch in `text`. Empty list when it is not a punch.

    `today` is the date the message was received; it is only needed to
    resolve a date the message wrote without a year.
    """
    if not text:
        return []
    raw = " ".join(text.split())
    punches = []
    when = _find_date(raw, today)

    # Bare keyword: "in" / "out"
    m = _BARE_KEYWORD.match(raw)
    if m:
        _add(punches, m.group(1).upper(), None, None, None, when)
        return punches

    # Bare time: "8:20" / "15.50" - direction is inferred later.
    m = _TIME_ONLY.match(raw)
    if m:
        _add(punches, None, int(m.group(1)), int(m.group(2)), m.group(3), when)
        return punches

    # Bare 3-4 digits: "820" / "1550"
    m = _BARE_DIGITS.match(raw)
    if m:
        digits = m.group(1)
        if len(digits) == 3:
            hour, minute = int(digits[0]), int(digits[1:])
        else:
            hour, minute = int(digits[:2]), int(digits[2:])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            _add(punches, None, hour, minute, None, when)
        return punches

    # Keyword + time, in either order, possibly several times in one message.
    for m in _PUNCH_RE.finditer(raw):
        if m.group("kd"):
            _add(punches, m.group("kd").upper(), int(m.group("kh")),
                 int(m.group("km")), m.group("kmer"), when)
        else:
            _add(punches, m.group("td").upper(), int(m.group("th")),
                 int(m.group("tm")), m.group("tmer"), when)

    return punches


def parse_punch_message(text, today=None):
    """Backwards-compatible single-punch view of :func:`parse_punches`."""
    punches = parse_punches(text, today)
    return punches[0] if punches else None
