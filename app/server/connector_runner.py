"""Job of an account with a connector source or target: same bookkeeping as JobRunner (items table, pause, stop,
resume, report, tuning), with the reading and writing delegated to app/connectors.

Every kind follows one path: list the source, resolve what a previous run left `inflight`, then fetch in this
process (newest first) and write through a resizable pool of target sessions. Nothing is written without its row
committed as `inflight` first, and after a temporary error the pool asks the target before writing again.
"""
from __future__ import annotations

import hashlib
import random
import time
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from urllib.parse import unquote

from ..connectors import registry, wiring
from ..connectors import davfix
from ..connectors.dav import SHARED
from ..connectors.base import (CAP_DELETE, CAP_INCREMENTAL, CAP_MOVE, CAP_PARALLEL, CAP_READBACK, CAP_SET_FLAGS,
                               CAP_UPDATE, CALENDAR, CONTACTS, DELETE_HARD, MAIL, NOT_SENT, PRESENT_ON_TARGET, TASKS,
                               ConnectorError,
                               MailboxSize, OutgoingItem, Target, TargetSession, stamp_import_id)
from . import crash, davcleanup, db, fill, fillmatch, foldermap, mailbox_size, ordering
from . import mirror as mm
from . import policy as pol
from .config import settings
from .imap import flags_to_add
from .runner import (KIND_OF_PHASE, AppendPool, AppendResult, AppendTask, JobFailed, JobRunner, PauseRequested,
                     GONE_AT_SOURCE, StopRequested, folder_key, import_id_of, legacy_folder_key, norm_hash)
from .tuner import ErrorNote, classify_error

# error of the rows of a mail folder now left out that an earlier run had copied (see _left_copies)
LEFT_ON_TARGET = "not migrated, copied by an earlier run and left on the target: "
FLAGS_FRESH_SECONDS = 300  # a listing older than this is read again (flags only) before the flags are repaired

FILL_PRESENT = "present on the target (fill missing)"  # items.error of a row the target turned out to hold
MAX_SOURCE_ERRORS = 5  # items in a row whose fetch fails after its retries: the source is down, not the items
DAV_EXT = {"calendar": "ics", "contacts": "vcf", TASKS: "ics"}
# tasks only exist on this route: the historical path, its progress and its reports know three kinds
CARRIED = {**KIND_OF_PHASE, TASKS: "task"}
PHASE_OF_KIND = {kind: phase for phase, kind in CARRIED.items()}
COLLECTIONS = {CALENDAR: "calendars", CONTACTS: "address books", TASKS: "task lists"}
SAME_UID = "same_uid: "  # first words of the warning of an item whose UID another item of its collection has


MOVED_WORD = {"contact": "card(s)", "event": "event(s)", "task": "task(s)"}


def _etag(v: str | None) -> str:
    v = (v or "").strip()
    return v[2:] if v.startswith("W/") else v


def _pin_key(account_id: int, pst_key: str, phase: str) -> str:
    return f"dav-collections:{account_id}:{pst_key}:{phase}"


def _ukey(url: str) -> str:
    return unquote(url if url.endswith("/") else url + "/")


def collection_history(account_id: int, pst_key: str, phase: str) -> dict:
    """For a DAV target's plan (DavSession.history): the collections the items of earlier runs went to, and the
    one each folder was given by the last run (kept while it is there: a plan never goes back and forth)."""
    rows = db.q("SELECT DISTINCT target FROM items WHERE account_id=? AND pst_key=? AND kind=? AND status='ok' "
                "AND target IS NOT NULL AND target<>''", (account_id, pst_key, CARRIED[phase]))
    pinned = db.jload(db.kv_get(_pin_key(account_id, pst_key, phase)), {}) or {}
    return {"previous": {_ukey(r["target"]) for r in rows}, "pinned": pinned if isinstance(pinned, dict) else {}}


def pin_collections(account_id: int, pst_key: str, phase: str, plan: dict) -> None:
    """Keeps the existing collection given to each folder (not one still to create: its URL never changes)."""
    pins = db.jload(db.kv_get(_pin_key(account_id, pst_key, phase)), {}) or {}
    if not isinstance(pins, dict):
        pins = {}
    pins.update({fk: p.name for fk, p in plan.items() if not p.label})
    db.kv_set(_pin_key(account_id, pst_key, phase), db.jdump(pins))


def as_connector_error(e: BaseException) -> ConnectorError:
    if isinstance(e, ConnectorError):
        return e
    return ConnectorError(f"{type(e).__name__}: {e}", ConnectorError.REJECTED)


@dataclass
class TargetTask(AppendTask):
    kind: str = MAIL
    name: str | None = None


class TargetPool(AppendPool):
    """AppendPool over target sessions: threads, resizing, cancellation and statistics are inherited. `_do` has the
    rule of the IMAP path: after a temporary error, ask the target before writing again."""

    def __init__(self, target: Target, n: int, should_stop, base_delay: float = 1.0):
        self.target = target  # before super().__init__: it starts the threads
        self.tunable = CAP_PARALLEL in target.capabilities
        super().__init__(None, n, None, should_stop, base_delay)

    def _new_conn(self):
        return self.target.session()

    def _note_error(self, err: ConnectorError) -> None:
        note = ErrorNote(err.result_kind, str(err)[:300])
        if classify_error(note):
            with self.cond:
                self._errors.append(note)
                self._note_pressure()

    def _do(self, session, t: TargetTask) -> AppendResult:
        item = OutgoingItem(t.kind, t.raw, t.import_id, t.flags, t.internaldate, t.name)
        created = check = False
        attempt = 0
        while True:
            try:
                session.ensure()
                if check:
                    try:
                        found = session.find(t.target, item)
                    except ConnectorError as se:
                        if se.retryable:
                            raise
                        found = []  # folder missing / unreadable: the item is not there
                    if found:
                        return AppendResult(t.item_id, True, uid=found[0], size=t.size, msg="already present")
                uid = session.put(t.target, item)
                return AppendResult(t.item_id, True, uid=uid, size=t.size,
                                    version=session.written_version(t.target, uid) if uid else None,
                                    note=getattr(session, "last_note", "") or "")
            except Exception as e:  # noqa: BLE001 - classified, reported per item
                err = as_connector_error(e)
                if err.kind != ConnectorError.FOLDER_MISSING:
                    self._note_error(err)
                if err.kind == ConnectorError.FOLDER_MISSING and not created:
                    created = True
                    try:
                        session.ensure_folder(t.target)
                        continue
                    except Exception as ce:  # noqa: BLE001
                        cerr = as_connector_error(ce)
                        return AppendResult(t.item_id, False, cerr.result_kind, str(cerr))
                if err.retryable and attempt < settings.max_retries and not self._stopping():
                    attempt += 1
                    check = True
                    session.close()
                    end = time.time() + min(60.0, self.base_delay * (2 ** (attempt - 1)))
                    while time.time() < end and not self._stopping():
                        time.sleep(0.1)
                    continue
                kind = "perm" if err.kind == ConnectorError.FOLDER_MISSING else err.result_kind
                return AppendResult(t.item_id, False, kind, str(err))


class _NativeGuard:
    """Crash marker of the sources running native code (PST): see JobRunner._mark and crash.py."""

    def __init__(self, runner: "ConnectorJobRunner"):
        self.r = runner

    def before_read(self, folder, idx: int) -> None:
        self.r._mark(KIND_OF_PHASE[folder.kind], folder_key(folder.path), idx)

    def skipped(self, folder, idx: int) -> bool:
        keys = {folder_key(folder.path), legacy_folder_key(folder.path)}
        return any(k == KIND_OF_PHASE[folder.kind] and fo in keys and i == idx for k, fo, i in self.r.skips)

    def clear(self) -> None:
        self.r._mark()


FILL_READS = frozenset({"connected", "connect", "close", "ensure", "plan_folders", "has_folder", "info", "quota", "find",
                        "count_ours", "index_folders", "index", "history", "notes"})


class FillReadOnly:
    """A target session in a fill missing dry run: only reads reach it (index, find...), a write cannot be called,
    and nothing can be created: the session is told `no_create` (the DAV discovery would otherwise create the
    default collection of an account without one while planning)."""

    def __init__(self, session):
        object.__setattr__(self, "_session", session)
        session.no_create = True

    def __getattr__(self, name: str):
        if name not in FILL_READS:
            raise AttributeError(f"fill missing dry run: '{name}' is not a read, refused")
        return getattr(self._session, name)

    def __setattr__(self, name, value):
        setattr(self._session, name, value)


@dataclass
class _FillCand:
    """A source item a fill job compares: its keys, its items row, and the resource name a DAV write would use."""
    item: object
    entry: object
    row: dict | None
    import_id: str
    name: str | None = None
    why: str | None = None  # fillmatch.BY_*: present; None: missing
    to: str | None = None           # mail: the To header (None: not read)
    attachments: int | None = None  # mail: attachments seen in the message (None: only its header was read)
    size: int | None = None         # bytes: as listed, else the item read


class ConnectorJobRunner(JobRunner):
    def __init__(self, job_id: int, worker_id: str):
        super().__init__(job_id, worker_id)
        self.source = None
        self.targets: dict[str, Target] = {}
        self.plans: dict[str, dict] = {}
        self.setup_error: str | None = None
        self.source_errors = 0
        self.totals["task"] = 0
        self._incremental = False                 # the source can list what changed since a cursor (delta mode)
        self._cursors: dict[str, str] = {}        # delta cursors to store once the phase is complete
        self._mirror_entries: dict[tuple[str, str], list] = {}  # mirror: (kind, folder key) -> entries to add
        self._known_folders: set[str] = set()     # keys of every folder the source has, excluded ones too
        self._source_keys: set[str] = set()       # folder_key() of every folder the source has (no old keys)
        self._deferred: list = []                 # items waiting for another write of their resource name
        self._deferring = False
        self._src_flags: dict[str, dict[str, list[str]]] = {}  # folder key -> {item key: flags} of a full listing
        self._src_flags_at: dict[str, float] = {}  # folder key -> time.monotonic() of that listing
        self._sizing: list[int] | None = None    # [bytes, messages] of the mail listing in progress (source size)
        self._uids: dict[tuple[str, str], tuple[str, str]] = {}  # DAV: (collection, UID) -> (resource name, subject)
        self.shared_skipped: list[tuple[str, str, str]] = []  # (items kind, folder key, legacy key) of shared folders
        self._fill_compare_plan: dict[str, dict[str, str]] = {}  # fill, scope folder: phase -> {folder key: target}
        if not self.acc:
            return
        self.source_kind = wiring.source_kind(self.acc)
        if self.source_kind == wiring.PST:
            return  # pst_id, pst_key: those of the PST, its state is shared with the historical path
        self.pst_row = None
        self.pst_id = 0
        self.skips = set()
        self.pst_key = wiring.items_key_of_account(self.acc)
        self.setup_error = wiring.source_problem(self.acc)

    # ------------------------------------------------------------ retries
    def _retry(self, fn, reset):
        """fn() with backoff on retryable errors, reset() between two tries (pause and stop are honoured)."""
        attempt = 0
        while True:
            try:
                return fn()
            except ConnectorError as e:
                if not e.retryable or attempt >= settings.max_retries:
                    raise
            attempt += 1
            self._sleep(min(60.0, 2.0 ** (attempt - 1)))
            reset()

    def _reset_source(self) -> None:
        self.source.close()
        try:
            self.source.open()
        except ConnectorError as e:
            if not e.retryable:
                raise

    def _on_source(self, fn):
        return self._retry(fn, self._reset_source)

    def _on_session(self, session, fn):
        def call():
            session.ensure()
            return fn()
        return self._retry(call, session.close)

    # ------------------------------------------------------------ job
    def _setup_tuning(self) -> None:
        super()._setup_tuning()
        self.build_procs = 0  # fetched in this process: only the number of target sessions moves
        self._save_tuning()
        self.log("This route reads items in the job process: no builder process, only the connections are tuned")

    def _wanted(self, phase: str) -> bool:
        """Tasks have no option of their own: they follow the calendars."""
        return bool(self.acc["opt_calendar" if phase == TASKS else f"opt_{phase}"])

    def _phase_enabled(self, kind: str) -> bool:
        phase = PHASE_OF_KIND[kind]
        return self._wanted(phase) and phase in self.targets

    def recompute_progress(self) -> None:
        super().recompute_progress()
        rows = db.q("SELECT status, COUNT(*) n FROM items WHERE account_id=? AND pst_key=? AND kind='task' GROUP BY status",
                    (self.account_id, self.pst_key))
        c = {r["status"]: r["n"] for r in rows}
        if c or self.totals["task"]:
            self.progress[TASKS] = {"done": c.get("ok", 0) + c.get("skipped", 0), "total": self.totals["task"],
                                    "errors": c.get("error", 0)}

    def _execute(self) -> None:
        if self.setup_error:
            raise JobFailed(self.setup_error)
        if not self.pst_key:
            raise JobFailed("no PST linked to the mailbox" if self.source_kind == wiring.PST else "source not set")
        ctx = {"guard": _NativeGuard(self)}
        if self.mode == "mirror":
            blocked = mm.preflight(self.acc)
            if blocked:
                self.report["mirror"] = {"blocked": blocked}
                raise JobFailed("mirror refused: " + "; ".join(f"{b['code']}: {b['message']}" for b in blocked))
        try:
            self.targets = wiring.targets_of_account(self.acc, self.srv)
            self.source = wiring.source_of_account(self.acc, ctx)
        except ConnectorError as e:
            raise JobFailed(str(e)) from e
        composite = self.source  # problems of its DAV part, read below (the mirror wrapper hides them)
        if self.mode in ("mirror", "fill"):
            self.source = mm.ReadOnlySource(self.source)  # nothing but reads can reach the source
        self.report["source"] = {"kind": self.source_kind, "namespace": self.pst_key}
        self.log(f"Route: {self.source_kind} to " + (self.acc["target_kind"] or "the server of the mailbox"))
        try:
            if self.source.native_code:
                self._mark(phase="open")
            try:
                self._on_source(self.source.open)
                self.folders = self._on_source(self.source.folders)
            except ConnectorError as e:
                raise JobFailed(f"Source ({self.source_kind}): {e}") from e
            self._mark()
            self._source_gaps(composite)
            for f in self.folders:
                self._known_folders |= {folder_key(f.path), legacy_folder_key(f.path)}
                self._source_keys.add(folder_key(f.path))
            self.folders = [f for f in self.folders if not self._excluded(f)]
            for f in self.folders:
                if f.skip and f.kind in CARRIED and self._wanted(f.kind):
                    self.log(f"Folder '{folder_key(f.path)}' ({f.kind}) not migrated: {f.skip}")
                    self.report.setdefault("folders_skipped", []).append(
                        {"folder": folder_key(f.path), "kind": f.kind, "reason": f.skip})
                    if f.special == SHARED:  # the copies an earlier version made of it go (davcleanup)
                        self.shared_skipped.append((CARRIED[f.kind], folder_key(f.path), legacy_folder_key(f.path)))
                    if f.kind == MAIL:
                        self._left_copies(f)
                    # items of an earlier run are no longer part of the migration (nor of its checks)
                    db.ex("UPDATE items SET status='skipped', error=? WHERE account_id=? AND pst_key=? AND kind=? "
                          "AND folder IN (?, ?) AND (error IS NULL OR error NOT LIKE ?)",
                          (f"not migrated: {f.skip}"[:2000], self.account_id, self.pst_key, CARRIED[f.kind],
                           folder_key(f.path), legacy_folder_key(f.path), LEFT_ON_TARGET + "%"))
            self.folders = [f for f in self.folders if not f.skip]
            for f in self.folders:  # migrated again (IMAP_INCLUDE_SHARED=1): its copies left earlier are ours again
                if f.kind == MAIL:
                    db.ex("UPDATE items SET status='ok', error=NULL WHERE account_id=? AND pst_key=? AND kind='mail' "
                          "AND status='skipped' AND error LIKE ? AND folder IN (?, ?)",
                          (self.account_id, self.pst_key, LEFT_ON_TARGET + "%", folder_key(f.path),
                           legacy_folder_key(f.path)))
            if self.mode == "delta":
                try:
                    self._incremental = CAP_INCREMENTAL in registry.role_of(self.source_kind, "source").capabilities
                except ConnectorError:
                    self._incremental = False
                self.log("Final resync (delta): " + ("only what changed since the previous pass is listed"
                                                     if self._incremental else
                                                     "this source cannot list changes, full listing filtered by the items already migrated"))
            phases = []
            fill_kinds = None
            if self.mode == "fill":  # only the kinds the target can list (index): the others are said and left out
                fill_kinds, notes = fill.kinds_of(self.acc, self.targets)
                for n in notes:
                    self.log(f"Fill missing: {n['message']}", "warning")
                if TASKS in self.targets and self._wanted(TASKS) and any(f.kind == TASKS for f in self.folders):
                    self.log("Fill missing: tasks are not compared, they are left out")
            for phase, kind in CARRIED.items():
                mine = [f for f in self.folders if f.kind == phase]
                if not mine or not self._wanted(phase):
                    continue
                if fill_kinds is not None and phase not in fill_kinds:
                    continue
                if phase not in self.targets:
                    self.log(f"{len(mine)} {phase} folder(s) at the source, no target for them: not migrated", "warning")
                    continue
                phases.append(phase)
                self.totals[kind] += sum(int(f.count or 0) for f in mine)
            self.flush(force=True)
            self.precheck_targets(phases)
            if self.mode == "mirror":
                self._run_mirror(phases)
            elif self.mode == "fill":
                if not self._run_fill(phases):
                    return  # dry run: nothing written, nothing to check on the target
            else:
                for phase in phases:
                    self._run_phase(phase)
            if MAIL in phases and self.mode != "fill":  # fill missing changes nothing it did not write now
                self._repair_flags()
            self.verify_targets(phases)
            if self.mode != "fill":  # fill missing never deletes anything on the target
                davcleanup.clean(self, phases)  # the collections earlier versions left on a DAV target
            if TASKS in phases:
                self.report[TASKS] = dict(self.progress.get(TASKS) or {})
        finally:
            self.source.close()

    def _source_gaps(self, source) -> None:
        """Calendars or contacts wanted that this source does not bring: said, never skipped in silence. A DAV part
        of the source that could not be read ends the job with errors; the mail goes on."""
        for p in getattr(source, "problems", None) or []:
            msg = f"Source: {p}: calendars, tasks and contacts not copied in this run"
            self.log(msg, "error")
            self.problems.append(msg)
            self.report["warnings"].append(msg)
        try:
            gaps = wiring.source_gaps(self.acc)
        except ConnectorError:
            gaps = {}
        gaps = {k: v for k, v in gaps.items() if k in self.targets}  # nowhere to go either: nothing lost here
        for phase, why in gaps.items():
            msg = f"{'Calendars' if phase == CALENDAR else 'Contacts'} wanted but {why}: not copied"
            self.log(msg, "warning")
            self.report["warnings"].append(msg)
        if gaps:
            self.report["source"]["missing"] = gaps

    # ------------------------------------------------------------ precheck
    def precheck_targets(self, phases: list[str]) -> None:
        self.set_phase("precheck")
        self._free_bytes = None
        dry_fill = self._fill_dry()
        if not dry_fill:
            self._write_rights(phases)
        for phase in phases:
            session = self.targets[phase].session()
            if dry_fill:  # reads only, nothing created (a DAV discovery plans without creating)
                session = FillReadOnly(session)
            try:
                self._on_session(session, session.ensure)
                folders = [f for f in self.folders if f.kind == phase]
                if phase == MAIL:
                    mapper = self.policy.mapper()
                    under = self._fill_root()
                    if under:  # fill missing into a separate folder: the same tree below it, no special folder
                        mapper = foldermap.Under(mapper, under)
                    self.plans[phase] = self._on_session(
                        session, lambda: foldermap.plan_mapped(session.plan_folders, folders, mapper))
                else:
                    dav = hasattr(session, "history")  # DAV: which collections earlier runs wrote to
                    if dav:
                        session.history = collection_history(self.account_id, self.pst_key, phase)
                    self.plans[phase] = self._on_session(session, lambda: session.plan_folders(folders))
                    for note in getattr(session, "notes", None) or []:
                        self.log(f"Target for {phase}: {note}")
                    if dav and not dry_fill:
                        pin_collections(self.account_id, self.pst_key, phase, self.plans[phase])
                quota = self._on_session(session, session.quota)
                info = session.info()
                self.report["precheck"][phase] = {"ok": True, "quota": quota, **info}
                if phase == MAIL and info.get("append_limit"):
                    self.append_limit = int(info["append_limit"])
                    self.log(f"The target accepts messages up to {self.append_limit / 2 ** 20:.1f} MB")
                if phase == MAIL and quota and quota.get("limit"):
                    self._free_bytes = quota["limit"] - (quota.get("used") or 0)
            except ConnectorError as e:
                if e.kind == ConnectorError.AUTH:
                    db.ex("UPDATE accounts SET status='auth_failed', last_test=? WHERE id=?",
                          (time.time(), self.account_id))
                raise JobFailed(f"Target ({phase}): {e}") from e
            finally:
                session.close()
            self.log(f"Target for {phase}: connection OK")
        db.ex("UPDATE accounts SET status='ok', last_test=? WHERE id=?", (time.time(), self.account_id))
        self.check()

    def _write_rights(self, phases: list[str]) -> None:
        """A target that can tell it may not write a kind (Graph: the application roles of its token) stops the job
        before anything is written, naming the permission. Tasks only drop out of the run (optional, as for a
        source). Reading the target, as a dry run of fill missing does, needs no write right: not asked then."""
        for phase in list(phases):
            session = self.targets[phase].session()
            check = getattr(session, "write_problem", None)
            if check is None:
                continue
            try:
                problem = check(phase)
                notes = session.write_notes() if phase == MAIL and hasattr(session, "write_notes") else []
            except ConnectorError as e:
                raise JobFailed(f"Target ({phase}): {e}") from e
            finally:
                session.close()
            for note in notes:
                self.log(f"Target for {phase}: {note}", "warning")
            if problem is None:
                continue
            if phase == TASKS:
                self.log(f"Target for tasks: {problem}. Tasks are left out of this run", "warning")
                self.report["warnings"].append(f"tasks not copied: {problem}")
                phases.remove(phase)
                self.totals[CARRIED[TASKS]] = 0
                continue
            raise JobFailed(f"Target ({phase}): {problem}")

    # ------------------------------------------------------------ one phase
    def _rows(self, kind: str, fkey: str, path: list[str]) -> dict[str, dict]:
        rows = db.q("SELECT id, item_key, status, target, hash, error, source_ref, stamp, warnings FROM items WHERE "
                    "account_id=? AND "
                    "pst_key=? AND kind=? AND folder IN (?, ?)",
                    (self.account_id, self.pst_key, kind, fkey, legacy_folder_key(path)))
        return {r["item_key"]: dict(r) for r in rows}

    def _resolve(self, session, kind: str, rows: dict[str, dict]) -> None:
        """Before any write: `inflight` items (the write may have succeeded) and `error` items already tried are
        looked up on the target."""
        todo = [r for r in rows.values()
                if r["target"] and (r["status"] == "inflight"
                                    or (r["status"] == "error" and r["hash"] and self.wants(r)))]
        if todo:
            n = sum(r["status"] == "inflight" for r in todo)
            self.log(f"{n} 'inflight' item(s) and {len(todo) - n} in error to check on the target")
        for r in todo:
            self.check()
            probe = OutgoingItem(PHASE_OF_KIND[kind], b"", r.get("stamp") or import_id_of(self.pst_key, r["item_key"]),
                                 name=None if kind == MAIL else r["hash"])
            try:
                found = self._on_session(session, lambda: session.find(r["target"], probe))
            except ConnectorError as e:
                if e.retryable or e.kind == ConnectorError.AUTH:
                    raise JobFailed(f"cannot verify items already sent: {e}") from e
                found = []  # folder missing: not sent yet
            if found:
                self.set_item(r["id"], "ok")
                r["status"] = "ok"
                if len(found) > 1:
                    self.log(f"Warning: {len(found)} copies of {probe.import_id} already present", "warning")
            elif r["status"] == "inflight":
                self.set_item(r["id"], "pending")
                r["status"] = "pending"

    def _recheck_sent(self, session, kind: str, fkey: str, rows: dict[str, dict], seen: set[str]) -> None:
        """DAV: the items recorded as sent that their collection does not list (a server that took the PUT and
        dropped the object, or a copy deleted there since) are sent again, said in the log; one listing per
        collection. Not those another item of their collection shares the UID with (SAME_UID: a server that keeps
        one per UID keeps either), nor items the source no longer has."""
        if kind == MAIL or not hasattr(session, "missing_ours"):
            return
        by_target: dict[str, list[dict]] = {}
        for r in rows.values():
            if r["status"] != "ok" or not r["target"] or not r["hash"] or r["item_key"] not in seen:
                continue
            if any(isinstance(w, str) and w.startswith(SAME_UID) for w in db.jload(r.get("warnings"), []) or []):
                continue
            by_target.setdefault(r["target"], []).append(r)
        for target, group in by_target.items():
            self.check()
            try:
                missing = self._on_session(session, lambda: session.missing_ours(target, {r["hash"] for r in group}))
            except ConnectorError as e:
                self.log(f"Cannot list {target} to check the items already sent there: {e}", "warning")
                continue
            if not missing:
                continue
            gone = {m.casefold() for m in missing}
            again = [r for r in group if r["hash"].casefold() in gone]
            for r in again:
                self.set_item(r["id"], "pending")
                r["status"] = "pending"
            shown = ", ".join(f"'{r['hash']}'" for r in again[:10])
            self.log(f"Folder '{fkey}' -> {target}: {len(again)} item(s) recorded as sent are not on the target "
                     f"(dropped by the server or deleted there), sent again: {shown}"
                     + (f" and {len(again) - 10} more" if len(again) > 10 else ""), "warning")

    def _relocate(self, session, kind: str, fkey: str, rows: dict[str, dict], seen: set[str] | None, plan_name: str,
                  folder=None, listing=None, only_misplaced: bool = False) -> None:
        """DAV: the items an earlier run copied into another collection than the one the plan now gives their folder
        go to this one. `seen`: the keys the source lists (None: every row of the folder).

        In a collection the plan gives to ANOTHER folder of the source (the cards of "Contacts" in "Contacts
        suggérés"): moved (_move_misplaced), never left there, since no clean-up ever looks at a collection in use.

        In a collection no folder goes to any more (the second "Contacts" an earlier version created): each is first
        looked up in the new one by its resource name: one already there is left as it is, never written over; the
        others are copied. That the items were in the other collection is kept (davcleanup.record_moved): the end of
        the run deletes it once each of them is in the new one, if mccb created it and nothing else is in it.
        `only_misplaced` (the mirror): only the first case."""
        target = self.targets.get(PHASE_OF_KIND.get(kind, ""))
        if self.mode == "errors" or kind == MAIL or not getattr(target, "names_resources", False):
            return
        moved = [r for r in rows.values() if (seen is None or r["item_key"] in seen) and r["status"] == "ok"
                 and r["target"] and _ukey(r["target"]) != _ukey(plan_name)]
        if not moved:
            return
        plan = self.plans.get(PHASE_OF_KIND[kind]) or {}
        elsewhere = {_ukey(p.name) for fk, p in plan.items() if fk != fkey}
        misplaced = [r for r in moved if _ukey(r["target"]) in elsewhere]
        moved = [r for r in moved if _ukey(r["target"]) not in elsewhere]
        if misplaced:
            self._move_misplaced(session, kind, fkey, misplaced, plan_name, folder, listing)
        if not moved or only_misplaced:
            return
        was: dict[str, int] = {}
        for r in moved:
            was[r["target"]] = was.get(r["target"], 0) + 1
        names = getattr(target, "listed", None) or {}
        for old in was:  # before the rows forget it
            davcleanup.record_moved(self.account_id, self.pst_key, old, names.get(_ukey(old)), {fkey})
        for r in moved:
            db.ex("UPDATE items SET status='inflight', target=?, target_etag=NULL WHERE id=?", (plan_name, r["id"]))
            r["status"], r["target"] = "inflight", plan_name
        for old, n in was.items():
            name = names.get(_ukey(old))
            w = (f"collection_changed: {n} item(s) of '{fkey}' were copied by an earlier run into "
                 f"{f'{name!r} ' if name else ''}({old}); this folder now goes to {plan_name}: they are copied there "
                 f"too (those already there are left as they are). At the end of the run, that collection is deleted "
                 f"if mccb created it, each of them is then in {plan_name} and nothing else is in it; otherwise the log "
                 f"says why it is kept")
            self.log(w, "warning")
            self.report["warnings"].append(w)
            self.report.setdefault("dav_moved", []).append(
                {"folder": fkey, "from": old, "from_name": name, "to": plan_name, "items": n})
        self._resolve(session, kind, {r["item_key"]: r for r in moved})

    def _move_misplaced(self, session, kind: str, fkey: str, rows: list[dict], plan_name: str, folder=None,
                        listing=None) -> None:
        """The items of folder `fkey` recorded in a collection the plan gives to another folder (an earlier plan sent
        the default "Contacts" into the collection of "Contacts suggérés"): each goes where it belongs. It is written
        into `plan_name` (never over a resource of that name already there: one holding the same UID is taken as
        it), read back there, then deleted from the other collection, a copy of it kept under mirror-trash/ first,
        but only when mccb can show that copy is its own (_ours) and no item of the other collection's own folders
        uses the same resource. Otherwise it stays there too, said in the log. A server keeping one object per UID
        in the account (SmarterMail) refuses the write while the other copy is there: such a proven copy is moved
        as davcleanup does, deleted then written, and written back where it was if the new collection still
        refuses it. An item its collection no longer holds is sent again where it belongs. One line per
        collection."""
        phase = PHASE_OF_KIND[kind]
        target = self.targets[phase]
        listed = getattr(target, "listed", None) or {}
        word = MOVED_WORD.get(kind, "item(s)")
        to_name = listed.get(_ukey(plan_name)) or plan_name
        etags = {}
        ids = [r["id"] for r in rows]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for x in db.q(f"SELECT id, target_etag FROM items WHERE id IN ({','.join('?' * len(chunk))})",
                          tuple(chunk)):
                etags[x["id"]] = x["target_etag"]
        try:
            here = {n.casefold() for n in self._on_session(session, lambda: session.resources(plan_name))}
        except ConnectorError as e:
            if e.kind != ConnectorError.FOLDER_MISSING and "404" not in str(e):
                w = (f"misplaced: {len(rows)} {word} of '{fkey}' are in another collection than {plan_name}, which "
                     f"cannot be listed ({e}): not moved in this run")
                self.log(w, "warning")
                self.report["warnings"].append(w)
                return
            here = set()
        by_old: dict[str, list[dict]] = {}
        for r in rows:
            by_old.setdefault(r["target"], []).append(r)
        backup_dir = None
        for old, group in by_old.items():
            self.check()
            from_name = listed.get(_ukey(old)) or old
            try:
                res = self._on_session(session, lambda: session.resources(old))
            except ConnectorError as e:
                w = (f"misplaced: {len(group)} {word} of '{fkey}' are recorded in '{from_name}' ({old}), which "
                     f"cannot be listed ({e}): not moved in this run")
                self.log(w, "warning")
                self.report["warnings"].append(w)
                continue
            in_old = {n.casefold(): n for n in res}
            # resources of that collection the items of its own folders use too (same UID): never deleted
            mine = {r["id"] for r in group}
            shared = {x["hash"].casefold() for x in db.q(
                "SELECT id, hash, target FROM items WHERE account_id=? AND pst_key=? AND kind=? AND hash IS NOT NULL "
                "AND status IN ('ok','inflight','pending','error')", (self.account_id, self.pst_key, kind))
                if x["id"] not in mine and _ukey(x["target"] or "") == _ukey(old)}
            n = {"moved": 0, "copied": 0, "resent": 0, "failed": 0}
            why_kept: list[str] = []
            failed: list[str] = []
            for r in group:
                self.check()
                name = r["hash"]
                src = in_old.get(name.casefold())
                raw = None
                if src is not None:
                    try:
                        raw = self._on_session(session, lambda: session.read(old, src))
                    except ConnectorError as e:
                        n["failed"] += 1
                        failed.append(f"'{name}' could not be read ({e})")
                        continue
                if raw is None:  # not there (any more): written where it belongs by this run
                    db.ex("UPDATE items SET target=?, target_etag=NULL, status='pending', error=NULL WHERE id=?",
                          (plan_name, r["id"]))
                    r["status"], r["target"] = "pending", plan_name
                    n["resent"] += 1
                    continue
                proof = self._ours(phase, r, etags.get(r["id"]), old, src, res.get(src), raw, folder, listing)
                if proof and name.casefold() in shared:
                    proof = None
                    why_kept.append(f"'{name}' is also the copy of an item of that collection")
                elif not proof:
                    why_kept.append(f"'{name}' cannot be shown to be mccb's copy")
                uid = davfix.object_uid(raw)
                if name.casefold() in here:  # never written over: the same UID there is the same item
                    try:
                        have, err = self._on_session(session, lambda: session.read(plan_name, name)), None
                    except ConnectorError as e:
                        have, err = None, e
                    if have is None or davfix.object_uid(have) != uid:
                        n["failed"] += 1
                        failed.append(f"{plan_name} already holds another object named '{name}'"
                                      + (f" ({err})" if err else ""))
                        continue
                elif not proof:  # what is in the other collection may not be the item: sent from the source
                    db.ex("UPDATE items SET target=?, target_etag=NULL, status='pending', error=NULL WHERE id=?",
                          (plan_name, r["id"]))
                    r["status"], r["target"] = "pending", plan_name
                    n["copied"] += 1
                    continue
                deleted = False
                if name.casefold() not in here:
                    try:
                        self._on_session(session, lambda: session.put(plan_name, OutgoingItem(phase, raw, "",
                                                                                              name=name)))
                    except ConnectorError as e:
                        if e.kind != ConnectorError.REJECTED:
                            n["failed"] += 1
                            failed.append(f"'{name}' refused by {plan_name} ({e})")
                            continue
                        # one object per UID in the account (SmarterMail): its copy in `old` keeps it out
                        backup_dir = self._backup_misplaced(phase, old, src, raw) or backup_dir
                        why = self._swap(session, phase, old, src, plan_name, name, raw)
                        if why:
                            n["failed"] += 1
                            failed.append(why)
                            continue
                        deleted = True
                    try:
                        back, err = self._on_session(session, lambda: session.read(plan_name, name)), None
                    except ConnectorError as e:
                        back, err = None, e
                    if back is None or davfix.object_uid(back) != uid:
                        n["failed"] += 1
                        failed.append(f"'{name}' written into {plan_name} but not read back there"
                                      + (f" ({err})" if err else "") + ": left where it was too")
                        continue
                    here.add(name.casefold())
                if proof and not deleted:
                    backup_dir = self._backup_misplaced(phase, old, src, raw) or backup_dir
                    try:
                        self._on_session(session, lambda: session.delete(old, src))
                        deleted = True
                    except ConnectorError as e:
                        why_kept.append(f"'{name}' could not be deleted from it ({e})")
                db.ex("UPDATE items SET target=?, target_etag=?, status='ok', error=NULL, job_id=?, updated_at=? "
                      "WHERE id=?", (plan_name, session.written_version(plan_name, name), self.job_id, time.time(),
                                     r["id"]))
                r["status"], r["target"] = "ok", plan_name
                n["moved" if deleted else "copied"] += 1
            if n["moved"]:
                self.log(f"{fkey}: {n['moved']} {word} moved from '{from_name}' to '{to_name}' where they belong"
                         + (f" (a copy of each is kept in {backup_dir})" if backup_dir else ""))
            if n["resent"]:
                self.log(f"{fkey}: {n['resent']} {word} recorded in '{from_name}' are not there: sent to "
                         f"'{to_name}' where they belong")
            if n["copied"]:
                shown = "; ".join(why_kept[:5]) + (f"; and {len(why_kept) - 5} more" if len(why_kept) > 5 else "")
                w = (f"misplaced: {n['copied']} {word} of '{fkey}' recorded in '{from_name}' ({old}) now go to "
                     f"'{to_name}' where they belong, and their copy in '{from_name}' is left as it is: {shown}. "
                     "Delete them there by hand if they are not wanted in it")
                self.log(w, "warning")
                self.report["warnings"].append(w)
            if n["failed"]:
                shown = "; ".join(failed[:5]) + (f"; and {len(failed) - 5} more" if len(failed) > 5 else "")
                w = (f"misplaced: {n['failed']} {word} of '{fkey}' recorded in '{from_name}' ({old}) not moved to "
                     f"'{to_name}': {shown}")
                self.log(w, "warning")
                self.report["warnings"].append(w)
            self.report.setdefault("dav_misplaced", []).append(
                {"folder": fkey, "from": old, "from_name": listed.get(_ukey(old)), "to": plan_name,
                 "to_name": listed.get(_ukey(plan_name)), **n})

    def _ours(self, phase: str, row: dict, recorded: str | None, old: str, name: str, etag: str | None, raw: bytes,
              folder, listing) -> str | None:
        """How mccb knows the object `name` of collection `old` is the copy it wrote for this row (None: it cannot):
        the etag of its write is still the object's; or mccb created that collection and named the object after
        its UID (dav.uid_name); or the object is the very one the source holds."""
        from ..connectors.dav import made_by_mccb, uid_name
        if recorded and not recorded.startswith("!") and etag and _etag(recorded) == _etag(etag):
            return "etag"
        if made_by_mccb(old) and (uid_name(raw, DAV_EXT[phase]) or "").casefold() == name.casefold():
            return "uid"
        it = (listing or {}).get(row["item_key"])
        if folder is not None and it is not None:
            try:
                got = self._on_source(lambda: self.source.fetch(folder, it,
                                                                import_id_of(self.pst_key, row["item_key"])))
            except ConnectorError:
                got = None
            if got is not None and mm.same_object(got.raw, raw):
                return "same"
        return None

    def _backup_misplaced(self, phase: str, old: str, name: str, raw: bytes) -> str | None:
        try:
            return str(Path(mm.backup_copy(self.job_id, phase, _ukey(old) + name, raw)).parent)
        except OSError as e:
            self.log(f"No copy of '{name}' of {old} could be kept ({e})", "warning")
            return None

    def _swap(self, session, phase: str, old: str, src: str, dst: str, name: str, raw: bytes) -> str | None:
        """davcleanup's move: deleted from `old`, written into `dst`, written back into `old` when `dst` still
        refuses it. None when moved, else why not."""
        try:
            self._on_session(session, lambda: session.delete(old, src))
        except ConnectorError as e:
            return f"'{name}' could not be deleted from {old} to be written into {dst} ({e})"
        breaker = getattr(self.targets[phase], "breaker", None)
        if breaker is not None:
            breaker.ok(dst)  # its refusal was caused by the copy just deleted
        try:
            session.ensure()
            session.put(dst, OutgoingItem(phase, raw, "", name=name))
        except ConnectorError as e:
            try:
                self._on_session(session, lambda: session.restore(old, src, raw))
            except ConnectorError as e2:
                msg = f"'{name}' could not be written into {dst} ({e}) nor back into {old} ({e2})"
                self.log(msg, "error")
                self.problems.append(msg)
                return msg
            return f"{dst} still refuses '{name}' once its copy in {old} is deleted ({e}): written back there"
        return None

    def _list_folder(self, session, f, kind: str, fi: int, plan_name: str) -> list:
        """Entries (sort value, key, folder index, item) of a folder still to migrate."""
        fkey = folder_key(f.path)
        if self.mode in ("mirror", "fill"):  # listed and judged by the mirror or fill analysis already
            entries = self._mirror_entries.get((kind, fkey), [])
            self.log(f"Folder '{fkey}' -> {plan_name}: {len(entries)} "
                     + ("new item(s) to add (mirror)" if self.mode == "mirror" else "missing item(s) to write"))
            return entries
        rows = self._rows(kind, fkey, f.path)
        self._resolve(session, kind, rows)
        self.current_folder = f"Listing {fkey}"
        self.flush()
        partial = False  # delta: the listing holds what changed, not the whole folder
        if self.mode == "delta" and self._incremental:
            ckey = f"delta:{self.account_id}:{self.pst_key}:{fkey}"
            ch = self._on_source(lambda: self.source.changed_since(f, db.kv_get(ckey)))
            listing, partial = ch.items, not ch.reset
            if ch.cursor:
                self._cursors[ckey] = ch.cursor
        else:
            listing = self._on_source(lambda: list(self.source.iter_items(f)))
        if not partial:
            self.totals[kind] += len(listing) - int(f.count or 0)
            f.count = len(listing)
            if kind == MAIL:  # the flags of the whole folder, for the copies already on the target (_repair_flags)
                self._src_flags[fkey] = {it.key: it.flags for it in listing if flags_to_add(it.flags, ())}
                self._src_flags_at[fkey] = time.monotonic()
        if self._sizing is not None:  # size of the mail at the source, from this listing (see _run_phase)
            if partial or any(it.size is None for it in listing):
                self._sizing = None
            else:
                self._sizing[0] += sum(it.size for it in listing)
                self._sizing[1] += len(listing)
        seen = {it.key for it in listing}
        # rows of keys the source no longer lists: the same messages may be back under other keys (UIDVALIDITY)
        orphans: dict[str, list[dict]] = {}
        for r in rows.values():
            if not partial and r["item_key"] not in seen and r["source_ref"]:
                orphans.setdefault(r["source_ref"], []).append(r)
        self._relocate(session, kind, fkey, rows, seen, plan_name, f, {it.key: it for it in listing})
        if not partial:
            self._recheck_sent(session, kind, fkey, rows, seen)
        entries = []
        filtered: dict[str, list[tuple]] = {}
        for it in listing:
            r = rows.get(it.key)
            old = None
            if r is None and it.alt_key and orphans.get(it.alt_key):
                old = r = orphans[it.alt_key].pop()
            if not self.wants(r):
                continue
            if old is not None:  # processed again under its new key (an `ok` one was never wanted)
                db.ex("DELETE FROM items WHERE id=? AND status<>'ok'", (old["id"],))
            if self.policy.has_filters and kind != "contact":
                why = self.policy.reason(it.date, it.size if kind == "mail" else None)
                if why:
                    filtered.setdefault(why, []).append((it.key, fkey, it.size, None, it.alt_key))
                    continue
            ts = it.date.timestamp() if it.date is not None else None
            entries.append((-ts if ts is not None else ordering.NO_DATE, it.key, fi, it))
        for why, group in filtered.items():
            self._mark_filtered(kind, group, why)
        # gone from the source before being written: nothing left to wait for
        if not partial:
            for group in orphans.values():
                for r in group:
                    if r["status"] in ("pending", "inflight"):
                        self.set_item(r["id"], "skipped", GONE_AT_SOURCE)
            for r in rows.values():
                if r["item_key"] not in seen and not r["source_ref"] and r["status"] in ("pending", "inflight"):
                    self.set_item(r["id"], "skipped", GONE_AT_SOURCE)
        self.log(f"Folder '{fkey}' -> {plan_name}: {len(listing)} item(s)"
                 + (" changed since the previous pass" if partial else "") + f", {len(entries)} to migrate")
        return entries

    def _run_phase(self, phase: str) -> None:
        self.set_phase(phase)
        kind = CARRIED[phase]
        target = self.targets[phase]
        plan = self.plans[phase]
        session = target.session()
        pool = None
        try:
            folders = [f for f in self.folders if f.kind == phase]
            uncreated: set[str] = set()  # DAV collections still to create: only once their folder has items
            for f in folders:
                fk = folder_key(f.path)
                if plan[fk].label:
                    uncreated.add(fk)
                else:
                    self._ensure_folder(session, phase, plan, fk)
            parallel = CAP_PARALLEL in target.capabilities
            pool = TargetPool(target, self.connections if parallel else 1, self._should_stop)
            pool.limiter = self._limiter
            self._tune_t0 = None
            entries: list = []
            todo = [f for f in folders if self._folder_has_work(kind, f)]
            # every mail folder listed in full: the size of the mail at the source comes for free
            whole = phase == MAIL and len(todo) == len(folders) and self.mode not in ("mirror", "fill")
            self._sizing = [0, 0] if whole else None
            for f in todo:
                self.check()
                fk = folder_key(f.path)
                try:
                    listed = self._list_folder(session, f, kind, self._folder_index(f), plan[fk].name)
                except ConnectorError as e:
                    raise JobFailed(f"Source ({self.source_kind}): {e}") from e
                if fk in uncreated and listed:
                    uncreated.discard(fk)
                    self._ensure_folder(session, phase, plan, fk)
                elif fk in uncreated and not f.count:
                    self.log(f"Folder '{fk}': nothing to copy, the collection '{plan[fk].label}' is not created")
                if fk in self.folder_errors:
                    for _sv, key, _fi, it in listed:
                        self.upsert_item(kind, key, fk, "error", target=plan[fk].name, error=self.folder_errors[fk],
                                         source_ref=it.alt_key)
                    continue
                entries.extend(listed)
            if self._sizing is not None:
                mailbox_size.store(self.account_id, MailboxSize(self._sizing[0], self._sizing[1]), self.pst_key)
                self._sizing = None
            entries.sort(key=lambda e: (e[0], e[1]))
            self._warn_quota(phase, entries)
            self.current_folder = None
            now = time.time()  # items/s and ETA measure the migration, not the listing
            self._rate_window = [(now, sum(p["done"] for p in self.progress.values()), self._bytes_done)]
            entries.reverse()  # pop() = next entry, memory released as the job progresses
            while entries:
                _sv, key, fi, it = entries.pop()
                self.check()
                self._handle_results(pool.drain())
                self._tune_tick(pool)
                self._migrate_item(self.folders[fi], kind, phase, key, it, plan, pool)
            self._wait_pool(pool)
            self._say_not_sent(target)
            if self._deferred:  # items waiting for the write of another item of the same resource name
                waiting, self._deferred = self._deferred, []
                self._deferring = True
                try:
                    for df, dkind, dphase, dkey, dit in waiting:
                        self.check()
                        self._migrate_item(df, dkind, dphase, dkey, dit, plan, pool)
                    self._wait_pool(pool)
                finally:
                    self._deferring = False
                self._say_not_sent(target)
            self._mark()
            self.check()
            # everything listed is now recorded: the next delta pass may start from these cursors
            for ckey, cursor in self._cursors.items():
                db.kv_set(ckey, cursor)
            self._cursors.clear()
            # one check per target folder: several source folders may share it (e.g. one default collection)
            shared: dict[str, list[str]] = {}
            for f in folders:
                fk = folder_key(f.path)
                if fk not in self.folder_errors and not (fk in uncreated and not f.count):  # empty, never created
                    shared.setdefault(plan[fk].name, []).append(fk)
            for target_name, fks in shared.items():
                self._check_target(session, phase, fks, target_name)
        finally:
            if pool is not None:
                try:
                    self._wait_pool(pool)
                finally:
                    pool.close()  # waits for all threads: nothing written after the phase ends
                    try:
                        self._handle_results(pool.drain())
                    except JobFailed:
                        pass
            session.close()
        self.current_folder = None
        self.flush(force=True)

    def _ensure_folder(self, session, phase: str, plan: dict, fk: str) -> None:
        """The target folder of `fk` exists (created when it has to be). Refused: a folder error, said once, and its
        items are in error with that reason; never put in another collection (the separation of the source is
        kept). Any other failure ends the job."""
        p = plan[fk]
        try:
            if p.label:  # a DAV collection to create under the name of the source folder
                self._on_session(session, lambda: session.ensure_folder(p.name, p.flag, label=p.label))
            else:
                self._on_session(session, lambda: session.ensure_folder(p.name, p.flag))
        except ConnectorError as e:
            if e.kind != ConnectorError.REJECTED:
                raise JobFailed(f"Target ({phase}): {e}") from e
            if p.label:
                what = COLLECTIONS.get(phase, "collections")
                self.folder_errors[fk] = (f"the target refuses to create {what}: create '{p.label}' in the webmail "
                                          f"then rerun ({e})")
            else:  # refused: only the items of this folder are in error, the mailbox continues
                self.folder_errors[fk] = f"folder '{p.name}' not created: {e}"
            self.log(f"Folder '{fk}': {self.folder_errors[fk]}", "error")
            return
        renamed = (getattr(session, "renamed", None) or {}).get(p.name)
        if renamed:
            self.log(f"Folder '{fk}': the target refused the name '{p.label}', the collection is named '{renamed}'",
                     "warning")

    def _say_not_sent(self, target) -> None:
        """One line per collection whose items were not sent because it refused every one before them."""
        breaker = getattr(target, "breaker", None)
        for coll, n, why in breaker.summary() if breaker is not None else []:
            msg = (f"{n} item(s) for {coll} not sent: the collection refused every item in a row while it answers "
                   f"(last refusal: {why}). They are in error: rerun once the cause is fixed")
            self.log(msg, "error")
            self.report["warnings"].append(msg)

    def _handle_results(self, results) -> None:
        """Items a DAV target did not send (NOT_SENT): in error without a line each (_say_not_sent says it once).
        Written with a note (a second form of the object): the note is logged and kept with the item."""
        rest = []
        for r in results:
            if not r.ok and r.msg.startswith(PRESENT_ON_TARGET):  # fill missing: there already, never written over
                self._inflight_bytes.pop(r.item_id, None)
                why = r.msg[len(PRESENT_ON_TARGET):]
                self.set_item(r.item_id, "skipped", f"{FILL_PRESENT} ({why})"[:2000])
                self._item_log(f"Item {r.item_id}: {why}", "info")
                continue
            if not r.ok and r.msg.startswith(NOT_SENT):
                self._inflight_bytes.pop(r.item_id, None)
                self.set_item(r.item_id, "error", f"[{r.kind}] {r.msg[len(NOT_SENT):]}")
                continue
            if r.ok and r.note:
                row = db.q1("SELECT warnings, subject FROM items WHERE id=?", (r.item_id,))
                notes = (db.jload(row["warnings"], []) or []) if row else []
                db.ex("UPDATE items SET warnings=? WHERE id=?", (db.jdump([*notes, r.note]), r.item_id))
                self._item_log(f"Item {r.item_id} ('{row['subject'] if row else ''}'): {r.note}", "warning")
            rest.append(r)
        super()._handle_results(rest)

    def _warn_quota(self, phase: str, entries: list) -> None:
        free = getattr(self, "_free_bytes", None)
        if phase != MAIL or free is None:
            return
        need = sum(e[3].size or 0 for e in entries)
        if need > free:
            w = f"quota: {free // 2**20} MB free for {need // 2**20} MB to migrate, risk of exceeding"
            self.report["warnings"].append(w)
            self.log(w, "warning")

    def _dav_name(self, phase: str, import_id: str, got) -> str:
        """The resource name an event, task or contact is written under (its UID, else a digest of its import id)."""
        digest = hashlib.sha256(import_id.encode("utf-8")).hexdigest()[:32]
        return got.name or self.targets[phase].resource_name(got.raw, f"{digest}.{DAV_EXT[phase]}")

    def _migrate_item(self, f, kind: str, phase: str, key: str, it, plan: dict, pool: TargetPool) -> None:
        fkey = folder_key(f.path)
        self.current_folder = fkey
        target = plan[fkey].name
        import_id = import_id_of(self.pst_key, key)
        if self.source.native_code:
            self._mark(kind, fkey, it.index, key)  # a crash here marks this item, the resume goes on after it
        else:
            crash.maybe_delay()
        try:
            got = self._on_source(lambda: self.source.fetch(f, it, import_id))
        except (PauseRequested, StopRequested, JobFailed):
            raise
        except Exception as e:  # noqa: BLE001 - reported per item
            err = as_connector_error(e)
            if err.kind in (ConnectorError.AUTH, ConnectorError.CONFIG):
                raise JobFailed(f"Source ({self.source_kind}): {err}") from e
            self.upsert_item(kind, key, fkey, "error", target=target, error=f"source: {err}"[:2000],
                             source_ref=it.alt_key)
            self.log(f"Cannot read ({fkey}, {key}): {err}", "error")
            if err.retryable:
                self.source_errors += 1
                if self.source_errors >= MAX_SOURCE_ERRORS:
                    raise JobFailed(f"Source ({self.source_kind}) unavailable: {err}") from e
            return
        self.source_errors = 0
        if got is None:
            self.upsert_item(kind, key, fkey, "skipped", target=target, error="nothing to migrate at the source",
                             source_ref=it.alt_key)
            return
        date = got.internal_date
        if date is not None and date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        if kind == MAIL:
            raw, name = stamp_import_id(got.raw, import_id), None
            mark = norm_hash(raw)
        else:
            raw, name = got.raw, self._dav_name(phase, import_id, got)
            mark = name  # as on the PST path: the hash column of a DAV item is its resource name
            other = None
            if getattr(self.targets[phase], "names_resources", False):  # the name IS the item there (DAV)
                other = db.q1("SELECT folder, hash, status, target_etag FROM items WHERE account_id=? AND pst_key=? AND kind=? "
                              "AND target=? AND hash=? COLLATE NOCASE AND status IN ('ok','inflight') "
                              "AND NOT (folder=? AND item_key=?) ORDER BY status='ok' DESC LIMIT 1",
                              (self.account_id, self.pst_key, kind, target, name, fkey, key))
                if other is not None and other["status"] != "ok":
                    if not self._deferring:
                        # its write is still in progress: this one waits for it (after the pool is drained)
                        self._deferred.append((f, kind, phase, key, it))
                        return
                    other = None  # that write did not succeed: this one is written itself
            if other is not None:
                # the resource is already the copy of another item (same UID in two source folders): never written
                # over; both rows carry it, the mirror deletes it only when both go (mirror.py, shared resources)
                row_id = self.upsert_item(kind, key, fkey, "ok", target=target, subject=got.subject,
                                          hash=other["hash"], size=len(raw), source_ref=it.alt_key,
                                          version=mm.version_of(phase, it), src_ref=mm.ref_json(it.ref))
                db.ex("UPDATE items SET target_etag=? WHERE id=?", (other["target_etag"], row_id))  # one resource
                w = (f"shared_resource: '{got.subject}' ({fkey}) has the resource name '{name}' of an item of "
                     f"'{other['folder']}' in {target}: not written over it, one copy for both")
                self.report["warnings"].append(w)
                self.log(w, "warning")
                return
        if self._size_gate(kind, key, fkey, len(raw), got.subject, target, it.alt_key):
            return
        notes = list(got.warnings or [])
        if kind != MAIL and getattr(self.targets[phase], "names_resources", False):
            uid = davfix.object_uid(raw)
            seen = self._uids.setdefault((_ukey(target), uid), (name, got.subject)) if uid else None
            if seen is not None and seen[0].casefold() != name.casefold():
                # two objects of one UID under two names: a server that keeps one per UID keeps only one of them
                notes.append(f"{SAME_UID}UID '{uid}' also has '{seen[1]}' ({seen[0]}) in this collection: the "
                             "server may keep only one of them")
        warnings = db.jdump(notes) if notes else None
        if notes:
            self.log(f"Warning '{got.subject}': {', '.join(notes)}", "warning")
        item_id = self.upsert_item(kind, key, fkey, "inflight", target=target, subject=got.subject, hash=mark,
                                   size=len(raw), warnings=warnings, source_ref=it.alt_key,
                                   version=mm.version_of(phase, it), src_ref=mm.ref_json(it.ref))
        if kind != MAIL:  # the etag of an earlier write no longer says anything about this one
            db.ex("UPDATE items SET target_etag=NULL WHERE id=? AND target_etag IS NOT NULL", (item_id,))
        self._submit(pool, TargetTask(item_id, target, raw, list(got.flags), date, len(raw), import_id, kind=phase,
                                      name=name))

    # ------------------------------------------------------------ fill missing (docs/fill-missing.md)
    def _fill_state(self) -> tuple["fill.Options", bool]:
        state = fill.state_of(self.job)
        return fill.Options.of(state.get("options")), bool(state.get("dry_run", True))

    def _fill_dry(self) -> bool:
        """A fill missing dry run: nothing may be written anywhere, nor created on the target."""
        return self.mode == "fill" and self._fill_state()[1]

    def _fill_root(self) -> str | None:
        """The folder an apply job of fill missing writes the mail below (None: the folders it maps to)."""
        if self.mode != "fill":
            return None
        opts, dry = self._fill_state()
        return opts.recovered_folder if opts.into == "recovered" and opts.recovered_folder else None

    def _run_fill(self, phases: list[str]) -> bool:
        """Lists what the target holds (index, read only), reads the same keys at the source, records what is missing
        (fill_missing). Dry run: stops there and returns False, nothing written anywhere. Apply: writes the missing
        items through the normal pipeline, returns True. Never deletes or changes an item of the target."""
        opts, dry = self._fill_state()
        after, before = fillmatch.parse_day(opts.after), fillmatch.parse_day(opts.before)
        stats = {p: fill.counters() for p in phases}
        state = {"options": opts.view(), "dry_run": dry, "kinds": stats, "folders": [], "notes": [],
                 "incomplete": [], "target_folders": {}, "started_at": time.time()}
        given = fill.state_of(self.job)
        # an apply of a reviewed dry run: only the items ticked there are written (fill_selected), weak matches ticked
        # are written all the same (forced). None: every missing item
        self._fill_only, self._fill_force = fill.selection_of(given)
        if given.get("selection"):
            state["selection"] = given["selection"]
            self.log(f"Only the {len(self._fill_only or ())} item(s) selected on the dry run of job "
                     f"{given['selection'].get('from_job')} may be written"
                     + (f", {len(self._fill_force)} of them found present by a weaker rule and written all the same"
                        if self._fill_force else ""))
        if given.get("pst_id"):  # compared with another file than the mailbox's own: kept for a rerun, an apply
            state.update(pst_id=given["pst_id"], pst=given.get("pst"))
            self.log(f"Compared with the file {(given.get('pst') or {}).get('filename')!r} (id {given['pst_id']}), not "
                     "the source of the mailbox")
        if opts.into == "recovered" and any(p != MAIL for p in phases):
            state["notes"].append("recovered folder: calendars and contacts go to the collections they map to")
        self.report["fill"] = state
        db.ex("DELETE FROM fill_missing WHERE job_id=?", (self.job_id,))
        fill.save(self.job_id, state)
        self.log("Fill missing" + (" (dry run: nothing is written)" if dry else "") + ": "
                 + ("present anywhere in the target counts" if opts.scope == "mailbox" else
                    "only the folder each one maps to counts")
                 + (f", dated from {opts.after}" if opts.after else "") + (f", dated before {opts.before}" if opts.before else ""))
        sessions: dict = {}
        try:
            for p in phases:
                s = self.targets[p].session()
                if dry:
                    s = FillReadOnly(s)
                self._on_session(s, s.ensure)
                sessions[p] = s
            for p in phases:  # what an earlier apply left inflight may be on the target already: settled first
                for f in [f for f in self.folders if f.kind == p]:
                    self._resolve(sessions[p], CARRIED[p], self._rows(CARRIED[p], folder_key(f.path), f.path))
            indexes = self._fill_index(phases, sessions, opts, state, dry)
            self._fill_compare(phases, indexes, opts, after, before, stats, state, dry)
        finally:
            for s in sessions.values():
                s.close()
            fill.save(self.job_id, state)
        for p in phases:
            st = stats[p]
            self.log(f"Fill missing {p}: {st['source']} at the source, {st['present']} present on the target, "
                     f"{st['missing']} missing" + (f", {st['filtered']} left out by the dates or filters"
                                                   if st["filtered"] else "")
                     + (f", {st['skipped']} left out (given up by an earlier run)" if st["skipped"] else "")
                     + (f", {st['unreadable']} unreadable at the source" if st["unreadable"] else "")
                     + (" (present by " + ", ".join(f"{k} {v}" for k, v in sorted(st["by"].items())) + ")"
                        if st["by"] else ""))
            if st["unreadable"]:
                self.problems.append(f"fill missing: {st['unreadable']} {p} item(s) unreadable at the source")
        if state["incomplete"]:
            msg = ("Fill missing: comparison incomplete, these target folders could not be listed and what they hold "
                   "is not counted: " + ", ".join(f"{x['folder']} ({x['kind']})" for x in state["incomplete"][:10])
                   + (f" and {len(state['incomplete']) - 10} more" if len(state["incomplete"]) > 10 else "")
                   + ". Items listed as missing may be there: an apply refuses to run until they can be listed")
            self.log(msg, "warning")
            self.problems.append(msg)
        if dry:
            state["finished_at"] = time.time()
            fill.save(self.job_id, state)
            return False
        for p in phases:  # progress of an apply: what this mailbox already had done plus what is written now
            kind = CARRIED[p]
            done = db.q1("SELECT COUNT(*) n FROM items WHERE account_id=? AND pst_key=? AND kind=? AND status IN "
                         "('ok','skipped',?)", (self.account_id, self.pst_key, kind, pol.FILTERED))["n"]
            self.totals[kind] = done + stats[p]["missing"]
            if hasattr(self.targets[p], "add_only"):  # DAV: a resource already there is never written over
                self.targets[p].add_only = True
        try:
            for p in phases:
                if stats[p]["missing"]:
                    self._run_phase(p)
        finally:
            self._fill_outcome(phases, stats)
            state["finished_at"] = time.time()
            fill.save(self.job_id, state)
        return True

    def _fill_index(self, phases: list[str], sessions: dict, opts, state: dict, dry: bool) -> dict:
        """{phase: {target folder or "*": fillmatch.Index}}: every folder of the target (scope mailbox) or the folder
        each source folder maps to (scope folder, with the mapping of a normal run, never the recovered folder).
        A folder that cannot be listed in full fails an apply (its items would be written again); a dry run goes on
        and says the comparison is incomplete (state["incomplete"])."""
        self.set_phase("index")
        out: dict[str, dict] = {}
        for p in phases:
            s = sessions[p]
            folders = [f for f in self.folders if f.kind == p]
            if opts.scope == "mailbox":
                try:
                    names = self._on_session(s, lambda: s.index_folders(p))
                except ConnectorError as e:
                    raise JobFailed(f"Target ({p}): cannot list its folders: {e}") from e
                idx = fillmatch.Index(tolerance=opts.tolerance)
                out[p] = {"*": idx}
                groups = {name: idx for name in names}
            else:
                if p == MAIL:
                    plan = self._on_session(s, lambda: foldermap.plan_mapped(s.plan_folders, folders,
                                                                             self.policy.mapper()))
                else:
                    plan = self.plans.get(p) or {}
                self._fill_compare_plan[p] = {fk: fp.name for fk, fp in plan.items()}
                out[p] = {}
                groups = {}
                for name in sorted({fp.name for fp in plan.values()}):
                    groups[name] = out[p].setdefault(name, fillmatch.Index(tolerance=opts.tolerance))
            counts = {}
            for name, idx in groups.items():
                self.check()
                self.current_folder = f"Indexing {name}"
                self.flush()
                try:
                    entries = self._on_session(s, lambda: s.index(name, p))
                except ConnectorError as e:
                    if e.kind in (ConnectorError.AUTH, ConnectorError.CONFIG) or e.retryable:
                        raise JobFailed(f"Target ({p}): cannot list '{name}': {e}") from e
                    if not dry:
                        raise JobFailed(f"Target ({p}): cannot list '{name}' in full ({e}): nothing is written, "
                                        "since what it holds would be written again. Run a dry run to see which "
                                        "folders cannot be listed") from e
                    self.log(f"Target folder '{name}' not listed ({e}): what it holds is not counted, the "
                             "comparison is incomplete", "warning")
                    state["incomplete"].append({"kind": p, "folder": name, "error": str(e)[:500]})
                    continue
                idx.extend(entries)
                counts[name] = len(entries)
            state["target_folders"][p] = {"folders": len(counts), "items": sum(counts.values())}
            self.log(f"Target {p}: {sum(counts.values())} item(s) indexed in {len(counts)} folder(s)")
        self.current_folder = None
        return out

    def _fill_compare(self, phases: list[str], indexes: dict, opts, after, before, stats: dict, state: dict,
                      dry: bool) -> None:
        """Every source item of a kind is read first, then compared by the ids both sides share (import id,
        Message-ID, UID, resource name), then the rest by their content: a weak match never takes the target item a
        source item of the same id stands for."""
        self.set_phase("compare")
        for p in phases:
            kind = CARRIED[p]
            plan = self.plans.get(p) or {}
            work = []
            for f in [f for f in self.folders if f.kind == p]:
                self.check()
                fk = folder_key(f.path)
                self.current_folder = f"Comparing {fk}"
                self.flush()
                if opts.scope == "mailbox":
                    idx = indexes[p]["*"]
                else:
                    name = (self._fill_compare_plan.get(p) or {}).get(fk)
                    idx = indexes[p].get(name) or fillmatch.Index(tolerance=opts.tolerance)
                target = plan[fk].name if fk in plan else None
                fst = {"kind": p, "folder": fk, "target": target, "source": 0, "present": 0, "missing": 0,
                       "filtered": 0, "skipped": 0, "unreadable": 0}
                try:
                    listing = self._on_source(lambda: list(self.source.iter_items(f)))
                except ConnectorError as e:
                    raise JobFailed(f"Source ({self.source_kind}): {e}") from e
                cands = self._fill_read(f, p, kind, fk, listing, after, before, stats[p], fst)
                work.append((f, fk, idx, target, fst, cands))
            for _f, _fk, idx, target, _fst, cands in work:  # by an id both sides share
                for c in cands:
                    c.why = self._fill_strong(c, idx, target)
            for _f, _fk, idx, _target, _fst, cands in work:  # the rest by their content, one to one
                for c in cands:
                    if not c.why:
                        c.why = idx.match_weak(c.entry)
            for f, fk, _idx, target, fst, cands in work:
                self._fill_settle(f, p, kind, fk, target, cands, stats[p], fst, dry)
                state["folders"].append(fst)
                if len(state["folders"]) % 20 == 0:
                    fill.save(self.job_id, state)
        self.current_folder = None

    def _fill_comparable(self, r: dict | None) -> bool:
        """An item with this row is compared with the target: no row, one to write still, one written already (it
        may be gone from the target since), one found present or filtered out by an earlier fill run (the target and
        the dates may have changed). Not: a row an earlier run gave up (a crash of the native library, refused for
        its size, not migrated with its folder...), counted apart."""
        if r is None or r["status"] in ("ok", pol.FILTERED):
            return True
        if r["status"] == "skipped" and (r.get("error") or "").startswith(FILL_PRESENT):
            return True
        return self.wants(r)

    def _fill_read(self, f, p: str, kind: str, fk: str, listing: list, after, before, st: dict,
                   fst: dict) -> list["_FillCand"]:
        """The items of a source folder to compare, with their keys (header fields, or the item read)."""
        rows = self._rows(kind, fk, f.path)
        todo = []
        for it in listing:
            st["source"] += 1
            fst["source"] += 1
            r = rows.get(it.key)
            if not self._fill_comparable(r):  # given up by an earlier run: not a source problem, not compared
                st["skipped"] += 1
                fst["skipped"] += 1
                continue
            if kind != "contact":
                ts = it.date.timestamp() if it.date is not None else None
                if fillmatch.outside(ts, after, before) or (
                        self.policy.has_filters and self.policy.reason(it.date, it.size if kind == MAIL else None)):
                    st["filtered"] += 1
                    fst["filtered"] += 1
                    continue
            todo.append(it)
        heads: dict[str, bytes] = {}
        if p == MAIL and todo:
            for i in range(0, len(todo), 200):
                chunk = todo[i:i + 200]
                self.check()
                try:
                    got = self._on_source(lambda: self.source.header_fields(f, chunk))
                except ConnectorError as e:
                    if e.kind in (ConnectorError.AUTH, ConnectorError.CONFIG):
                        raise JobFailed(f"Source ({self.source_kind}): {e}") from e
                    got = None
                if got is None:
                    break  # this source cannot: each item is read with fetch()
                heads.update(got)
        names = p != MAIL and getattr(self.targets[p], "names_resources", False)
        out = []
        for it in todo:
            self.check()
            import_id = import_id_of(self.pst_key, it.key)
            raw, name = heads.get(it.key), None
            if raw is None:
                got = self._fill_fetch(f, kind, fk, it, import_id)
                raw = got.raw if got is not None else None
                if raw is not None and names:
                    name = self._dav_name(p, import_id, got)
            entry = fillmatch.entry_from_item(fk, p, raw) if raw is not None else None
            if entry is None:
                st["unreadable"] += 1
                fst["unreadable"] += 1
                continue
            cand = _FillCand(it, entry, rows.get(it.key), import_id, name)
            cand.size = it.size if it.size is not None else (len(raw) if it.key not in heads else None)
            if p == MAIL:
                cand.to, cand.attachments = fill.list_fields(raw, it.key not in heads)
            out.append(cand)
        if self.source.native_code:
            self._mark()
        return out

    @staticmethod
    def _fill_strong(c: "_FillCand", idx, target: str | None) -> str | None:
        if idx.has_import_id(c.import_id):  # written by mccb (an earlier apply, a migration) and still there
            return fillmatch.BY_MIGRATED if c.row is not None and c.row["status"] == "ok" else fillmatch.BY_IMPORT_ID
        why = idx.match_strong(c.entry)
        if why:
            return why
        if c.name and idx.has_name(target, c.name):  # a PUT of its name would land on that resource
            return fillmatch.BY_RESOURCE
        return None

    def _fill_settle(self, f, p: str, kind: str, fk: str, target: str | None, cands: list, st: dict, fst: dict,
                     dry: bool) -> None:
        """Counts and records the outcome of the comparison of a folder; an apply queues the missing items."""
        out = []
        only, force = getattr(self, "_fill_only", None), getattr(self, "_fill_force", None) or set()
        for c in cands:
            it, entry, r = c.item, c.entry, c.row
            when = entry.date if entry.date is not None else (it.date.timestamp() if it.date is not None else None)
            listed = (it.key, when, entry.sender, entry.label)
            extra = (c.to, c.size, c.attachments)
            key = (p, fk, it.key)
            forced = bool(c.why) and c.why in fillmatch.WEAK and not dry and key in force
            if c.why and not forced:
                self._fill_present(st, fst, c.why)
                if c.why in fillmatch.WEAK:  # no id both sides share: listed, for a check by eye
                    out.append((self.job_id, p, fk, target, *listed, fill.WEAK_STATUS[c.why], *extra, 0))
                if not dry and r is not None and r["status"] in ("pending", "inflight", "error"):
                    # left unfinished by an earlier run, on the target meanwhile: never written again
                    self.set_item(r["id"], "skipped", f"{FILL_PRESENT} ({c.why})")
            elif not dry and only is not None and key not in only:
                # missing, but not ticked on the dry run that was reviewed: listed, never written
                st["not_selected"] = st.get("not_selected", 0) + 1
                out.append((self.job_id, p, fk, target, *listed, fill.NOT_SELECTED, *extra, 0))
            else:
                st["missing"] += 1
                fst["missing"] += 1
                if forced:
                    st["forced"] = st.get("forced", 0) + 1
                out.append((self.job_id, p, fk, target, *listed, "missing", *extra, int(forced)))
                if not dry:  # written by the normal pipeline (an existing row of the item is reused)
                    ts = it.date.timestamp() if it.date is not None else None
                    self._mirror_entries.setdefault((kind, fk), []).append(
                        (-ts if ts is not None else ordering.NO_DATE, it.key, self._folder_index(f), it))
            if len(out) >= 500:
                self._fill_record(out)
        self._fill_record(out)

    def _fill_fetch(self, f, kind: str, fk: str, it, import_id: str):
        """The item read at the source to get its keys (a source without header_fields, an event, a contact)."""
        if self.source.native_code:
            self._mark(kind, fk, it.index, it.key)  # a crash marks this item, the resume goes on after it
        try:
            got = self._on_source(lambda: self.source.fetch(f, it, import_id))
        except (PauseRequested, StopRequested, JobFailed):
            raise
        except Exception as e:  # noqa: BLE001 - reported per item
            err = as_connector_error(e)
            if err.kind in (ConnectorError.AUTH, ConnectorError.CONFIG):
                raise JobFailed(f"Source ({self.source_kind}): {err}") from e
            self._item_log(f"Fill missing: cannot read ({fk}, {it.key}): {err}", "warning")
            if err.retryable:
                self.source_errors += 1
                if self.source_errors >= MAX_SOURCE_ERRORS:
                    raise JobFailed(f"Source ({self.source_kind}) unavailable: {err}") from e
            return None
        self.source_errors = 0
        return got

    @staticmethod
    def _fill_present(st: dict, fst: dict, why: str) -> None:
        st["present"] += 1
        fst["present"] += 1
        st["by"][why] = st["by"].get(why, 0) + 1

    def _fill_record(self, rows: list) -> None:
        if not rows:
            return
        with db.tx() as c:
            c.executemany("INSERT INTO fill_missing(job_id, kind, folder, target, item_key, date, sender, subject, "
                          "status, recipients, size, attachments, forced) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          rows)
        rows.clear()

    def count_errors(self) -> int:
        if self.mode != "fill":
            return super().count_errors()
        # fill missing: only the items this job failed to write, not the errors earlier runs left on the mailbox
        return db.q1("SELECT COUNT(*) n FROM fill_missing WHERE job_id=? AND status='error'", (self.job_id,))["n"]

    def count_unfinished(self) -> int:
        if self.mode != "fill":
            return super().count_unfinished()
        # fill missing: only the items this job had to write (a dry run writes nothing)
        return db.q1("SELECT COUNT(*) n FROM fill_missing WHERE job_id=? AND status IN ('pending','inflight')",
                     (self.job_id,))["n"]

    def _fill_outcome(self, phases: list[str], stats: dict) -> None:
        """After an apply: what became of each missing item (written, error, skipped: found on the target when
        written), from the items table. The rows of the weak matches are left as they are."""
        weak = tuple(fill.WEAK_STATUS.values()) + (fill.NOT_SELECTED,)
        for p in phases:
            kind = CARRIED[p]
            sub = ("FROM items i WHERE i.account_id=? AND i.pst_key=? AND i.kind=? "
                   "AND i.item_key=fill_missing.item_key")
            db.ex(f"UPDATE fill_missing SET status=COALESCE((SELECT CASE i.status WHEN 'ok' THEN 'written' ELSE "
                  f"i.status END {sub}), status), error=(SELECT i.error {sub}) WHERE job_id=? AND kind=? "
                  f"AND status NOT IN ({','.join('?' * len(weak))})",
                  (self.account_id, self.pst_key, kind, self.account_id, self.pst_key, kind, self.job_id, p, *weak))
            c = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM fill_missing WHERE job_id=? AND "
                                                   "kind=? GROUP BY status", (self.job_id, p))}
            stats[p]["written"] = c.get("written", 0)
            stats[p]["errors"] = c.get("error", 0)
            stats[p]["present_at_write"] = c.get("skipped", 0)

    # ------------------------------------------------------------ mirror (docs/planning.md "Mirror")
    def _run_mirror(self, phases: list[str]) -> None:
        """Analysis (read only), then moves, flags, updates and deletions of OUR items on the target, then the new
        items through the normal pipeline. Every action is logged with its key, its target ref and its result."""
        opts = mm.Options.of((db.jload(self.job["mirror"], {}) or {}).get("options"))
        self.set_phase("mirror")
        stats = {p: mm.counters() for p in phases}
        self.report["mirror"] = {"options": opts.view(), "blocked": [], **stats}
        sessions = {}
        for p in phases:  # every write's etag is kept, even from a server whose PUT does not give it (DAV)
            if hasattr(self.targets[p], "keep_versions"):
                self.targets[p].keep_versions = True
        try:
            for p in phases:
                s = self.targets[p].session()
                self._on_session(s, s.ensure)
                sessions[p] = s
            for p in phases:  # what a previous run left inflight may be on the target already: settled first
                kind = CARRIED[p]
                for f in [f for f in self.folders if f.kind == p]:
                    self._resolve(sessions[p], kind, self._rows(kind, folder_key(f.path), f.path))
            for p in phases:  # items an earlier plan put in the collection of another folder: where they belong
                kind, plan = CARRIED[p], self.plans.get(p) or {}
                for f in [f for f in self.folders if f.kind == p]:
                    fk = folder_key(f.path)
                    if fk in plan:
                        self._relocate(sessions[p], kind, fk, self._rows(kind, fk, f.path), None, plan[fk].name,
                                       only_misplaced=True)
            an = mm.analyze(self.source, [f for f in self.folders if f.kind in phases], self._known_folders, sessions,
                            {p: self.targets[p].capabilities for p in phases}, self.account_id, self.pst_key,
                            self.policy, opts, retry=self._on_source,
                            retry_target=lambda s, fn: self._on_session(s, fn), log=self.log,
                            source_keys=self._source_keys,
                            owners={p for p in phases if getattr(self.targets[p], "names_resources", False)})
            self.report["mirror"]["blocked"] = an.blocked
            self.report["mirror"]["held"] = an.held
            self.report["mirror"]["notes"] = an.notes
            if an.fatal:
                raise JobFailed("mirror refused: " + "; ".join(f"{b['code']}: {b['message']}" for b in an.blocked))
            for b in an.blocked:
                self.problems.append(f"mirror {b['code']}: {b['message']}")
            for p in phases:
                stats[p]["skipped_by_safety"] = an.skipped.get(p, 0)
            for r in an.gone_unfinished:  # confirmed gone by the source (exists), never after a listing error
                self.set_item(r["id"], "skipped", mm.GAVE_UP)
            for row_id, ref in an.backfill:  # rows migrated before src_ref was kept (the dry run writes nothing)
                db.ex("UPDATE items SET src_ref=? WHERE id=? AND src_ref IS NULL", (ref, row_id))
            for p in phases:
                self._mirror_apply(p, an, sessions[p], stats[p])
        finally:
            for s in sessions.values():
                s.close()
            mm.save_counters(self.job_id, self.report["mirror"])
        adds: dict[str, list[int]] = {}
        for p in phases:
            kind = CARRIED[p]
            for a in an.of(p, "add"):
                ts = a.item.date.timestamp() if a.item.date is not None else None
                self._mirror_entries.setdefault((kind, folder_key(a.folder.path)), []).append(
                    (-ts if ts is not None else ordering.NO_DATE, a.item.key, self._folder_index(a.folder), a.item))
                adds.setdefault(p, []).append(a.item.key)
        try:
            for p in phases:
                if adds.get(p):
                    self._run_phase(p)
        finally:
            for p, keys in adds.items():
                kind = CARRIED[p]
                for i in range(0, len(keys), 500):
                    chunk = keys[i:i + 500]
                    rows = db.q(f"SELECT status, COUNT(*) n FROM items WHERE account_id=? AND pst_key=? AND kind=? AND "
                                f"item_key IN ({','.join('?' * len(chunk))}) GROUP BY status",
                                (self.account_id, self.pst_key, kind, *chunk))
                    c = {r["status"]: r["n"] for r in rows}
                    stats[p]["added"] += c.get("ok", 0)
                    stats[p]["errors"] += c.get("error", 0)
            mm.save_counters(self.job_id, self.report["mirror"])
        for p in phases:
            if stats[p]["errors"]:
                self.problems.append(f"mirror: {stats[p]['errors']} {p} action(s) failed")
            self.log(f"Mirror {p}: " + ", ".join(f"{k} {v}" for k, v in stats[p].items()))

    def _mirror_adopt(self, phase: str, a, session, adopted: dict) -> None:
        """A row without the etag of mccb's write (migrated before they were kept): when the target holds the same
        object as the source (same lines, in any order: servers reorder them), the etag the inventory saw is kept,
        and the mirror may delete or update it from the next pass on. Different: left as it is, never touched."""
        key, target = a.row["item_key"], a.row["target"]
        import_id = import_id_of(self.pst_key, key)
        try:
            got = self._on_source(lambda: self.source.fetch(a.folder, a.item, import_id))
            there = self._on_session(session, lambda: session.read(target, a.refs[0].ref)) if got else None
        except ConnectorError as e:
            self._item_log(f"Mirror adopt {phase} key={key}: cannot compare ({e}), kept unverified", "warning")
            return
        if got is None or there is None or a.refs[0].version is None:
            return
        if mm.same_object(got.raw, there):
            db.ex("UPDATE items SET target_etag=? WHERE id=? AND target_etag IS NULL", (a.refs[0].version, a.row["id"]))
            adopted["same"] += 1
            self.log(f"Mirror adopt {phase} key={key} ref={a.refs[0].ref}: same object on both sides, its etag kept",
                     "debug")
        else:
            adopted["other"] += 1
            self.log(f"Mirror adopt {phase} key={key} ref={a.refs[0].ref}: the target holds another version, never "
                     "touched by the mirror", "debug")

    def _mirror_act(self, session, st: dict, what: str, key: str, fn):
        """(result, ok) of one write on the target; a failure is counted and logged, the pass goes on."""
        self.check()
        try:
            return self._on_session(session, fn), True
        except ConnectorError as e:
            if e.kind in (ConnectorError.AUTH, ConnectorError.QUOTA):
                raise JobFailed(f"Target: {e}") from e
            st["errors"] += 1
            self._item_log(f"Mirror {what} key={key}: failed ({e})", "error")
            return None, False

    def _mirror_apply(self, phase: str, an: "mm.Analysis", session, st: dict) -> None:
        caps = self.targets[phase].capabilities
        plan = self.plans[phase]
        now = time.time
        for a in an.of(phase, "move"):
            key, old_target = a.row["item_key"], a.row["target"]
            new_fk = folder_key(a.folder.path)
            if new_fk not in plan:
                continue
            new_target = plan[new_fk].name
            ref = a.refs[0].ref
            if new_target != old_target:
                _, ok = self._mirror_act(session, st, "ensure folder", key,
                                         lambda: session.ensure_folder(new_target, plan[new_fk].flag))
                if not ok:
                    continue
                moved, ok = self._mirror_act(session, st, "move", key, lambda: session.move(old_target, ref, new_target))
                if not ok:
                    continue
                ref = moved
            ident = mm.ident_of(phase, self.pst_key, a.row)
            with db.tx() as c:  # the row follows the mail: new key and folder, the import id it still carries
                c.execute("DELETE FROM items WHERE account_id=? AND pst_key=? AND kind=? AND item_key=? AND id<>?",
                          (self.account_id, self.pst_key, CARRIED[phase], a.item.key, a.row["id"]))
                c.execute("UPDATE items SET item_key=?, folder=?, target=?, stamp=?, job_id=?, updated_at=? WHERE id=?",
                          (a.item.key, new_fk, new_target, ident, self.job_id, now(), a.row["id"]))
            st["updated"] += 1
            self.log(f"Mirror move {phase} key={key} -> key={a.item.key} ref={a.refs[0].ref}: '{old_target}' -> "
                     f"'{new_target}': ok")
            # flags changed as well: set on the moved mail when its new ref is known, else at the next pass
            src = mm.canon_flags(a.item.flags)
            if a.row["version"] is not None and a.row["version"] != src and ref and CAP_SET_FLAGS in caps:
                old, new = mm.split_flags(a.row["version"]), mm.split_flags(src)
                _, ok = self._mirror_act(session, st, "flags", a.item.key, lambda: session.set_flags(
                    new_target, ref, sorted(new - old), sorted(old - new)))
                if ok:
                    db.ex("UPDATE items SET version=? WHERE id=?", (src, a.row["id"]))
        for a in an.of(phase, "flags"):
            key, target = a.row["item_key"], a.row["target"]
            if CAP_SET_FLAGS not in caps:
                self.log(f"Mirror flags {phase} key={key}: the target cannot change flags, skipped", "warning")
                continue
            ok = True
            for r in a.refs:
                ok = self._mirror_act(session, st, "flags", key,
                                      lambda: session.set_flags(target, r.ref, a.add, a.remove))[1] and ok
            if ok:
                db.ex("UPDATE items SET version=?, job_id=?, updated_at=? WHERE id=?",
                      (mm.canon_flags(a.item.flags), self.job_id, now(), a.row["id"]))
                st["updated"] += 1
                self.log(f"Mirror flags {phase} key={key} ref={','.join(r.ref for r in a.refs)} in '{target}': "
                         f"+{' '.join(a.add) or '-'} -{' '.join(a.remove) or '-'}: ok")
        for a in an.of(phase, "record"):  # written before versions were kept, same flags on both sides
            db.ex("UPDATE items SET version=? WHERE id=?", (mm.canon_flags(a.item.flags), a.row["id"]))
        for a in an.of(phase, "update"):
            key, target = a.row["item_key"], a.row["target"]
            if CAP_UPDATE not in caps:
                self.log(f"Mirror update {phase} key={key}: the target cannot update items, skipped", "warning")
                continue
            import_id = import_id_of(self.pst_key, key)
            try:
                got = self._on_source(lambda: self.source.fetch(a.folder, a.item, import_id))
            except ConnectorError as e:
                st["errors"] += 1
                self._item_log(f"Mirror update {phase} key={key}: cannot read the source ({e})", "error")
                continue
            if got is None:
                continue
            item = OutgoingItem(phase, got.raw, import_id, name=a.row["hash"])
            # ONE copy is updated, and never replayed: a target that replaces the item (Exchange, Graph) writes a
            # new copy and then trashes the old one; a replay after a failure in between would write yet another
            # copy. A failure is one error, the next pass starts again from what inventory() then finds.
            first = a.refs[0].ref
            self.check()
            try:
                session.ensure()
                new = session.update(target, first, item)
            except ConnectorError as e:
                if e.kind in (ConnectorError.AUTH, ConnectorError.QUOTA):
                    raise JobFailed(f"Target: {e}") from e
                if e.retryable:  # a dead connection must not fail every update after this one
                    session.close()
                st["errors"] += 1
                self._item_log(f"Mirror update {phase} key={key} ref={first} in '{target}': failed ({e})", "error")
                continue
            # other copies of the same item (a trash that failed in an earlier pass): to the trash, now that one
            # copy is up to date; never the one just written
            extra = [r.ref for r in a.refs[1:] if r.ref not in (first, new)]
            if extra:
                if session.delete_mode(target) == DELETE_HARD:
                    self.log(f"Mirror update {phase} key={key}: {len(extra)} older copy(ies) left on the target (it "
                             "would delete them for good)", "warning")
                else:
                    res, good = self._mirror_act(session, st, "trash older copies", key,
                                                 lambda: session.delete_many(target, extra, {r: a.ident for r in extra}))
                    self.log(f"Mirror update {phase} key={key}: older copies {','.join(extra)} in '{target}': "
                             + ("to the trash" if good and set(res or {}) >= set(extra) else "not all removed"),
                             "info" if good else "error")
            etag = session.written_version(target, new or first)
            db.ex("UPDATE items SET version=?, subject=?, size=?, target_etag=?, job_id=?, updated_at=? WHERE id=?",
                  (a.item.version, got.subject, len(got.raw), etag, self.job_id, now(), a.row["id"]))
            if etag and getattr(self.targets[phase], "names_resources", False) and a.row.get("hash"):
                # the other rows of this same resource (same UID in another folder) follow its new etag
                db.ex("UPDATE items SET target_etag=? WHERE account_id=? AND kind=? AND target=? AND "
                      "hash=? COLLATE NOCASE AND status='ok' AND id<>?",
                      (etag, self.account_id, CARRIED[phase], target, a.row["hash"], a.row["id"]))
            st["updated"] += 1
            self.log(f"Mirror update {phase} key={key} ref={first} -> {new or first} in '{target}': ok")
        adopted = {"same": 0, "other": 0}
        for a in an.of(phase, "adopt"):  # written before etags were kept: adopted when both sides hold the same
            self._mirror_adopt(phase, a, session, adopted)
        if adopted["same"]:
            self.log(f"Mirror {phase}: {adopted['same']} item(s) copied by earlier runs adopted as they are on the "
                     "target (first mirror pass): their etag is kept, the next pass may update or delete them")
        if adopted["other"]:
            self.log(f"Mirror {phase}: {adopted['other']} item(s) copied by earlier runs differ on the target from "
                     "the source version (the server rewrote them, or they were edited there): left as they are, "
                     "the mirror never overwrites or deletes what it cannot prove it wrote; delete or fix them by "
                     "hand on the target if they must follow the source")
        for a in an.of(phase, "release"):  # its resource is also the copy of another item still at the source
            self.set_item(a.row["id"], "deleted", "mirror: deleted at the source; its resource on the target is "
                          "shared with another item still at the source: kept")
            self.log(f"Mirror delete {phase} key={a.row['item_key']} in '{a.row['target']}': resource "
                     f"'{a.row['hash']}' shared with another item, kept on the target", "warning")
        ready: dict[str, list[tuple]] = {}  # target folder -> [(action, ref, mode)] to delete
        for a in an.of(phase, "delete"):
            key, target = a.row["item_key"], a.row["target"]
            if not a.refs:  # gone from the target already (deleted there by hand): only recorded
                self.set_item(a.row["id"], "deleted", "mirror: deleted at the source, already absent from the target")
                self.log(f"Mirror delete {phase} key={key} in '{target}': already absent")
                continue
            if CAP_DELETE not in caps:
                st["skipped_by_safety"] += 1
                self.log(f"Mirror delete {phase} key={key}: the target cannot delete, kept", "warning")
                continue
            mode = session.delete_mode(target)
            kept = False
            for r in a.refs:
                if mode == DELETE_HARD:  # gone for good: a copy is kept first, or nothing is deleted
                    raw = None
                    if CAP_READBACK in caps:
                        raw, _ = self._mirror_act(session, st, "read before delete", key,
                                                  lambda: session.read(target, r.ref))
                    if not raw:
                        kept = True
                        self.log(f"Mirror delete {phase} key={key} ref={r.ref}: no copy could be kept, kept", "warning")
                        continue
                    path = mm.backup_copy(self.job_id, phase, a.ident + r.ref, raw)
                    self.log(f"Mirror delete {phase} key={key} ref={r.ref}: copy kept in {path}")
                ready.setdefault(target, []).append((a, r.ref, mode))
            if kept:
                st["skipped_by_safety"] += 1
                a.row["_kept"] = True
        done_refs: dict[int, list[bool]] = {}
        for target, group in ready.items():
            for i in range(0, len(group), 100):
                chunk = group[i:i + 100]
                expected = {ref: a.ident for a, ref, _ in chunk}
                res, good = self._mirror_act(session, st, "delete", f"{len(chunk)} item(s) in '{target}'",
                                             lambda: session.delete_many(target, [ref for _, ref, _ in chunk], expected))
                res = res or {}
                for a, ref, mode in chunk:
                    ok = good and ref in res
                    done_refs.setdefault(id(a), []).append(ok)
                    self.log(f"Mirror delete {phase} key={a.row['item_key']} ref={ref} in '{target}': "
                             + (res[ref] if ok else "failed"), "info" if ok else "error")
                    if good and not ok:
                        st["errors"] += 1
        for a in an.of(phase, "delete"):
            results = done_refs.get(id(a))
            if results and all(results) and not a.row.get("_kept"):
                self.set_item(a.row["id"], "deleted", f"mirror: deleted at the source "
                              f"({session.delete_mode(a.row['target'])})")
                st["deleted"] += 1

    def _left_copies(self, f) -> None:
        """A mail folder now left out (skip) that an earlier run copied: its copies stay on the target, where they are
        not this mailbox's own (e.g. the shared inbox of another mailbox, unread for this one). Said with the target
        folder and the count, never deleted here: whoever runs the migration removes them."""
        keys = (folder_key(f.path), legacy_folder_key(f.path))
        # out of the migration and its checks, still said at every pass (until the folder is migrated again)
        db.ex("UPDATE items SET status='skipped', error=? WHERE account_id=? AND pst_key=? AND kind='mail' AND "
              "status='ok' AND folder IN (?, ?) AND target IS NOT NULL",
              (f"{LEFT_ON_TARGET}{f.skip}"[:2000], self.account_id, self.pst_key, *keys))
        for r in db.q("SELECT target, COUNT(*) n FROM items WHERE account_id=? AND pst_key=? AND kind='mail' AND "
                      "status='skipped' AND error LIKE ? AND folder IN (?, ?) AND target IS NOT NULL GROUP BY target",
                      (self.account_id, self.pst_key, LEFT_ON_TARGET + "%", *keys)):
            w = (f"Folder '{keys[0]}' is no longer migrated ({f.skip}), but an earlier run copied {r['n']} of its "
                 f"mail(s) into '{r['target']}' on the target: they are not this mailbox's own (their read state is "
                 "the owner's). mccb leaves them there: delete that folder at the target if they are not wanted")
            self.log(w, "warning")
            self.report["warnings"].append(w)
            self.report.setdefault("mail_left_on_target", []).append(
                {"folder": keys[0], "target": r["target"], "items": r["n"], "reason": f.skip})

    # ------------------------------------------------------------ flags
    def _repair_flags(self) -> None:
        """Every copy of ours on the target is given the read, answered and starred flags its source has and it
        lacks: what the source has now when this pass read its flags (a full listing, else Source.flags_of), else
        the flags it was written with. This settles a target that kept none of the flags of APPEND, a copy found on
        the target instead of being written again, and a mail read or starred at the source since an earlier pass.
        Nothing is ever removed here (the mirror does that), and only our own copies are touched (exact import id)."""
        session = self.targets[MAIL].session()
        if type(session).add_missing_flags is TargetSession.add_missing_flags:
            return  # this target does not do it (its flags are those written): the source is not read for it
        try:
            wanted = self._flags_wanted()
            totals = {"checked": 0, "fixed": 0, "not_kept": 0, "not_found": 0, "folders": len(wanted)}
            self.report["flags"] = totals
            for name, want in wanted.items():
                self.check()
                self.current_folder = f"Flags {name}"
                try:
                    checked, fixed, lacking = self._on_session(
                        session, lambda: session.add_missing_flags(name, self.pst_key, want))
                except ConnectorError as e:
                    msg = f"Flags of our mails in '{name}' not checked: {e}"
                    self.log(msg, "error")
                    self.problems.append(msg)
                    continue
                totals["checked"] += checked
                totals["fixed"] += fixed
                totals["not_kept"] += lacking
                if checked < len(want):  # deleted or moved at the target since, or not findable there
                    totals["not_found"] += len(want) - checked
                    self.log(f"Folder '{name}': {len(want) - checked} of our {len(want)} mail(s) read, answered or "
                             "starred at the source not found there (deleted or moved at the target?)")
                if fixed:
                    self.log(f"Folder '{name}': flags of the source added to {fixed} of our {checked} mail(s) that "
                             "lacked them (read, answered, starred)")
                if lacking:
                    w = (f"Folder '{name}': the target did not keep the flags set on {lacking} mail(s): their read "
                         "state may differ from the source")
                    self.log(w, "warning")
                    self.report["warnings"].append(w)
            self.log(f"Read, answered and starred state: {totals['checked']} of our mail(s) checked against the "
                     f"source in {len(wanted)} target folder(s), {totals['fixed']} given the flags they lacked"
                     + (f", {totals['not_kept']} not kept by the target" if totals["not_kept"] else "")
                     + (f", {totals['not_found']} not found" if totals["not_found"] else "")
                     + " (flags are only added: a mail read at the target stays read)")
        finally:
            session.close()
            self.current_folder = None

    def _flags_wanted(self) -> dict[str, dict[str, list[str]]]:
        """{target folder: {bare import id: flags its copy must carry}} for the mails of the folders of this pass."""
        folders = [f for f in self.folders if f.kind == MAIL]
        current: dict[str, dict[str, list[str]] | None] = {}  # folder key -> flags at the source now, None: unknown
        for f in folders:
            fk = folder_key(f.path)
            got = self._src_flags.get(fk)
            # read again when the listing is old: a mail read at the source during a long pass counts too
            stale = got is None or time.monotonic() - self._src_flags_at.get(fk, 0.0) > FLAGS_FRESH_SECONDS
            if stale and self.mode != "mirror":  # mirror: its analysis has just recorded them (version)
                self.check()
                try:
                    fresh = self._on_source(lambda: self.source.flags_of(f))
                except ConnectorError as e:
                    fresh = None
                    self.log(f"Flags of '{fk}' unreadable at the source ({e}): "
                             + ("those of its listing are used" if got is not None else
                                "those it was written with are used"), "warning")
                if fresh is not None:
                    got = fresh
            current[fk] = got
        for f in folders:  # rows of earlier imports may carry the old key; a folder key always wins
            current.setdefault(legacy_folder_key(f.path), current[folder_key(f.path)])
        wanted: dict[str, dict[str, list[str]]] = {}
        for r in db.q("SELECT item_key, folder, target, stamp, version FROM items WHERE account_id=? AND pst_key=? "
                      "AND kind='mail' AND status='ok' AND target IS NOT NULL", (self.account_id, self.pst_key)):
            if r["folder"] not in current:
                continue  # a folder outside this pass
            now = current[r["folder"]]
            flags = flags_to_add(now.get(r["item_key"]) if now is not None else mm.split_flags(r["version"]), ())
            if flags:
                ident = r["stamp"] or import_id_of(self.pst_key, r["item_key"])
                wanted.setdefault(r["target"], {})[ident.strip("<>")] = flags
        return wanted

    # ------------------------------------------------------------ checks
    def _check_target(self, session, phase: str, fkeys: list[str], target: str) -> dict:
        """Items of ours present in a target folder >= items marked as sent to it, whatever source folders they came
        from (`fkeys`: those mapped to it). Pre-existing content is not counted. Same report entries as the PST path."""
        fkey = fkeys[0]
        label = ", ".join(f"'{k}'" for k in fkeys)
        kind = CARRIED[phase]
        where = (self.account_id, self.pst_key, kind, target)
        n_ok = db.q1("SELECT COUNT(*) n FROM items WHERE account_id=? AND pst_key=? AND kind=? AND target=? AND "
                     "status='ok'", where)["n"]
        names = None
        rows = []
        if kind != MAIL:
            rows = db.q("SELECT hash, subject, warnings FROM items WHERE account_id=? AND pst_key=? AND kind=? AND "
                        "target=? AND status='ok' AND hash IS NOT NULL", where)
            names = {r["hash"] for r in rows}
            # one resource per name: the same UID in two source folders sent to one collection is one item there
            n_ok -= len(rows) - len({n.casefold() for n in names})
        try:
            present = self._on_session(session, lambda: session.count_ours(target, self.pst_key, names))
        except ConnectorError as e:
            present = None
            self.log(f"Cannot count {target}: {e}", "warning" if n_ok else "info")
        ok = (present is not None and present >= n_ok) or (present is None and n_ok == 0)  # nothing sent: nothing due
        if not ok and present is not None and names and hasattr(session, "missing_ours"):
            ok = self._explain_missing(session, label, target, rows, names, present, n_ok)
        entry = {"path": self._path_of(fkey), "folder": fkey, "target": target, "sent": n_ok, "present": present,
                 "ok": ok}
        if len(fkeys) > 1:
            entry["folders"] = list(fkeys)
        if phase == MAIL:
            self.report["folders"] = [x for x in self.report["folders"] if x["target"] != target] + [entry]
        else:
            dav = self.report["dav"].get(phase) or {}
            cols = {c["url"]: c for c in dav.get("collections") or []}
            cols[target] = {"url": target, "folders": list(fkeys), "sent": n_ok, "present": present, "ok": ok}
            rows = list(cols.values())
            self.report["dav"][phase] = {
                "url": rows[0]["url"], "sent": sum(c["sent"] for c in rows),
                "present": None if any(c["present"] is None for c in rows) else sum(c["present"] for c in rows),
                "ok": all(c["ok"] for c in rows), "collections": rows}
        if not ok:
            where = "" if phase == MAIL else f" -> {target}"
            self.log(f"Folder check {label}{where}: {present} present < {n_ok} sent", "error")
        return entry

    def _explain_missing(self, session, label: str, target: str, rows: list, names: set[str], present: int,
                         n_ok: int) -> bool:
        """A DAV collection holds fewer of our objects than were sent: which ones are missing, said in the log. When
        no more are missing than objects were sent there with the UID of another one (SAME_UID: a server that keeps
        one per UID keeps one of the two, either), the count is right for that server: True (said, not a
        verification problem)."""
        try:
            missing = self._on_session(session, lambda: session.missing_ours(target, names))
        except ConnectorError:
            return False
        if not missing:
            return False
        same = [w[len(SAME_UID):] for r in rows for w in (db.jload(r["warnings"], []) or [])
                if isinstance(w, str) and w.startswith(SAME_UID)]
        if same and len(missing) <= len(same) and present + len(same) >= n_ok:
            self.log(f"Folder check {label} -> {target}: {present} present for {n_ok} sent: {len(same)} object(s) "
                     f"share their UID with another one and the server keeps one per UID ({'; '.join(same[:5])})")
            return True
        by_name = {r["hash"]: r for r in rows}
        shown = ", ".join(f"'{by_name[n]['subject'] if n in by_name else ''}' ({n})" for n in sorted(missing)[:10])
        self.log(f"Folder check {label} -> {target}: missing on the target: {shown}"
                 + (f" and {len(missing) - 10} more" if len(missing) > 10 else ""), "warning")
        return False

    def verify_targets(self, phases: list[str]) -> None:
        self.set_phase("verify")
        problems: list[str] = []
        verify: dict = {}
        for phase in phases:
            kind = CARRIED[phase]
            target = self.targets[phase]
            session = target.session()
            try:
                rows = db.q("SELECT target, folder FROM items WHERE account_id=? AND pst_key=? AND kind=? "
                            "AND status='ok' GROUP BY target, folder ORDER BY target, folder",
                            (self.account_id, self.pst_key, kind))
                by_target: dict[str, list[str]] = {}
                for t in rows:
                    by_target.setdefault(t["target"], []).append(t["folder"])
                for target_name, fks in by_target.items():
                    self.check()
                    e = self._check_target(session, phase, fks, target_name)
                    if not e["ok"]:
                        problems.append(f"folder {', '.join(fks)}: {e['present']} present < {e['sent']} sent")
                if phase == MAIL and CAP_READBACK in target.capabilities:
                    self._verify_sample(session, verify, problems)
            except ConnectorError as e:
                problems.append(f"{phase} verification failed: {e}")
                self.log(f"{phase} verification failed: {e}", "error")
            finally:
                session.close()
        verify["problems"] = problems
        self.report["verify"] = verify

    def _verify_sample(self, session, verify: dict, problems: list[str]) -> None:
        """Sample re-read by exact import id + hash."""
        ids = [r["id"] for r in db.q("SELECT id FROM items WHERE account_id=? AND pst_key=? AND kind='mail' AND "
                                     "status='ok'", (self.account_id, self.pst_key))]
        checked, good, bad = 0, 0, []
        for iid in random.sample(ids, min(settings.verify_sample, len(ids))):
            self.check()
            it = db.q1("SELECT * FROM items WHERE id=?", (iid,))
            probe = OutgoingItem(MAIL, b"", it["stamp"] or import_id_of(self.pst_key, it["item_key"]))
            checked += 1
            try:
                found = self._on_session(session, lambda: session.find(it["target"], probe))
                raw = self._on_session(session, lambda: session.read(it["target"], found[0])) if found else None
            except ConnectorError as e:
                bad.append({"item_key": it["item_key"], "subject": it["subject"], "problem": f"re-read: {e}"})
                continue
            if not raw:
                bad.append({"item_key": it["item_key"], "subject": it["subject"], "problem": "not found on the target"})
            elif it["hash"] and norm_hash(raw) != it["hash"]:
                bad.append({"item_key": it["item_key"], "subject": it["subject"], "problem": "hash differs"})
            else:
                good += 1
        verify["sample"] = {"checked": checked, "ok": good, "problems": bad}
        if bad:
            problems.append(f"sample: {len(bad)}/{checked} non-conforming mail(s)")
        self.log(f"Sample re-read: {good}/{checked} conforming", "info" if not bad else "error")

