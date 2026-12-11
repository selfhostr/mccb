"""Fill missing: is an item of the source already somewhere in the target? Pure functions, no network.

The target was often filled by another tool (a provider's own migration), so nothing there carries mccb's import id:
items are recognised by their content, from header-level fields only (no body is downloaded). See
docs/fill-missing.md.

  mail      present when the target has a message with the same Message-ID, dated within a day of it and with the
            same subject (or one side without a subject): Message-IDs reused by broken mailers are told apart.
            Without a date on one side, the same non-empty subject is needed. Else (a message without a Message-ID,
            or whose Message-ID the target does not have) a message with the same Date (within the tolerance, a few
            seconds), the same subject and a compatible From (the same address, or one side without an SMTP address:
            Exchange gives X.500 addresses to internal senders), and no Message-ID of its own that differs from the
            source's: this fallback is weaker, and reported as such (present_by_headers). The size is never compared:
            a conversion changes the bytes. A Message-ID mccb generated for a PST item without one
            (`@pst-import.invalid`) counts as none.
  events    the same UID (with its RECURRENCE-ID for a lone occurrence), else the same SUMMARY and the same DTSTART
            (as an instant in UTC, or a date for all-day events), reported as weaker (present_by_content).
  contacts  the same UID, else the same FN and the same set of e-mail addresses (case ignored), weaker as above.
  any       the same X-PST-Import-Id as the item would carry: mccb wrote it (a rerun, an earlier migration).

One target item answers for one source item only, when matched by the weaker rules (headers, content): ten copies at
the source of one message the target holds once are one present and nine missing. A Message-ID (or a UID) may answer
for several source items carrying that same id: they are the same message twice at the source.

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
from urllib.parse import unquote

from ..connectors.base import CALENDAR, CONTACTS, IMPORT_HEADER, MAIL, IndexEntry

UTC = timezone.utc
DEFAULT_TOLERANCE = 5            # seconds between two Date headers of one message (rounding, client clocks)
MID_DATE_SLACK = 86400           # same Message-ID: also the same subject, or dates at most this far apart
GENERATED_MIDS = ("@pst-import.invalid",)  # made up by mccb for a PST item without one: says nothing
LABEL_MAX = 200
_WS = re.compile(r"\s+")
MAIL_FIELDS = "MESSAGE-ID DATE FROM TO SUBJECT " + IMPORT_HEADER.upper()  # TO: the list of a fill job

# why an item is present (report keys)
BY_IMPORT_ID, BY_MESSAGE_ID, BY_HEADERS, BY_UID, BY_CONTENT, BY_MIGRATED, BY_RESOURCE = (
    "import_id", "message_id", "headers", "uid", "content", "migrated", "resource")
WEAK = (BY_HEADERS, BY_CONTENT)  # matched without an id both sides share: listed in the report for a check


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
STRONG, WEAKLY = "strong", "weak"  # how a target entry was claimed by a source item


@dataclass
class Index:
    """What a target holds, for one kind (and one folder, or the whole mailbox). match() claims the entries it uses:
    an entry matched by the weaker rules answers for one source item only."""
    tolerance: float = DEFAULT_TOLERANCE
    count: int = 0
    import_ids: set[str] = field(default_factory=set)
    entries: list[IndexEntry] = field(default_factory=list)
    mids: dict[str, list[int]] = field(default_factory=dict)      # message id -> entries
    heads: dict[str, list[int]] = field(default_factory=dict)     # subject -> entries with a date
    uids: dict[str, list[int]] = field(default_factory=dict)      # event / contact UID -> entries
    contents: dict[tuple, list[int]] = field(default_factory=dict)
    by_import: dict[str, list[int]] = field(default_factory=dict)
    names: set[tuple[str, str]] = field(default_factory=set)      # (collection, resource name case folded)
    claimed: dict[int, str] = field(default_factory=dict)         # entry -> STRONG or WEAKLY

    def add(self, e: IndexEntry) -> None:
        i = len(self.entries)
        self.entries.append(e)
        self.count += 1
        if e.import_id:
            self.import_ids.add(e.import_id)
            self.by_import.setdefault(e.import_id, []).append(i)
        if e.resource:
            self.names.add((collection_key(e.folder), e.resource.casefold()))
        if e.kind == MAIL:
            if e.message_id:
                self.mids.setdefault(e.message_id, []).append(i)
            if e.date is not None:
                self.heads.setdefault(e.subject, []).append(i)
            return
        if e.uid:
            self.uids.setdefault(e.uid, []).append(i)
        key = content_key(e)
        if key is not None:
            self.contents.setdefault(key, []).append(i)

    def extend(self, entries) -> None:
        for e in entries:
            self.add(e)

    def has_import_id(self, import_id: str | None) -> bool:
        """The target holds an item carrying this import id (mccb wrote it). Claims it."""
        ids = self.by_import.get(norm_import_id(import_id) or "") if import_id else None
        if not ids:
            return False
        for i in ids:
            self.claimed[i] = STRONG
        return True

    def has_name(self, folder: str | None, name: str | None) -> bool:
        """The collection holds a resource of this name (case ignored): a PUT of that name would land on it."""
        return bool(folder and name) and (collection_key(folder), name.casefold()) in self.names

    def _free(self, i: int) -> bool:
        return i not in self.claimed

    def match(self, e: IndexEntry) -> str | None:
        """Why the item is present (BY_*), None when it is missing. The entry it matched is claimed. A job compares
        every item by match_strong() first, then the rest by match_weak(): a weak match never takes the entry a
        source item of the same id would have matched."""
        return self.match_strong(e) or self.match_weak(e)

    def match_strong(self, e: IndexEntry) -> str | None:
        """By an id both sides share: the import id, the Message-ID (with its date and subject), the UID."""
        if e.import_id and self.has_import_id(e.import_id):
            return BY_IMPORT_ID
        if e.kind == MAIL:
            for i in self.mids.get(e.message_id or "", ()) if e.message_id else ():
                if self.claimed.get(i) != WEAKLY and same_message(self.entries[i], e):
                    self.claimed[i] = STRONG
                    return BY_MESSAGE_ID
            return None
        if e.uid and e.uid in self.uids:
            for i in self.uids[e.uid]:
                if self.claimed.get(i) != WEAKLY:
                    self.claimed[i] = STRONG
            return BY_UID
        return None

    def match_weak(self, e: IndexEntry) -> str | None:
        """By the content: an entry no other source item claimed, one to one."""
        if e.kind == MAIL:
            if e.date is None:
                return None
            for i in self.heads.get(e.subject, ()):
                t = self.entries[i]
                if not self._free(i):
                    continue
                if t.message_id and e.message_id and t.message_id != e.message_id:
                    continue  # another message of the same subject and time: the ids say so
                if abs(t.date - e.date) <= self.tolerance and senders_agree(t.sender, e.sender):
                    self.claimed[i] = WEAKLY
                    return BY_HEADERS
            return None
        key = content_key(e)
        if key is not None:
            for i in self.contents.get(key, ()):
                if self._free(i):
                    self.claimed[i] = WEAKLY
                    return BY_CONTENT
        return None


def same_message(t: IndexEntry, e: IndexEntry) -> bool:
    """Two mails of one Message-ID are one message: dated within MID_DATE_SLACK of each other, with the same subject
    or one of them without any. Without a date on either side, the same non-empty subject is needed."""
    if t.date is None or e.date is None:
        return bool(t.subject) and t.subject == e.subject
    if abs(t.date - e.date) > MID_DATE_SLACK:
        return False
    return t.subject == e.subject or not t.subject or not e.subject


def collection_key(folder: str) -> str:
    """A collection (DAV URL) or folder name as compared for resource names."""
    return unquote(folder if folder.endswith("/") else folder + "/").casefold()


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
