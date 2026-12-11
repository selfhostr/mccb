"""IMAP client (imaplib): connection, modified UTF-7, folders, APPEND, search, quota."""
from __future__ import annotations

import base64
import imaplib
import os
import re
import socket
import ssl
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

imaplib._MAXLINE = 100_000_000  # large LIST responses, SEARCH on a folder of millions of messages (8 bytes per UID)

SPECIAL_FLAGS = {"sent": "\\Sent", "drafts": "\\Drafts", "trash": "\\Trash", "junk": "\\Junk"}
SPECIAL_NAMES = {
    "sent": ["Sent", "Sent Items", "Sent Messages", "Envoyés", "Éléments envoyés", "INBOX.Sent"],
    "drafts": ["Drafts", "Brouillons", "INBOX.Drafts"],
    "trash": ["Trash", "Deleted Items", "Deleted Messages", "Corbeille", "Éléments supprimés", "INBOX.Trash"],
    "junk": ["Junk", "Spam", "Junk E-mail", "Courrier indésirable", "INBOX.Junk", "INBOX.Spam"],
}
SPECIAL_DEFAULT = {"sent": "Sent", "drafts": "Drafts", "trash": "Trash", "junk": "Junk"}
# flags a copy is given afterwards when it lacks them (read, answered, starred, draft): keywords are not, a server
# without them would be asked again at every pass
REPAIRED_FLAGS = {"\\seen": "\\Seen", "\\answered": "\\Answered", "\\flagged": "\\Flagged", "\\draft": "\\Draft"}


def flags_to_add(want, have) -> list[str]:
    """The system flags of `want` (REPAIRED_FLAGS, any case) that `have` lacks, sorted, in their usual case."""
    got = {f.lower() for f in have or []}
    return sorted({REPAIRED_FLAGS[f.lower()] for f in want or [] if f.lower() in REPAIRED_FLAGS} - {
        REPAIRED_FLAGS[g] for g in got if g in REPAIRED_FLAGS})


# ---------------------------------------------------------------- modified UTF-7 (RFC 3501 §5.1.3)
def _b64enc(s: str) -> str:
    return base64.b64encode(s.encode("utf-16-be")).decode("ascii").rstrip("=").replace("/", ",")


def utf7_encode(s: str) -> str:
    out, buf = [], []
    for ch in s:
        o = ord(ch)
        if 0x20 <= o <= 0x7E:
            if buf:
                out.append("&" + _b64enc("".join(buf)) + "-")
                buf = []
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    if buf:
        out.append("&" + _b64enc("".join(buf)) + "-")
    return "".join(out)


def utf7_decode(s: str) -> str:
    out, i = [], 0
    while i < len(s):
        ch = s[i]
        if ch == "&":
            j = s.index("-", i)
            if j == i + 1:
                out.append("&")
            else:
                b = s[i + 1:j].replace(",", "/")
                b += "=" * (-len(b) % 4)
                out.append(base64.b64decode(b).decode("utf-16-be"))
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


UID_SET_MOST = 5000   # messages per UID FETCH / SEARCH of a listing: few commands (a server may scan the folder per command)
UID_SET_WIDTH = 4000  # characters of one UID set at most: well under the command line limit of any server


def uid_sets(uids, most: int = UID_SET_MOST, width: int = UID_SET_WIDTH):
    """(chunk, set) for UID commands: the UIDs in ascending order, cut in chunks of at most `most` UIDs, each written as
    an exact IMAP sequence set ("5:900,903,910:2000": runs of consecutive UIDs, never a UID that was not asked) of at
    most `width` characters. One command per chunk instead of one per few hundred messages."""
    nums = sorted({int(u) for u in uids})
    chunk: list[int] = []
    parts: list[str] = []
    size = 0
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1 and j + 1 - i + len(chunk) < most:
            j += 1
        part = str(nums[i]) if i == j else f"{nums[i]}:{nums[j]}"
        if chunk and (size + len(part) + 1 > width or len(chunk) + (j - i + 1) > most):
            yield chunk, ",".join(parts)
            chunk, parts, size = [], [], 0
            continue  # the same run again, in a new chunk (it may now be longer)
        chunk.extend(range(nums[i], nums[j] + 1))
        parts.append(part)
        size += len(part) + 1
        i = j + 1
    if chunk:
        yield chunk, ",".join(parts)


def _login(M: imaplib.IMAP4, login: str, password: str) -> None:
    """AUTHENTICATE PLAIN in UTF-8 if advertised, otherwise LOGIN with properly
    quoted strings (imaplib.login does not quote and forces ASCII)."""
    caps = {c.upper() for c in getattr(M, "capabilities", ())}
    if "AUTH=PLAIN" in caps:
        blob = b"\0".join((b"", login.encode("utf-8"), password.encode("utf-8")))
        M.authenticate("PLAIN", lambda _challenge: blob)
        return
    # imaplib encodes commands in ASCII by default: switch to UTF-8
    old = M._encoding
    M._encoding = "utf-8"
    try:
        typ, data = M._simple_command("LOGIN", quote(login), quote(password))
        if typ != "OK":
            raise imaplib.IMAP4.error(_text(data) or "LOGIN refused")
        M.state = "AUTH"
    finally:
        M._encoding = old


def _login_xoauth2(M: imaplib.IMAP4, login: str, token: str) -> None:
    """SASL XOAUTH2. On a refusal the server sends a JSON challenge and waits for an empty line."""
    sent = []

    def answer(_challenge):
        if sent:
            return b""
        sent.append(True)
        return f"user={login}\x01auth=Bearer {token}\x01\x01".encode("utf-8")

    M.authenticate("XOAUTH2", answer)


# ---------------------------------------------------------------- errors
class ImapError(Exception):
    """IMAP error. kind: 'temp' (retry), 'perm' (permanent for the item), 'fatal' (stop the mailbox),
    'auth' (credentials), 'trycreate' (folder missing)."""

    def __init__(self, msg: str, kind: str = "perm"):
        super().__init__(msg)
        self.kind = kind

    @property
    def temporary(self) -> bool:
        return self.kind == "temp"


TEMP_CODES = ("[UNAVAILABLE]", "[INUSE]", "[LIMIT]", "[SERVERBUG]", "[CONTACTADMIN]", "TRY AGAIN", "TEMPORAR",
              # servers answering NO to a login or a command when they are overloaded, without a response code
              "TOO MANY CONNECTIONS", "TOO MANY SIMULTANEOUS", "TOO MANY SESSIONS", "TOO MANY LOGINS",
              "MAXIMUM NUMBER OF CONNECTIONS", "CONNECTION LIMIT", "THROTTL", "RATE LIMIT", "BANDWIDTH LIMIT")
FATAL_CODES = ("[OVERQUOTA]", "QUOTA EXCEEDED", "OVER QUOTA")


def classify_response(text: str) -> str:
    up = text.upper()
    if "[TRYCREATE]" in up:
        return "trycreate"
    if any(c in up for c in FATAL_CODES):
        return "fatal"
    if "[AUTHENTICATIONFAILED]" in up:
        return "auth"
    if any(c in up for c in TEMP_CODES):
        return "temp"
    return "perm"


def _text(data) -> str:
    parts = []
    for d in data or []:
        if isinstance(d, tuple):
            d = d[0]
        if isinstance(d, bytes):
            d = d.decode("utf-8", "replace")
        if d is not None:
            parts.append(str(d))
    return " ".join(parts)


def wrap_exc(e: BaseException) -> ImapError:
    if isinstance(e, ImapError):
        return e
    if isinstance(e, (imaplib.IMAP4.abort, OSError, socket.timeout, ssl.SSLError, EOFError)):
        return ImapError(f"IMAP connection: {e}", "temp")
    if isinstance(e, imaplib.IMAP4.error):
        return ImapError(str(e), classify_response(str(e)))
    return ImapError(f"{type(e).__name__}: {e}", "perm")


# ---------------------------------------------------------------- LIST
LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>NIL|"(?:[^"\\]|\\.)*")\s+(?P<name>.*)$')


@dataclass
class Mailbox:
    name: str          # raw name (modified UTF-7)
    flags: list[str]
    delim: str | None

    @property
    def decoded(self) -> str:
        try:
            return utf7_decode(self.name)
        except Exception:
            return self.name


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return re.sub(r"\\(.)", r"\1", s[1:-1])
    return s


def parse_list(data) -> list[Mailbox]:
    out = []
    items = list(data or [])
    i = 0
    while i < len(items):
        d = items[i]
        i += 1
        if d is None:
            continue
        if isinstance(d, tuple):  # name as literal
            line = d[0].decode("utf-8", "replace") if isinstance(d[0], bytes) else d[0]
            literal = d[1].decode("utf-8", "replace") if isinstance(d[1], bytes) else d[1]
            m = LIST_RE.match(line.strip())
            if not m:
                continue
            name = literal
        else:
            line = d.decode("utf-8", "replace") if isinstance(d, bytes) else d
            m = LIST_RE.match(line.strip())
            if not m:
                continue
            name = _unquote(m.group("name"))
        delim = m.group("delim")
        delim = None if delim == "NIL" else _unquote(delim)
        out.append(Mailbox(name=name, flags=m.group("flags").split(), delim=delim))
    return out


# ---------------------------------------------------------------- connection
@dataclass
class ImapParams:
    host: str
    port: int
    security: str  # ssl|starttls|none
    verify_tls: bool
    login: str
    password: str
    timeout: float = 120.0
    token_source: Callable[[], str] | None = None  # set: AUTHENTICATE XOAUTH2 with this token, no password


def _ssl_ctx(verify: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class ImapConn:
    def __init__(self, p: ImapParams):
        self.p = p
        self.M: imaplib.IMAP4 | None = None
        self.caps: set[str] = set()
        self.selected: str | None = None
        self._delim: str | None = None

    # -- lifecycle
    def connect(self) -> "ImapConn":
        self.close()
        p = self.p
        # first: a token refused or an unreachable provider keeps its own error kind (raised by the source)
        token = p.token_source() if p.token_source is not None else None
        try:
            if p.security == "ssl":
                M = imaplib.IMAP4_SSL(p.host, p.port, ssl_context=_ssl_ctx(p.verify_tls), timeout=p.timeout)
            else:
                M = imaplib.IMAP4(p.host, p.port, timeout=p.timeout)
                if p.security == "starttls":
                    M.starttls(ssl_context=_ssl_ctx(p.verify_tls))
        except Exception as e:
            raise ImapError(f"cannot connect to {p.host}:{p.port}: {e}", "temp") from e
        try:
            if token is not None:
                _login_xoauth2(M, p.login, token)
            else:
                _login(M, p.login, p.password)
        except imaplib.IMAP4.error as e:
            try:
                M.logout()
            except Exception:
                pass
            k = classify_response(str(e))
            raise ImapError(f"authentication refused: {e}", "temp" if k == "temp" else "auth") from e
        except Exception as e:
            raise wrap_exc(e) from e
        self.M = M
        try:
            typ, data = M.capability()
            self.caps = set(_text(data).upper().split())
        except Exception:
            self.caps = {c.upper() for c in getattr(M, "capabilities", ())}
        self.selected = None
        return self

    def close(self) -> None:
        if self.M is not None:
            try:
                self.M.logout()
            except Exception:
                pass
        self.M = None
        self.selected = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, *a):
        self.close()

    @contextmanager
    def _patient(self):
        """Longer socket timeout for a SEARCH HEADER: a server without a header index reads every message of the
        folder before its first byte of answer."""
        sock = getattr(self.M, "sock", None)
        if sock is None:
            yield
            return
        try:
            wait = float(os.environ.get("IMAP_SEARCH_TIMEOUT", "") or 900.0)
        except ValueError:
            wait = 900.0
        sock.settimeout(max(self.p.timeout, wait))
        try:
            yield
        finally:
            try:
                sock.settimeout(self.p.timeout)
            except OSError:
                pass

    def _m(self) -> imaplib.IMAP4:
        if self.M is None:
            self.connect()
        return self.M  # type: ignore[return-value]

    def _check(self, typ, data, what: str):
        if typ != "OK":
            t = _text(data)
            raise ImapError(f"{what}: {typ} {t}", classify_response(t))
        return data

    # -- folders
    def list(self) -> list[Mailbox]:
        try:
            typ, data = self._m().list('""', '"*"')
        except Exception as e:
            raise wrap_exc(e) from e
        return parse_list(self._check(typ, data, "LIST"))

    def delimiter(self) -> str:
        if self._delim is None:
            try:
                typ, data = self._m().list('""', '""')
                boxes = parse_list(data) if typ == "OK" else []
            except Exception as e:
                raise wrap_exc(e) from e
            d = boxes[0].delim if boxes and boxes[0].delim else None
            if not d:
                for b in self.list():
                    if b.delim:
                        d = b.delim
                        break
            self._delim = d or "/"
        return self._delim

    def create(self, name: str, special_flag: str | None = None) -> None:
        M = self._m()
        try:
            if special_flag and "CREATE-SPECIAL-USE" in self.caps:
                typ, data = M._simple_command("CREATE", quote(name), f"(USE ({special_flag}))")
                if typ != "OK":
                    typ, data = M.create(quote(name))
            else:
                typ, data = M.create(quote(name))
        except imaplib.IMAP4.error as e:
            if "ALREADYEXISTS" in str(e).upper() or "EXISTS" in str(e).upper():
                return
            raise wrap_exc(e) from e
        except Exception as e:
            raise wrap_exc(e) from e
        if typ != "OK":
            t = _text(data).upper()
            if "ALREADYEXISTS" in t or "EXISTS" in t:
                return
            raise ImapError(f"CREATE {name}: {_text(data)}", classify_response(t))
        try:
            M.subscribe(quote(name))
        except Exception:
            pass

    def select(self, name: str, readonly: bool = True) -> int:
        try:
            typ, data = self._m().select(quote(name), readonly=readonly)
        except Exception as e:
            self.selected = None
            raise wrap_exc(e) from e
        self._check(typ, data, f"SELECT {name}")
        self.selected = name
        self.selected_readonly = readonly
        try:
            return int(data[0])
        except Exception:
            return 0

    def status_messages(self, name: str) -> int:
        try:
            typ, data = self._m().status(quote(name), "(MESSAGES)")
        except Exception as e:
            raise wrap_exc(e) from e
        t = _text(self._check(typ, data, f"STATUS {name}"))
        m = re.search(r"MESSAGES\s+(\d+)", t, re.I)
        return int(m.group(1)) if m else 0

    # -- messages
    def append(self, name: str, raw: bytes, flags: list[str], internaldate: datetime | None) -> str | None:
        """Returns the UID (APPENDUID) if available."""
        M = self._m()
        fl = "(" + " ".join(flags) + ")" if flags else None
        dt = imaplib.Time2Internaldate(internaldate) if internaldate else None
        try:
            if raw.count(b"\n") == raw.count(b"\r\n") == raw.count(b"\r"):
                # Already CRLF only. imaplib.append would run a regex over the literal, one substitution per line,
                # holding the GIL (every other connection of the job waits) and copying the whole message.
                M.literal = raw
                typ, data = M._simple_command("APPEND", quote(name), fl, dt)
            else:
                typ, data = M.append(quote(name), fl, dt, raw)
        except Exception as e:
            raise wrap_exc(e) from e
        if typ != "OK":
            t = _text(data)
            raise ImapError(f"APPEND: {typ} {t}", classify_response(t))
        m = re.search(r"APPENDUID\s+\d+\s+(\d+)", _text(data) + " " + _text(M.untagged_responses.get("APPENDUID", [])))
        return m.group(1) if m else None

    def search_header(self, name: str, header: str, value: str) -> list[str]:
        if self.selected != name:
            self.select(name, readonly=True)
        M = self._m()
        try:
            with self._patient():
                if value.isascii():
                    typ, data = M.uid("SEARCH", "HEADER", header, quote(value))
                else:
                    M.literal = value.encode("utf-8")
                    typ, data = M.uid("SEARCH", "CHARSET", "UTF-8", "HEADER", header)
        except Exception as e:
            raise wrap_exc(e) from e
        t = _text(self._check(typ, data, "SEARCH"))
        return [u for u in t.split() if u.isdigit()]

    def fetch_header_values(self, name: str, uids: list[str], header: str) -> dict[str, list[str]]:
        """{uid: [unfolded header values]} via UID FETCH BODY.PEEK[HEADER.FIELDS (header)]."""
        if not uids:
            return {}
        if self.selected != name:
            self.select(name, readonly=True)
        from email.parser import BytesHeaderParser
        out: dict[str, list[str]] = {}
        asked = {str(u) for u in uids}
        for _chunk, uset in uid_sets(uids):
            try:
                typ, data = self._m().uid("FETCH", uset, f"(UID BODY.PEEK[HEADER.FIELDS ({header})])")
            except Exception as e:
                raise wrap_exc(e) from e
            self._check(typ, data, "FETCH")
            data = list(data or [])
            for i, d in enumerate(data):
                if not (isinstance(d, tuple) and len(d) >= 2 and isinstance(d[1], bytes)):
                    continue
                # attribute order is free: UID may come after the literal (next element of imaplib's list)
                tail = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
                m = re.search(rb"UID\s+(\d+)", (d[0] or b"") + b" " + tail)
                if not m:
                    continue
                if m.group(1).decode() not in asked:  # an unsolicited FETCH may name another message
                    continue
                msg = BytesHeaderParser().parsebytes(d[1])
                vals = [re.sub(r"\s+", "", str(v)) for v in (msg.get_all(header) or [])]
                out.setdefault(m.group(1).decode(), []).extend(vals)
        return out

    def find_import_id(self, name: str, header: str, import_id: str) -> list[str]:
        """UIDs whose `header` header equals EXACTLY import_id. SEARCH HEADER is a
        substring search (`sha-f-12` would find `sha-f-123`): the candidates are re-read and compared.
        import_id is delimited (`<sha-key>`); the legacy undelimited form (`sha-key`) is also accepted."""
        bare = import_id.strip()
        if bare.startswith("<") and bare.endswith(">"):
            bare = bare[1:-1]
        wanted = {bare, f"<{bare}>"}
        cands = self.search_header(name, header, bare)
        if not cands:
            return []
        vals = self.fetch_header_values(name, cands, header)
        return [u for u in cands if any(v in wanted for v in vals.get(u, []))]

    def import_ids_with_prefix(self, name: str, header: str, prefix: str) -> dict[str, list[str]]:
        """{bare import id: UIDs} of every message of the folder whose `header` contains prefix: answers many
        find_import_id at once, each of which would make the server read the whole folder."""
        cands = self.search_header(name, header, prefix)
        vals = self.fetch_header_values(name, cands, header)
        out: dict[str, list[str]] = {}
        for u in cands:
            for v in vals.get(u, []):
                bare = v[1:-1] if v.startswith("<") and v.endswith(">") else v
                out.setdefault(bare, []).append(u)
        return out

    def count_import_prefix(self, name: str, header: str, prefix: str) -> int:
        """Number of messages in the folder whose `header` header contains prefix (PST fingerprint + "-"):
        counts only our own messages, not the folder's pre-existing content."""
        return len(self.search_header(name, header, prefix))

    def fetch_raw(self, name: str, uid: str) -> bytes | None:
        if self.selected != name:
            self.select(name, readonly=True)
        try:
            typ, data = self._m().uid("FETCH", uid, "(BODY.PEEK[])")
        except Exception as e:
            raise wrap_exc(e) from e
        self._check(typ, data, "FETCH")
        for d in data or []:
            if isinstance(d, tuple) and len(d) >= 2 and isinstance(d[1], bytes):
                return d[1]
        return None

    def quota(self) -> dict | None:
        """{'used': bytes, 'limit': bytes} or None if unsupported."""
        if "QUOTA" not in self.caps:
            return None
        M = self._m()
        try:
            typ, data = M.getquotaroot("INBOX")
        except Exception:
            return None
        if typ != "OK":
            return None
        flat = []
        for part in data or []:
            if isinstance(part, list):
                flat.extend(part)
            else:
                flat.append(part)
        m = re.search(r"STORAGE\s+(\d+)\s+(\d+)", _text(flat), re.I)
        if not m:
            return {"used": None, "limit": None}
        return {"used": int(m.group(1)) * 1024, "limit": int(m.group(2)) * 1024}

    def noop(self) -> None:
        try:
            self._m().noop()
        except Exception as e:
            raise wrap_exc(e) from e

    # -- in-place work on an existing mailbox (repair)
    def ensure_selected(self, name: str, readonly: bool) -> None:
        """SELECT unless `name` is already selected well enough (EXAMINE does not allow writing)."""
        if self.selected != name or (not readonly and getattr(self, "selected_readonly", True)):
            self.select(name, readonly=readonly)

    def uids(self, name: str, readonly: bool = True) -> list[str]:
        """UIDs of the messages not flagged \\Deleted, in ascending order."""
        self.ensure_selected(name, readonly)
        try:
            with self._patient():
                typ, data = self._m().uid("SEARCH", "UNDELETED")
        except Exception as e:
            raise wrap_exc(e) from e
        t = _text(self._check(typ, data, "SEARCH"))
        return sorted((u for u in t.split() if u.isdigit()), key=int)

    def fetch_messages(self, name: str, uids: list[str], readonly: bool = True
                       ) -> list[tuple[str, list[str], datetime | None, bytes]]:
        """[(uid, flags, internaldate, raw)] in one UID FETCH, without setting \\Seen."""
        if not uids:
            return []
        self.ensure_selected(name, readonly)
        try:
            typ, data = self._m().uid("FETCH", ",".join(uids), "(UID FLAGS INTERNALDATE BODY.PEEK[])")
        except Exception as e:
            raise wrap_exc(e) from e
        self._check(typ, data, "FETCH")
        out = []
        for d in data or []:
            if not (isinstance(d, tuple) and len(d) >= 2 and isinstance(d[1], bytes)):
                continue
            head = d[0] if isinstance(d[0], bytes) else str(d[0]).encode()
            m = re.search(rb"UID (\d+)", head)
            if not m:
                continue
            flags = [f.decode("utf-8", "replace") for f in imaplib.ParseFlags(head)
                     if f.lower() not in (b"\\recent", b"\\deleted")]
            tt = imaplib.Internaldate2tuple(head)
            when = datetime.fromtimestamp(time.mktime(tt)).astimezone() if tt else None
            out.append((m.group(1).decode(), flags, when, d[1]))
        return out

    DEDUP_FIELDS = "MESSAGE-ID DATE FROM SUBJECT"

    def fetch_dedup(self, name: str, uids: list[str], readonly: bool = True
                    ) -> list[tuple[str, int, list[str], bytes]]:
        """[(uid, RFC822.SIZE, flags, header bytes)] for the duplicate search: only the four headers it compares
        (BODY.PEEK: nothing is marked read), one UID FETCH. Messages flagged \\Deleted keep that flag in `flags`."""
        if not uids:
            return []
        self.ensure_selected(name, readonly)
        try:
            typ, data = self._m().uid("FETCH", ",".join(uids),
                                      f"(UID RFC822.SIZE FLAGS BODY.PEEK[HEADER.FIELDS ({self.DEDUP_FIELDS})])")
        except Exception as e:
            raise wrap_exc(e) from e
        self._check(typ, data, "FETCH")
        data = list(data or [])
        out = []
        for i, d in enumerate(data):
            if not (isinstance(d, tuple) and len(d) >= 2 and isinstance(d[1], bytes)):
                continue
            head = d[0] if isinstance(d[0], bytes) else str(d[0]).encode()
            # attribute order is free: UID, SIZE or FLAGS may come after the literal (next element of the list)
            tail = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
            meta = head + b" " + tail
            mu = re.search(rb"UID\s+(\d+)", meta)
            ms = re.search(rb"RFC822\.SIZE\s+(\d+)", meta)
            if not mu or not ms:
                continue
            mf = re.search(rb"FLAGS\s+\(([^)]*)\)", meta)
            flags = mf.group(1).decode("utf-8", "replace").split() if mf else []
            out.append((mu.group(1).decode(), int(ms.group(1)), flags, d[1]))
        return out

    def uidvalidity(self, name: str) -> str:
        try:
            typ, data = self._m().status(quote(name), "(UIDVALIDITY)")
        except Exception as e:
            raise wrap_exc(e) from e
        t = _text(self._check(typ, data, f"STATUS {name}"))
        m = re.search(r"UIDVALIDITY\s+(\d+)", t, re.I)
        return m.group(1) if m else ""

    def fetch_headers(self, name: str, uids: list[str], fields: str) -> dict[str, tuple[list[str], bytes]]:
        """{uid: (flags, header lines of `fields`)} in chunks of UID FETCH, the folder opened with EXAMINE and
        BODY.PEEK: nothing is marked read, nothing changes. For fill missing (index of a target, keys of a source)."""
        if not uids:
            return {}
        self.ensure_selected(name, True)
        out: dict[str, tuple[list[str], bytes]] = {}
        asked = {str(u) for u in uids}
        for _chunk, uset in uid_sets(uids):
            try:
                with self._patient():
                    typ, data = self._m().uid("FETCH", uset, f"(UID FLAGS BODY.PEEK[HEADER.FIELDS ({fields})])")
            except Exception as e:
                raise wrap_exc(e) from e
            self._check(typ, data, "FETCH")
            data = list(data or [])
            for j, d in enumerate(data):
                if not (isinstance(d, tuple) and len(d) >= 2 and isinstance(d[1], bytes)):
                    continue
                tail = data[j + 1] if j + 1 < len(data) and isinstance(data[j + 1], bytes) else b""
                meta = (d[0] or b"") + b" " + tail
                mu = re.search(rb"UID\s+(\d+)", meta)
                if not mu or mu.group(1).decode() not in asked:  # an unsolicited FETCH may name another message
                    continue
                mf = re.search(rb"FLAGS\s+\(([^)]*)\)", meta)
                flags = mf.group(1).decode("utf-8", "replace").split() if mf else []
                out[mu.group(1).decode()] = (flags, d[1])
        return out

    # -- mirror mode on the TARGET (app/server/mirror.py): our own messages only, by UID
    def flags_and_header(self, name: str, uids: list[str], header: str) -> dict[str, tuple[list[str], list[str]]]:
        """{uid: (flags, [unfolded values of `header`])} in chunks of UID FETCH (BODY.PEEK: nothing marked read)."""
        if not uids:
            return {}
        self.ensure_selected(name, True)
        from email.parser import BytesHeaderParser
        out: dict[str, tuple[list[str], list[str]]] = {}
        asked = {str(u) for u in uids}
        for _chunk, uset in uid_sets(uids):
            try:
                typ, data = self._m().uid("FETCH", uset, f"(UID FLAGS BODY.PEEK[HEADER.FIELDS ({header})])")
            except Exception as e:
                raise wrap_exc(e) from e
            self._check(typ, data, "FETCH")
            data = list(data or [])
            for j, d in enumerate(data):
                if not (isinstance(d, tuple) and len(d) >= 2 and isinstance(d[1], bytes)):
                    continue
                tail = data[j + 1] if j + 1 < len(data) and isinstance(data[j + 1], bytes) else b""
                meta = (d[0] or b"") + b" " + tail
                mu = re.search(rb"UID\s+(\d+)", meta)
                if not mu:
                    continue
                if mu.group(1).decode() not in asked:  # an unsolicited FETCH may name another message
                    continue
                mf = re.search(rb"FLAGS\s+\(([^)]*)\)", meta)
                flags = mf.group(1).decode("utf-8", "replace").split() if mf else []
                msg = BytesHeaderParser().parsebytes(d[1])
                vals = [re.sub(r"\s+", "", str(v)) for v in (msg.get_all(header) or [])]
                out[mu.group(1).decode()] = (flags, vals)
        return out

    def add_missing_flags(self, name: str, header: str, prefix: str, wanted: dict[str, list[str]]
                          ) -> tuple[int, int, int]:
        """Gives our copies in `name` the system flags they lack: `wanted` is {bare import id: flags its copy must
        carry}. Our copies only: SEARCH HEADER for `prefix` (every message of the folder when it finds fewer than
        `wanted`), then the header of each candidate compared exactly (a message of the owner, or of another import,
        is never touched). UID STORE +FLAGS.SILENT, grouped by flags;
        nothing is ever removed. Some servers ignore the flags of APPEND: this is how they end up right. The flags
        are read again after the STORE. Returns (copies checked, copies fixed, copies still lacking them)."""
        if not wanted:
            return 0, 0, 0
        cands = self.search_header(name, header, prefix)
        if len(cands) < len(wanted):
            # fewer hits than copies expected: a server whose SEARCH HEADER misses headers (not indexed, or not
            # indexed yet) is not trusted, every message of the folder is read (headers only) and compared here
            cands = self.uids(name)
        todo: dict[tuple[str, ...], list[str]] = {}
        checked = 0
        for uid, (flags, vals) in self.flags_and_header(name, cands, header).items():
            if "\\deleted" in {f.lower() for f in flags}:
                continue
            want = None
            for v in vals:
                bare = v[1:-1] if v.startswith("<") and v.endswith(">") else v
                if bare in wanted:
                    want = wanted[bare]
                    break
            if want is None:
                continue
            checked += 1
            add = flags_to_add(want, flags)
            if add:
                todo.setdefault(tuple(add), []).append(uid)
        fixed: list[tuple[str, tuple[str, ...]]] = []
        for add, uids in todo.items():
            for i in range(0, len(uids), 200):
                chunk = uids[i:i + 200]
                self.uid_store(name, chunk, "+", list(add))
                fixed.extend((u, add) for u in chunk)
        again = self.flags_and_header(name, [u for u, _ in fixed], header) if fixed else {}
        lacking = sum(1 for u, add in fixed if u in again and flags_to_add(add, again[u][0]))
        return checked, len(fixed), lacking

    def uid_store(self, name: str, uids: list[str], op: str, flags: list[str]) -> None:
        """UID STORE <uids> +FLAGS.SILENT / -FLAGS.SILENT (flags), in a folder selected read-write."""
        if not uids or not flags:
            return
        self.ensure_selected(name, False)
        try:
            typ, data = self._m().uid("STORE", ",".join(uids), f"{op}FLAGS.SILENT", "(" + " ".join(flags) + ")")
        except Exception as e:
            raise wrap_exc(e) from e
        self._check(typ, data, "STORE")

    def uid_move(self, name: str, uids: list[str], dest: str) -> str | None:
        """Moves messages (MOVE, else COPY + \\Deleted + UID EXPUNGE of these UIDs only; without UIDPLUS they stay
        flagged \\Deleted in `name`, never a plain EXPUNGE). Returns the new UID of the last one when told (COPYUID)."""
        self.ensure_selected(name, False)
        M = self._m()
        seq = ",".join(uids)
        try:
            if "MOVE" in self.caps:
                typ, data = M.uid("MOVE", seq, quote(dest))
                self._check(typ, data, f"MOVE to {dest}")
            else:
                typ, data = M.uid("COPY", seq, quote(dest))
                self._check(typ, data, f"COPY to {dest}")
                typ, d2 = M.uid("STORE", seq, "+FLAGS.SILENT", "(\\Deleted)")
                self._check(typ, d2, "STORE")
                if "UIDPLUS" in self.caps:
                    typ, d3 = M.uid("EXPUNGE", seq)
                    self._check(typ, d3, "UID EXPUNGE")
        except ImapError:
            raise
        except Exception as e:
            raise wrap_exc(e) from e
        text = _text(data) + " " + _text(M.untagged_responses.pop("COPYUID", []) or [])
        m = re.search(r"COPYUID\s+\d+\s+\S+\s+(\d+(?:[:,]\d+)*)", text)
        return re.split(r"[:,]", m.group(1))[-1] if m else None

    def uid_copy(self, name: str, uids: list[str], dest: str) -> None:
        self.ensure_selected(name, False)
        try:
            typ, data = self._m().uid("COPY", ",".join(uids), quote(dest))
        except Exception as e:
            raise wrap_exc(e) from e
        self._check(typ, data, f"COPY to {dest}")

    def uid_delete(self, name: str, uids: list[str]) -> bool:
        """Flags \\Deleted and expunges ONLY these messages (UID EXPUNGE, UIDPLUS). Without UIDPLUS they stay
        flagged \\Deleted: a plain EXPUNGE would also remove what the owner flagged. True when expunged."""
        if not uids:
            return True
        self.ensure_selected(name, False)
        M = self._m()
        seq = ",".join(uids)
        try:
            typ, data = M.uid("STORE", seq, "+FLAGS.SILENT", "(\\Deleted)")
            self._check(typ, data, "STORE")
            if "UIDPLUS" not in self.caps:
                return False
            typ, data = M.uid("EXPUNGE", seq)
        except ImapError:
            raise
        except Exception as e:
            raise wrap_exc(e) from e
        self._check(typ, data, "UID EXPUNGE")
        return True


# ---------------------------------------------------------------- special folders
def find_special(boxes: list[Mailbox], special: str) -> str | None:
    flag = SPECIAL_FLAGS.get(special)
    if flag:
        for b in boxes:
            if any(f.lower() == flag.lower() for f in b.flags):
                return b.name
        if special == "junk":
            for b in boxes:
                if any(f.lower() == "\\spam" for f in b.flags):
                    return b.name
    names = {b.decoded.lower(): b.name for b in boxes}
    for cand in SPECIAL_NAMES.get(special, []):
        if cand.lower() in names:
            return names[cand.lower()]
    return None


def with_retry(fn, conn: ImapConn, retries: int = 5, base_delay: float = 1.0, should_stop=None):
    """Runs fn(conn) with reconnection + exponential backoff on temporary errors."""
    attempt = 0
    while True:
        try:
            return fn(conn)
        except Exception as e:
            err = wrap_exc(e)
            if err.kind != "temp" or attempt >= retries:
                raise err from e
            attempt += 1
            delay = min(60.0, base_delay * (2 ** (attempt - 1)))
            end = time.time() + delay
            while time.time() < end:
                if should_stop and should_stop():
                    raise err from e
                time.sleep(min(0.5, delay))
            try:
                conn.connect()
            except ImapError as ce:
                if ce.kind != "temp":
                    raise


def parse_namespace(text: str) -> tuple[list[str], list[str], list[str]]:
    """Prefixes (raw, modified UTF-7) of the personal, other users' and shared namespaces of a NAMESPACE response
    (RFC 2342), e.g. `(("" "/")) (("Dossiers partag&AOk-s/" "/")) (("Dossiers publics/" "/"))` on SmarterMail."""
    toks = re.findall(r'"(?:[^"\\]|\\.)*"|\(|\)|[^\s()"]+', text)
    groups: list[list[str]] = []
    depth = 0
    for i, t in enumerate(toks):
        if t == "(":
            depth += 1
            if depth == 1:
                groups.append([])
            elif depth == 2 and i + 1 < len(toks) and toks[i + 1].startswith('"'):
                groups[-1].append(re.sub(r"\\(.)", r"\1", toks[i + 1][1:-1]))  # the prefix of a descriptor
        elif t == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and t.upper() == "NIL":
            groups.append([])
        if len(groups) > 3:
            break
    groups = (groups + [[], [], []])[:3]
    return groups[0], groups[1], groups[2]


def namespaces(conn: ImapConn) -> tuple[list[str], list[str], list[str]]:
    """parse_namespace() of the server's NAMESPACE, ([""], [], []) without it."""
    if "NAMESPACE" not in conn.caps:
        return [""], [], []
    try:
        typ, data = conn._m().namespace()
    except Exception:
        return [""], [], []
    if typ != "OK":
        return [""], [], []
    personal, other, shared = parse_namespace(_text(data))
    return personal or [""], other, shared


def personal_prefix(conn: ImapConn) -> str:
    """Personal namespace prefix (e.g. "INBOX." on Courier/Cyrus), otherwise ''."""
    return namespaces(conn)[0][0]
