"""Fill missing: is an item of the source already somewhere in the target? Pure functions, no network.

The target was often filled by another tool (a provider's own migration), so nothing there carries mccb's import id:
items are recognised by their content, from header-level fields only (no body is downloaded). See
docs/fill-missing.md.

  mail      present when the target has a message with the same Message-ID (and, against Message-IDs reused by
            broken mailers, the same subject or a date within a day), or a message with the same Date (within the
            tolerance, a few seconds), the same subject and a compatible From (the same address, or one side without
            an SMTP address: Exchange gives X.500 addresses to internal senders). The fallback is also tried when
            the Message-ID is not found: a target that gave a message a new Message-ID still has it. The size is
            never compared: a conversion changes the bytes. A Message-ID mccb generated for a PST item without one
            (`@pst-import.invalid`) counts as none.
  events    the same UID (with its RECURRENCE-ID for a lone occurrence), else the same SUMMARY and the same DTSTART
            (as an instant in UTC, or a date for all-day events).
  contacts  the same UID, else the same FN and the same set of e-mail addresses (case ignored).
  any       the same X-PST-Import-Id as the item would carry: mccb wrote it (a rerun, an earlier migration).

Every field is normalised by the helpers below, for the source and for the target alike: decoded (RFC 2047),
whitespace folded, case folded; dates in UTC.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.header import decode_header, make_header
from email.parser import HeaderParser
from email.utils import getaddresses, parsedate_to_datetime

from ..connectors.base import CALENDAR, CONTACTS, IMPORT_HEADER, MAIL, IndexEntry

UTC = timezone.utc
DEFAULT_TOLERANCE = 5            # seconds between two Date headers of one message (rounding, client clocks)
MID_DATE_SLACK = 86400           # same Message-ID: also the same subject, or dates at most this far apart
GENERATED_MIDS = ("@pst-import.invalid",)  # made up by mccb for a PST item without one: says nothing
LABEL_MAX = 200
_WS = re.compile(r"\s+")
MAIL_FIELDS = "MESSAGE-ID DATE FROM SUBJECT " + IMPORT_HEADER.upper()

# why an item is present (report keys)
BY_IMPORT_ID, BY_MESSAGE_ID, BY_HEADERS, BY_UID, BY_CONTENT, BY_MIGRATED = (
    "import_id", "message_id", "headers", "uid", "content", "migrated")


# ------------------------------------------------------------------ normalisation
def fold(text: str | None) -> str:
    return _WS.sub(" ", text or "").strip()


def decoded(text: str | None) -> str:
    """RFC 2047 words decoded, whitespace folded (as read: for labels)."""
    if not text:
        return ""
    try:
        return fold(str(make_header(decode_header(str(text)))))
    except Exception:  # noqa: BLE001 - a broken encoded word: the text as it is
        return fold(str(text))


def norm_text(text: str | None) -> str:
    return decoded(text).casefold()


def norm_mid(value: str | None) -> str | None:
    """The first <id> of a Message-ID header, without brackets and spaces, case folded. None: none or generated."""
    v = _WS.sub("", str(value or ""))
    if not v:
        return None
    m = re.search(r"<([^<>]+)>", v)
    v = (m.group(1) if m else v.strip("<>")).casefold()
    if not v or any(v.endswith(s) for s in GENERATED_MIDS):
        return None
    return v


def norm_sender(value: str | None) -> str | None:
    """The address of a From header (or a bare address), lower case. None without one."""
    text = decoded(value)
    if not text:
        return None
    pairs = getaddresses([text])
    addr = (pairs[0][1] if pairs else "") or text
    addr = addr.strip().strip("<>").lower()
    return addr or None


def norm_import_id(value: str | None) -> str | None:
    v = _WS.sub("", str(value or ""))
    if not v:
        return None
    return v if v.startswith("<") else f"<{v}>"


def timestamp(value) -> float | None:
    """UTC timestamp of a Date header, a datetime (naive: UTC) or an ISO text. None when it cannot be read."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC).timestamp()
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        dt = None
    if dt is None:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


def norm_start(value) -> str | None:
    """DTSTART as compared: an instant in UTC to the minute, or the date of an all-day event."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)
        return dt.strftime("%Y-%m-%dT%H:%MZ")
    if isinstance(value, date):
        return value.isoformat()
    return str(value) or None


def _label(text: str | None) -> str:
    return decoded(text)[:LABEL_MAX]


# ------------------------------------------------------------------ entries
def mail_entry(folder: str, message_id: str | None = None, date_value=None, sender: str | None = None,
               subject: str | None = None, import_id: str | None = None) -> IndexEntry:
    """A mail from its header fields, raw or already decoded (Graph, EWS and JMAP give them decoded)."""
    return IndexEntry(folder=folder, kind=MAIL, message_id=norm_mid(message_id), date=timestamp(date_value),
                      sender=norm_sender(sender), subject=norm_text(subject), import_id=norm_import_id(import_id),
                      label=_label(subject))


def _header_text(raw: bytes) -> str:
    head = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
    try:
        return head.decode("utf-8")
    except UnicodeDecodeError:
        return head.decode("latin-1")


def entry_from_header(folder: str, raw: bytes) -> IndexEntry:
    """A mail from its header block (or the whole message: only the header is read)."""
    msg = HeaderParser().parsestr(_header_text(raw or b""), headersonly=True)

    def first(name: str) -> str | None:
        v = msg.get_all(name)
        return str(v[0]) if v else None

    return mail_entry(folder, first("Message-ID"), first("Date"), first("From"), first("Subject"),
                      first(IMPORT_HEADER))


def event_entry(folder: str, uid: str | None, summary: str | None, start, recurrence_id=None,
                import_id: str | None = None) -> IndexEntry:
    u = (uid or "").strip()
    if u and recurrence_id is not None:
        u = f"{u}|{norm_start(recurrence_id)}"
    return IndexEntry(folder=folder, kind=CALENDAR, uid=u or None, subject=norm_text(summary),
                      start=norm_start(start), import_id=norm_import_id(import_id), date=timestamp(start),
                      label=_label(summary))


def contact_entry(folder: str, uid: str | None, full_name: str | None, emails=(),
                  import_id: str | None = None) -> IndexEntry:
    addrs = tuple(sorted({a.strip().lower().removeprefix("mailto:") for a in emails or () if a and a.strip()}))
    return IndexEntry(folder=folder, kind=CONTACTS, uid=(uid or "").strip() or None, subject=norm_text(full_name),
                      emails=addrs, import_id=norm_import_id(import_id), label=_label(full_name))


def entry_from_event(folder: str, e, import_id: str | None = None) -> IndexEntry:
    """From a pim.Event (connectors/pim.py), as the Exchange connectors and the DAV parser give it."""
    return event_entry(folder, e.uid, e.subject, e.start, e.recurrence_id, import_id)


def entry_from_contact(folder: str, c, import_id: str | None = None) -> IndexEntry:
    return contact_entry(folder, c.uid, c.full_name, c.emails, import_id)


def entry_from_object(folder: str, kind: str, raw: bytes) -> IndexEntry | None:
    """An iCalendar event or a vCard, None when it cannot be read (never matched: reported as such)."""
    from ..connectors import pim
    try:
        if kind == CALENDAR:
            return entry_from_event(folder, pim.ics_to_event(raw))
        if kind == CONTACTS:
            return entry_from_contact(folder, pim.vcard_to_contact(raw))
    except Exception:  # noqa: BLE001 - unreadable object
        return None
    return None


def entry_from_item(folder: str, kind: str, raw: bytes) -> IndexEntry | None:
    """The source item as fetched (a message, an event, a contact)."""
    if kind == MAIL:
        return entry_from_header(folder, raw)
    return entry_from_object(folder, kind, raw)


# ------------------------------------------------------------------ the index of a target
@dataclass
class Index:
    """What a target holds, for one kind (and one folder, or the whole mailbox)."""
    tolerance: float = DEFAULT_TOLERANCE
    count: int = 0
    import_ids: set[str] = field(default_factory=set)
    mids: dict[str, list[tuple[float | None, str]]] = field(default_factory=dict)   # mid -> [(date, subject)]
    heads: dict[str, list[tuple[float, str | None]]] = field(default_factory=dict)  # subject -> [(date, sender)]
    uids: set[str] = field(default_factory=set)
    contents: set[tuple] = field(default_factory=set)

    def add(self, e: IndexEntry) -> None:
        self.count += 1
        if e.import_id:
            self.import_ids.add(e.import_id)
        if e.kind == MAIL:
            if e.message_id:
                self.mids.setdefault(e.message_id, []).append((e.date, e.subject))
            if e.date is not None:
                self.heads.setdefault(e.subject, []).append((e.date, e.sender))
            return
        if e.uid:
            self.uids.add(e.uid)
        key = content_key(e)
        if key is not None:
            self.contents.add(key)

    def extend(self, entries) -> None:
        for e in entries:
            self.add(e)

    def match(self, e: IndexEntry) -> str | None:
        """Why the item is present (BY_*), None when it is missing."""
        if e.import_id and e.import_id in self.import_ids:
            return BY_IMPORT_ID
        if e.kind == MAIL:
            if e.message_id:
                for when, subject in self.mids.get(e.message_id, ()):
                    if (subject == e.subject or not subject or not e.subject or when is None or e.date is None
                            or abs(when - e.date) <= MID_DATE_SLACK):
                        return BY_MESSAGE_ID
            if e.date is not None:
                for when, sender in self.heads.get(e.subject, ()):
                    if abs(when - e.date) <= self.tolerance and senders_agree(sender, e.sender):
                        return BY_HEADERS
            return None
        if e.uid and e.uid in self.uids:
            return BY_UID
        key = content_key(e)
        if key is not None and key in self.contents:
            return BY_CONTENT
        return None


def senders_agree(a: str | None, b: str | None) -> bool:
    """Same address, or one side without an SMTP address (none, or an X.500 one): not a reason to differ."""
    if not a or not b or "@" not in a or "@" not in b:
        return True
    return a == b


def content_key(e: IndexEntry) -> tuple | None:
    if e.kind == CALENDAR:
        return ("e", e.subject, e.start) if e.subject and e.start else None
    if e.kind == CONTACTS:
        return ("c", e.subject, e.emails) if e.subject else None
    return None


# ------------------------------------------------------------------ filters of the request
def parse_day(text: str | None) -> float | None:
    """'YYYY-MM-DD' as the UTC timestamp of its midnight; None when empty. Raises ValueError."""
    if not text:
        return None
    d = date.fromisoformat(str(text).strip())
    return datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()


def outside(when: float | None, after: float | None, before: float | None) -> bool:
    """Left out by the date range of the request. An item without a date is never left out."""
    if when is None:
        return False
    return (after is not None and when < after) or (before is not None and when >= before)
