"""Fill missing: jobs that compare a source with what its target already holds (whoever wrote it there) and write only
the items the target lacks. See docs/fill-missing.md.

A fill job (mode "fill") runs in the worker like any job (subprocess, pause, stop, resume, report). It lists what
the target holds with TargetSession.index() (header-level keys, no bodies), reads the same keys at the source, and
compares them (fillmatch.py). A dry run (the default) stops there: it writes nothing anywhere and records the missing
items in `fill_missing`, for the report and its CSV. An apply job does the same comparison again, then writes only
the missing items through the normal pipeline (import id, items table, resume without duplicates). It never deletes
or changes anything on the target.
"""
from __future__ import annotations

import csv
import io
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from email.parser import HeaderParser

from ..connectors import wiring
from ..connectors.base import CALENDAR, CAP_INDEX, CONTACTS, MAIL, ConnectorError
from . import db, fillmatch, repo

KINDS = (MAIL, CALENDAR, CONTACTS)  # tasks are not compared (no key both sides share): left out of a fill job
ROW_KIND = {MAIL: "mail", CALENDAR: "event", CONTACTS: "contact"}
SCOPES = ("mailbox", "folder")
INTO = ("original", "recovered")
RECOVERED_PREFIX = "Recovered items"
ACTIVE_STATUSES = ("queued", "running", "paused", "stopping")
# blocked codes (API contract)
UNKNOWN_ACCOUNT, JOB_ACTIVE, NO_INDEX, SOURCE_PROBLEM, NO_KIND = (
    "unknown_account", "job_active", "no_index", "source_problem", "no_kind")


@dataclass
class Options:
    """What a fill job compares and where it writes. Dates are 'YYYY-MM-DD' (UTC midnight): `before` keeps the items
    dated before that day (the day of the migration, typically), `after` those from that day on."""
    scope: str = "mailbox"         # mailbox: present anywhere in the target; folder: in the folder it maps to only
    into: str = "original"         # original: the folders the items map to; recovered: under `recovered_folder`
    recovered_folder: str = ""     # "Recovered items YYYY-MM-DD" by default (the day the request was made)
    before: str | None = None
    after: str | None = None
    tolerance: int = fillmatch.DEFAULT_TOLERANCE  # seconds between two Date headers of one message

    def __post_init__(self):
        if self.scope not in SCOPES:
            raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
        if self.into not in INTO:
            raise ValueError(f"into must be one of {', '.join(INTO)}")
        for d in (self.before, self.after):
            fillmatch.parse_day(d)  # ValueError on a bad date
        self.before = self.before or None
        self.after = self.after or None
        a, b = fillmatch.parse_day(self.after), fillmatch.parse_day(self.before)
        if a is not None and b is not None and a >= b:
            raise ValueError("`after` must be before `before`")
        self.tolerance = max(0, min(3600, int(self.tolerance)))
        name = " ".join((self.recovered_folder or "").replace("/", " ").split())
        if self.into == "recovered" and not name:
            name = f"{RECOVERED_PREFIX} {datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
        self.recovered_folder = name[:120]

    def view(self) -> dict:
        return {"scope": self.scope, "into": self.into, "recovered_folder": self.recovered_folder or None,
                "before": self.before, "after": self.after, "tolerance": self.tolerance}

    @classmethod
    def of(cls, d: dict | None) -> "Options":
        d = d or {}
        return cls(str(d.get("scope") or "mailbox"), str(d.get("into") or "original"),
                   str(d.get("recovered_folder") or ""), d.get("before") or None, d.get("after") or None,
                   int(d.get("tolerance", fillmatch.DEFAULT_TOLERANCE)))


# fill_missing.status of a source item found present by a weaker rule (no id both sides share): listed for a check
WEAK_STATUS = {fillmatch.BY_HEADERS: "present_by_headers", fillmatch.BY_CONTENT: "present_by_content"}
# fill_missing.status, apply: missing, but not ticked on the dry run that was reviewed (never written)
NOT_SELECTED = "not_selected"
# ticked unless the admin said otherwise: the missing items yes, the weak matches no
SELECTED = "COALESCE(selected, CASE WHEN status='missing' THEN 1 ELSE 0 END)"


def counters() -> dict:
    """Per kind. source: items listed in the folders compared; present (with `by`: why), missing, filtered (date
    range or policy filters), skipped (given up by an earlier run: a crash of the native library, refused for its
    size...; not compared, not a source problem), unreadable (the source could not give its keys); written, errors
    and present_at_write (a DAV resource of its name found there when written, left as it was): apply only."""
    return {"source": 0, "present": 0, "missing": 0, "filtered": 0, "skipped": 0, "unreadable": 0, "written": 0,
            "errors": 0, "present_at_write": 0, "not_selected": 0, "forced": 0, "by": {}}


_ATTACHMENT = re.compile(rb"^content-disposition:[ \t]*attachment", re.I | re.M)


def list_fields(raw: bytes | None, whole: bool) -> tuple[str | None, int | None]:
    """(To, attachments) of a mail for the list of a fill job. `whole`: raw is the whole message (else its header
    lines only: the attachments are not known). Cheap: the header is parsed, the body only scanned."""
    if not raw:
        return None, None
    head = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
    msg = HeaderParser().parsestr(head.decode("utf-8", "replace"), headersonly=True)
    to = msg.get_all("To")
    text = fillmatch.decoded(", ".join(str(v) for v in to))[:500] if to else None
    return text, (len(_ATTACHMENT.findall(raw)) if whole else None)



# ------------------------------------------------------------------ before a job
def kinds_of(acc, targets: dict) -> tuple[list[str], list[dict]]:
    """(kinds a fill job compares, notes on the kinds wanted that it cannot)."""
    out, notes = [], []
    for kind in KINDS:
        if not acc[f"opt_{kind}"] or kind not in targets:
            continue
        if CAP_INDEX in getattr(targets[kind], "capabilities", frozenset()):
            out.append(kind)
        else:
            notes.append({"code": NO_INDEX, "message": f"{kind}: the target cannot list what it holds, "
                                                       f"{kind} is left out"})
    return out, notes


def preflight(acc) -> tuple[list[dict], list[dict]]:
    """(blocked, notes) known without connecting to anything."""
    blocked: list[dict] = []
    problem = wiring.source_problem(acc)
    if problem:
        blocked.append({"code": SOURCE_PROBLEM, "message": problem})
    if not acc["password_enc"] and not acc["target_kind"]:
        blocked.append({"code": SOURCE_PROBLEM, "message": "password missing"})
        return blocked, []
    srv = db.q1("SELECT * FROM servers WHERE id=?", (acc["server_id"],))
    try:
        targets = wiring.targets_of_account(acc, srv) if srv is not None else {}
    except ConnectorError as e:
        blocked.append({"code": NO_INDEX, "message": f"target: {e}"})
        return blocked, []
    kinds, notes = kinds_of(acc, targets)
    if not kinds:
        if notes:
            blocked.append({"code": NO_INDEX, "message": "the target cannot list what it holds: fill missing is not "
                                                         "available for this route (see docs/connectors.md)"})
        else:
            blocked.append({"code": NO_KIND, "message": "no kind to compare: mail, calendar and contacts are all off "
                                                        "for this mailbox, or the target takes none of them"})
    return blocked, notes


def with_file(acc, pst_id: int | None):
    """The account as a fill job with a source override sees it: its source is that uploaded file (a PST, or any other
    file the `files` connector reads), the rest is its own. The account itself is not changed: what was written from
    each file stays apart (items.pst_key), and the account keeps its own file. pst_id None: the account as it is."""
    if not pst_id:
        return acc
    out = {k: acc[k] for k in acc.keys()}
    p = db.q1("SELECT scan FROM psts WHERE id=?", (pst_id,))
    scan = db.jload(p["scan"], None) if p is not None else None
    files = isinstance(scan, dict) and scan.get("format") == wiring.FILES
    out.update(pst_id=pst_id, source_kind=wiring.FILES if files else None,
               source_config=db.jdump({"pst_id": pst_id}) if files else None, source_secret_enc=None,
               source_connection_id=None)
    return out


def file_problem(pst_id: int) -> str | None:
    """Why this file cannot be the source of a comparison (None: it can)."""
    p = db.q1("SELECT status FROM psts WHERE id=?", (pst_id,))
    if p is None:
        return "unknown file"
    return None if p["status"] == "valid" else f"the file is not ready (status '{p['status']}')"


def file_view(pst_id: int | None) -> dict | None:
    if not pst_id:
        return None
    p = db.q1("SELECT id, filename FROM psts WHERE id=?", (pst_id,))
    return {"id": pst_id, "filename": p["filename"] if p is not None else None}


def active_job(account_id: int) -> dict | None:
    r = db.q1(f"SELECT id, mode, status FROM jobs WHERE account_id=? AND status IN ({','.join('?' * len(ACTIVE_STATUSES))}) "
              "ORDER BY id DESC LIMIT 1", (account_id, *ACTIVE_STATUSES))
    return dict(r) if r else None


def start(account_ids: list[int], opts: Options, dry_run: bool = True, name: str | None = None,
          priority: int = 0, pst_id: int | None = None, selection: dict | None = None) -> dict:
    """POST /api/runs {mode: "fill"}: one fill job per mailbox that can have one. A dry run is a job too: the source
    may be a PST, read only in the subprocess of a job. `pst_id`: compare (and write from) that uploaded file instead
    of the source of each mailbox, which stays as it is (see with_file)."""
    from . import runs
    accounts, ok = [], []
    for aid in account_ids:
        acc = db.q1("SELECT * FROM accounts WHERE id=?", (aid,))
        if acc is None:
            accounts.append({"account_id": aid, "email": None, "ready": False,
                             "blocked": [{"code": UNKNOWN_ACCOUNT, "message": "unknown mailbox"}], "notes": []})
            continue
        blocked, notes = preflight(with_file(acc, pst_id))
        busy = active_job(aid)
        if busy:
            blocked.append({"code": JOB_ACTIVE, "job_id": busy["id"],
                            "message": f"job {busy['id']} ({busy['mode']}, {busy['status']}) is not over: wait for it "
                                       "or stop it"})
        accounts.append({"account_id": aid, "email": acc["email"], "ready": not blocked, "blocked": blocked,
                         "notes": notes})
        if not blocked:
            ok.append(aid)
    state = {"options": opts.view(), "dry_run": bool(dry_run)}
    if pst_id:
        state.update(pst_id=pst_id, pst=file_view(pst_id))
    if selection:
        state["selection"] = selection
    jobs, errors, _ = runs.create_jobs(ok, name, "fill", priority, fill=state) if ok else ([], [], None)
    for j in [j for j in jobs if j.get("existing")]:  # created by another request meanwhile: not ours
        for a in accounts:
            if a["account_id"] == j["account_id"]:
                a["ready"] = False
                a["blocked"].append({"code": JOB_ACTIVE, "job_id": j["id"],
                                     "message": f"job {j['id']} ({j.get('mode')}, {j.get('status')}) is not over"})
    jobs = [j for j in jobs if not j.get("existing")]
    for j in jobs:
        repo.log(j["id"], ("Fill missing, dry run: nothing is written" if dry_run else
                           "Fill missing: the missing items are written, nothing is deleted or changed")
                 + " (" + " ".join(f"{k}={v}" for k, v in opts.view().items() if v is not None) + ")"
                 + (f", compared with the file {state['pst']['filename']!r} (id {pst_id}) instead of the source of "
                    "the mailbox" if pst_id else ""))
    for e in errors:
        for a in accounts:
            if a["account_id"] == e["account_id"]:
                a["ready"] = False
                a["blocked"].append({"code": SOURCE_PROBLEM, "message": e["msg"]})
    by_acc = {j["account_id"]: j["id"] for j in jobs}
    for a in accounts:
        if a["account_id"] in by_acc:
            a["job_id"] = by_acc[a["account_id"]]
    return {"accounts": accounts, "jobs": jobs}


def state_of(job) -> dict:
    return db.jload(job["fill"], None) or {} if "fill" in job.keys() else {}


def selection_of(state: dict) -> tuple[set | None, set]:
    """(keys (kind, folder, item key) an apply may write, those of them forced) from the state of an apply job. None:
    no selection, every missing item may be written."""
    sel = (state or {}).get("selection") or {}
    if not sel.get("id"):
        return None, set()
    only, force = set(), set()
    for r in db.q("SELECT kind, folder, item_key, forced FROM fill_selected WHERE sel=?", (sel["id"],)):
        k = (r["kind"], r["folder"], r["item_key"])
        only.add(k)
        if r["forced"]:
            force.add(k)
    return only, force


def _snapshot(job) -> dict:
    """The items ticked on a finished dry run, kept apart (fill_selected) for the apply that writes them: the dry run
    may be run again meanwhile, its list then changes, never what was confirmed."""
    weak = tuple(WEAK_STATUS.values())
    rows = db.q(f"SELECT kind, folder, item_key, status FROM fill_missing WHERE job_id=? AND {SELECTED}=1 AND "
                f"status IN ('missing', {','.join('?' * len(weak))})", (job["id"], *weak))
    if not rows:
        raise ValueError("no item is selected")
    sel = secrets.token_hex(12)
    with db.tx() as c:
        c.executemany("INSERT INTO fill_selected(sel, kind, folder, item_key, forced) VALUES (?, ?, ?, ?, ?)",
                      [(sel, r["kind"], r["folder"], r["item_key"], int(r["status"] != "missing")) for r in rows])
    return {"id": sel, "from_job": job["id"], "items": len(rows),
            "forced": sum(1 for r in rows if r["status"] != "missing")}


def apply_from(job, into: str | None = None, recovered_folder: str | None = None) -> dict:
    """POST /api/jobs/{id}/fill-apply: an apply job with the options of a finished fill job (a dry run, typically).
    From a dry run, only the items ticked there are written (see set_selection), the weak matches ticked included;
    `into` and `recovered_folder` replace where they go (the confirmation step). From an apply, the same selection
    again. Raises ValueError (not a fill job, not finished, nothing selected) and LookupError (another job of the
    mailbox is active)."""
    if job["mode"] != "fill":
        raise ValueError("not a fill missing job")
    if job["status"] not in repo.JOB_FINAL:
        raise ValueError(f"the job is not finished ('{job['status']}')")
    state = state_of(job)
    o = dict(state.get("options") or {})
    if into is not None:
        o.update(into=into, recovered_folder=recovered_folder if recovered_folder is not None else
                 (o.get("recovered_folder") or ""))
    elif recovered_folder is not None:
        o["recovered_folder"] = recovered_folder
    opts = Options.of(o)
    busy = active_job(job["account_id"])
    if busy:
        raise LookupError(f"job {busy['id']} of this mailbox is not over")
    selection = _snapshot(job) if state.get("dry_run", True) else state.get("selection")
    out = start([job["account_id"]], opts, dry_run=False, pst_id=state.get("pst_id") or None, selection=selection)
    if not out["jobs"]:
        why = "; ".join(b["message"] for a in out["accounts"] for b in a["blocked"]) or "no job created"
        raise LookupError(why)
    repo.log(out["jobs"][0]["id"], f"Apply of the dry run of job {job['id']}"
             + (f": {selection['items']} item(s) selected" if selection else ""))
    return out["jobs"][0]


# ------------------------------------------------------------------ reading the result
MISSING_COLS = "kind, folder, target, item_key, date, sender, subject, status, error"


MISSING_COLS = ("id, kind, folder, target, item_key, date, sender, recipients, subject, size, attachments, status, "
                f"error, forced, {SELECTED} AS selected")
SORTS = {"date": "date", "sender": "sender", "recipients": "recipients", "subject": "subject", "folder": "folder",
         "size": "size", "attachments": "attachments", "kind": "kind", "status": "status"}


def _where(job_id: int, kind: str | None = None, status: str | None = None, weak: bool | None = None,
           folder: str | None = None, q: str | None = None, selected: bool | None = None) -> tuple[str, list]:
    where, params = ["job_id=?"], [job_id]
    if kind:
        where.append("kind=?")
        params.append(kind)
    if status:
        where.append("status=?")
        params.append(status)
    if weak is not None:
        statuses = tuple(WEAK_STATUS.values())
        where.append(f"status {'IN' if weak else 'NOT IN'} ({','.join('?' * len(statuses))})")
        params.extend(statuses)
    if folder is not None and folder != "":
        where.append("folder=?")
        params.append(folder)
    if q and q.strip():
        like = "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(" + " OR ".join(f"lower(COALESCE({c}, '')) LIKE ? ESCAPE '\\'"
                                       for c in ("subject", "sender", "recipients", "folder", "target")) + ")")
        params.extend([like] * 5)
    if selected is not None:
        where.append(f"{SELECTED}={1 if selected else 0}")
    return " AND ".join(where), params


def missing(job_id: int, kind: str | None = None, status: str | None = None, offset: int = 0,
            limit: int = 200, weak: bool | None = None, folder: str | None = None, q: str | None = None,
            sort: str | None = None, order: str = "desc", selected: bool | None = None) -> dict:
    """`weak`: True only the items found present by a weaker rule, False all but those, None every row. `q`: words in
    the subject, sender, recipients or folder; `sort`: one of SORTS (default: kind, folder, newest first);
    `selected`: only the ticked ones (True) or the others (False). Also says how many are ticked, and their size, over
    the whole list (not this page)."""
    sql, params = _where(job_id, kind, status, weak, folder, q, selected)
    total = db.q1(f"SELECT COUNT(*) n FROM fill_missing WHERE {sql}", params)["n"]
    col = SORTS.get(sort or "")
    direction = "ASC" if str(order).lower() == "asc" else "DESC"
    by = f"{col} IS NULL, {col} {direction}, id" if col else "kind, folder, date DESC, id"
    rows = db.q(f"SELECT {MISSING_COLS} FROM fill_missing WHERE {sql} ORDER BY {by} LIMIT ? OFFSET ?",
                (*params, max(1, min(limit, 5000)), max(0, offset)))
    return {"total": total, "items": [dict(r) for r in rows], "incomplete": incomplete(job_id),
            **selection_counts(job_id)}


def selection_counts(job_id: int) -> dict:
    """{selected, selected_bytes, selected_forced}: what an apply of this dry run would write."""
    r = db.q1(f"SELECT COUNT(*) n, COALESCE(SUM(size), 0) b, SUM(CASE WHEN status<>'missing' THEN 1 ELSE 0 END) f "
              f"FROM fill_missing WHERE job_id=? AND {SELECTED}=1", (job_id,))
    return {"selected": r["n"], "selected_bytes": r["b"], "selected_forced": r["f"] or 0}


def set_selection(job_id: int, selected: bool, ids: list[int] | None = None, **filters) -> dict:
    """Ticks (or unticks) rows of a finished dry run: these `ids`, or every row matching the filters of missing()
    (kind, status, weak, folder, q). Only rows that can be written: missing ones, and weak matches (forced)."""
    weak = tuple(WEAK_STATUS.values())
    sql, params = _where(job_id, **{k: v for k, v in filters.items() if k in ("kind", "status", "weak", "folder", "q")})
    sql += f" AND status IN ('missing', {','.join('?' * len(weak))})"
    params.extend(weak)
    if ids is not None:
        if not ids:
            return selection_counts(job_id)
        sql += f" AND id IN ({','.join('?' * len(ids))})"
        params.extend(int(i) for i in ids)
    db.ex(f"UPDATE fill_missing SET selected=? WHERE {sql}", (1 if selected else 0, *params))
    return selection_counts(job_id)


def summary(job) -> dict:
    """What an apply of this dry run would write, for the confirmation step: per kind, the size, the mailbox and the
    folder it goes to (`into`, `recovered_folder`: those the apply would use when given)."""
    rows = db.q(f"SELECT kind, COUNT(*) n, COALESCE(SUM(size), 0) b, SUM(CASE WHEN status<>'missing' THEN 1 ELSE 0 "
                f"END) f FROM fill_missing WHERE job_id=? AND {SELECTED}=1 GROUP BY kind", (job["id"],))
    acc = db.q1("SELECT * FROM accounts WHERE id=?", (job["account_id"],))
    srv = db.q1("SELECT name FROM servers WHERE id=?", (acc["server_id"],)) if acc is not None else None
    target = repo.target_view(acc) if acc is not None else {}
    conn = (target or {}).get("connection")
    mailbox = ((target or {}).get("config") or {}).get("mailbox") or (acc["email"] if acc is not None else None)
    state = state_of(job)
    return {"items": sum(r["n"] for r in rows), "bytes": sum(r["b"] for r in rows),
            "forced": sum(r["f"] or 0 for r in rows), "kinds": {r["kind"]: r["n"] for r in rows},
            "destination": {"account_id": job["account_id"], "mailbox": mailbox,
                            "tenant": conn["name"] if conn else None,
                            "server": srv["name"] if srv is not None and not conn else None},
            "options": (state.get("options") or {}), "pst": state.get("pst"),
            "note": "nothing on the destination is deleted, moved or changed"}


def incomplete(job_id: int) -> list[dict]:
    """The target folders a dry run could not list ({kind, folder, error}): its comparison is incomplete."""
    job = db.q1("SELECT fill FROM jobs WHERE id=?", (job_id,))
    return list((db.jload(job["fill"], None) or {}).get("incomplete") or []) if job is not None else []


def _iso(ts: float | None) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if ts is not None else ""


def _cell(v: str | None) -> str:
    """A spreadsheet must not run a subject as a formula (CSV injection)."""
    v = v or ""
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def missing_csv(job_id: int) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(["kind", "folder", "target_folder", "date_utc", "from", "subject", "status", "error", "to", "size",
                "attachments", "selected", "forced"])
    for x in incomplete(job_id):  # the comparison is incomplete: said first, in the same columns
        w.writerow([x.get("kind") or "", "", _cell(x.get("folder")), "", "", "", "not_compared",
                    _cell("comparison incomplete: this target folder could not be listed, what it holds is not "
                          f"counted ({x.get('error') or ''})"), "", "", "", "", ""])
    last = 0
    while True:  # in pages: a mailbox may miss many thousands of items
        rows = db.q(f"SELECT {MISSING_COLS} FROM fill_missing WHERE job_id=? AND id>? ORDER BY id LIMIT 5000",
                    (job_id, last))
        if not rows:
            break
        for r in rows:
            w.writerow([r["kind"], _cell(r["folder"]), _cell(r["target"]), _iso(r["date"]), _cell(r["sender"]),
                        _cell(r["subject"]), r["status"], _cell(r["error"]), _cell(r["recipients"]),
                        "" if r["size"] is None else r["size"], "" if r["attachments"] is None else r["attachments"],
                        int(r["selected"]), int(r["forced"])])
        last = rows[-1]["id"]
    return out.getvalue()


def save(job_id: int, state: dict) -> None:
    db.ex("UPDATE jobs SET fill=? WHERE id=?", (db.jdump(state), job_id))
