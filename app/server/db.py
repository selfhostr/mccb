"""SQLite access (WAL) shared between the web process and the worker."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .config import settings

ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    pst_id INTEGER NOT NULL,
    pst_key TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    item_key TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT '',
    target TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    warnings TEXT,
    subject TEXT,
    hash TEXT,
    size INTEGER,
    job_id INTEGER,
    updated_at REAL NOT NULL,
    source_ref TEXT,
    UNIQUE (account_id, pst_key, kind, item_key)
);
"""
# Items are attached to the PST by its fingerprint (`pst_key` = psts.pst_sha) and not by its id:
# deleting then re-uploading the same file recovers the progress state (no re-import or duplicate).
# Other sources use a namespace of their own in pst_key ("src-...", see connectors/registry.py) and pst_id 0.
# source_ref: second identity of the item at the source (SourceItem.alt_key), survives a change of item_key.
ITEMS_INDEXES = """
CREATE INDEX IF NOT EXISTS items_status2 ON items(account_id, pst_key, kind, status);
CREATE INDEX IF NOT EXISTS items_folder2 ON items(account_id, pst_key, kind, folder);
CREATE INDEX IF NOT EXISTS items_bytes ON items(kind, status, account_id, pst_key, size);
"""
ITEMS_COLS = ("id, account_id, pst_id, pst_key, kind, item_key, folder, target, status, error, warnings, subject, "
              "hash, size, job_id, updated_at")

SCHEMA_TEMPLATE = """
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    imap_host TEXT NOT NULL,
    imap_port INTEGER NOT NULL DEFAULT 993,
    imap_security TEXT NOT NULL DEFAULT 'ssl',
    verify_tls INTEGER NOT NULL DEFAULT 1,
    root_folder TEXT,
    caldav_url TEXT,
    carddav_url TEXT,
    dav_enabled INTEGER NOT NULL DEFAULT 1,
    workers INTEGER NOT NULL DEFAULT 4,
    notes TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    tuning TEXT NOT NULL DEFAULT 'auto',
    builders INTEGER
);
CREATE TABLE IF NOT EXISTS psts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL,
    last_modified INTEGER,
    chunk_size INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'uploading',
    path TEXT NOT NULL DEFAULT '',
    scan TEXT,
    error TEXT,
    pst_sha TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS psts_key ON psts(filename, size, last_modified);
CREATE TABLE IF NOT EXISTS upload_chunks (
    pst_id INTEGER NOT NULL REFERENCES psts(id) ON DELETE CASCADE,
    n INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (pst_id, n)
);
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    login TEXT NOT NULL DEFAULT '',
    password_enc TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    last_test REAL,
    last_test_result TEXT,
    pst_id INTEGER REFERENCES psts(id) ON DELETE SET NULL,
    opt_mail INTEGER NOT NULL DEFAULT 1,
    opt_calendar INTEGER NOT NULL DEFAULT 1,
    opt_contacts INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    source_kind TEXT,
    source_config TEXT,
    source_secret_enc TEXT,
    target_kind TEXT,
    target_config TEXT,
    target_secret_enc TEXT,
    UNIQUE (server_id, email)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'queued',
    phase TEXT NOT NULL DEFAULT 'precheck',
    progress TEXT NOT NULL DEFAULT '{}',
    current_folder TEXT,
    rate REAL,
    rate_bytes REAL,
    eta REAL,
    mode TEXT NOT NULL DEFAULT 'full',
    worker_id TEXT,
    heartbeat REAL,
    started_at REAL,
    finished_at REAL,
    error TEXT,
    report_path TEXT,
    created_at REAL NOT NULL,
    tuning TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS jobs_account ON jobs(account_id);
{ITEMS}
CREATE TABLE IF NOT EXISTS job_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    msg TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS job_logs_job ON job_logs(job_id, id);
-- fill missing (docs/fill-missing.md): the source items a fill job found missing on the target, for the report and
-- its CSV. Rewritten by every run of the job (status: missing, written, error, skipped)
CREATE TABLE IF NOT EXISTS fill_missing (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    folder TEXT NOT NULL,
    target TEXT,
    item_key TEXT NOT NULL,
    date REAL,
    sender TEXT,
    subject TEXT,
    status TEXT NOT NULL DEFAULT 'missing',
    error TEXT
);
CREATE INDEX IF NOT EXISTS fill_missing_job ON fill_missing(job_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    ts REAL NOT NULL DEFAULT ((julianday('now') - 2440587.5) * 86400.0)
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS repair_boxes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    login TEXT NOT NULL DEFAULT '',
    password_enc TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    last_test REAL,
    last_test_result TEXT,
    created_at REAL NOT NULL,
    UNIQUE (server_id, email)
);
CREATE TABLE IF NOT EXISTS repair_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_id INTEGER NOT NULL REFERENCES repair_boxes(id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    folder TEXT,
    progress TEXT,
    report TEXT,
    error TEXT,
    stop_requested INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    heartbeat REAL
);
CREATE INDEX IF NOT EXISTS repair_runs_box ON repair_runs(box_id, id);
CREATE TABLE IF NOT EXISTS dedup_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_key TEXT NOT NULL,
    server_id INTEGER,
    email TEXT NOT NULL,
    mode TEXT NOT NULL,
    kinds TEXT NOT NULL DEFAULT '["mail","calendar","contacts"]',
    status TEXT NOT NULL DEFAULT 'queued',
    progress TEXT,
    report TEXT,
    error TEXT,
    stop_requested INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    heartbeat REAL
);
CREATE INDEX IF NOT EXISTS dedup_runs_box ON dedup_runs(box_key, id);
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL DEFAULT 'queued',
    request TEXT NOT NULL DEFAULT '{}',
    result TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS compares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'queued',
    detail INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    prefix TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_used_at REAL,
    revoked_at REAL
);
-- a credential reached by many accounts (accounts.source_connection_id), e.g. a Microsoft 365 tenant.
-- config: JSON of the connection-scoped fields of `kind` (no secret); secret_enc: encrypted JSON of its secrets.
CREATE TABLE IF NOT EXISTS source_connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    config TEXT NOT NULL DEFAULT '{}',
    secret_enc TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    last_test REAL,
    last_test_result TEXT,
    provisioned TEXT  -- JSON {app_object_id, sp_object_id, created_at}: created by "Connect with Microsoft"
);
CREATE TABLE IF NOT EXISTS notify_sent (
    kind TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (kind, ref_id)
);

CREATE TRIGGER IF NOT EXISTS ev_job_i AFTER INSERT ON jobs BEGIN INSERT INTO events(kind, ref_id) VALUES ('job', NEW.id); END;
{JOB_UPDATE_TRIGGER};
CREATE TRIGGER IF NOT EXISTS ev_acc_i AFTER INSERT ON accounts BEGIN INSERT INTO events(kind, ref_id) VALUES ('account', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_acc_u AFTER UPDATE ON accounts BEGIN INSERT INTO events(kind, ref_id) VALUES ('account', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_pst_i AFTER INSERT ON psts BEGIN INSERT INTO events(kind, ref_id) VALUES ('pst', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_pst_u AFTER UPDATE ON psts BEGIN INSERT INTO events(kind, ref_id) VALUES ('pst', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_plan_i AFTER INSERT ON plans BEGIN INSERT INTO events(kind, ref_id) VALUES ('plan', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_plan_u AFTER UPDATE ON plans BEGIN INSERT INTO events(kind, ref_id) VALUES ('plan', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_cmp_i AFTER INSERT ON compares BEGIN INSERT INTO events(kind, ref_id) VALUES ('compare', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_cmp_u AFTER UPDATE ON compares BEGIN INSERT INTO events(kind, ref_id) VALUES ('compare', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS ev_chunk_i AFTER INSERT ON upload_chunks BEGIN INSERT INTO events(kind, ref_id) VALUES ('upload', NEW.pst_id); END;
"""

# Every visible column but the heartbeat: the worker writes it each second for each job, and each event makes the
# web process read and send the job to every open page.
JOB_UPDATE_TRIGGER = ("CREATE TRIGGER IF NOT EXISTS ev_job_u AFTER UPDATE OF status, phase, progress, current_folder, rate, "
                      "rate_bytes, eta, mode, worker_id, started_at, finished_at, error, report_path, tuning ON jobs "
                      "BEGIN INSERT INTO events(kind, ref_id) VALUES ('job', NEW.id); END")
SCHEMA = (SCHEMA_TEMPLATE.replace("{ITEMS}", ITEMS_DDL.replace("{name}", "items"))
          .replace("{JOB_UPDATE_TRIGGER}", JOB_UPDATE_TRIGGER))


def pst_key_of(pst_row) -> str | None:
    """Key attaching items to a PST: its fingerprint (stable across uploads of the same file)."""
    if pst_row is None:
        return None
    return pst_row["pst_sha"] or f"id:{pst_row['id']}"


DEFAULT_WORKERS = 4  # servers.workers default (schema)
# `workers` values that earlier versions used as their default (schema: 4, 1.0.0 web UI: 2): such servers
# were not tuned by hand and become 'auto'; any other value was chosen by the administrator (stays manual)
DEFAULT_WORKERS_LEGACY = (2, 4)


def _add_column(conn: sqlite3.Connection, table: str, ddl: str) -> None:
    """Adds a column to an existing table. A table that does not exist yet is left alone: SCHEMA creates it with
    the column (a table newer than the database being migrated, e.g. source_connections on a 1.0.0 database)."""
    name = ddl.split()[0]
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not cols or name in cols:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():  # added in the meantime by the other process
            raise


def _migrate_tuning(conn: sqlite3.Connection) -> None:
    """servers.tuning ('auto' | 'manual') + servers.builders (manual builder count, NULL = machine default).
    Servers of earlier versions become 'auto' when `workers` is one of the earlier defaults (2: 1.0.0 UI, 4:
    schema), otherwise the administrator chose that value: they stay 'manual' with it. Idempotent: runs only
    while the column is missing. Columns added and values set in ONE
    transaction (re-checked under the write lock): a concurrent process sees either nothing or everything."""
    if "tuning" in {r[1] for r in conn.execute("PRAGMA table_info(servers)")}:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if "tuning" not in {r[1] for r in conn.execute("PRAGMA table_info(servers)")}:
            conn.execute("ALTER TABLE servers ADD COLUMN tuning TEXT NOT NULL DEFAULT 'auto'")
            if "builders" not in {r[1] for r in conn.execute("PRAGMA table_info(servers)")}:
                conn.execute("ALTER TABLE servers ADD COLUMN builders INTEGER")
            marks = ",".join("?" * len(DEFAULT_WORKERS_LEGACY))
            conn.execute(f"UPDATE servers SET tuning = CASE WHEN workers IN ({marks}) THEN 'auto' ELSE 'manual' END",
                         DEFAULT_WORKERS_LEGACY)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_job_trigger(conn: sqlite3.Connection) -> None:
    """Earlier versions: the trigger also fired on heartbeat updates. Replaced under the write lock."""
    def old() -> bool:
        r = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='ev_job_u'").fetchone()
        return r is not None and "UPDATE OF" not in r[0]
    if not old():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if old():
            conn.execute("DROP TRIGGER ev_job_u")
            conn.execute(JOB_UPDATE_TRIGGER)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_tenant_unique(conn: sqlite3.Connection) -> None:
    """One internal server per connection and one account per tenant mailbox (target_links.py), as unique indexes.
    A database written before them may hold duplicates: the accounts of a second internal server move to the first
    when their address is free there, an emptied duplicate is deleted, one still holding accounts stays a plain server
    (listed again, nothing lost); a second account on a tenant mailbox keeps its target but loses the link (its
    destination is then its own settings, without secret: it asks to be set again). Logged, never fatal."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='servers_connection'").fetchone() and \
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='accounts_target_mailbox'").fetchone():
        return
    import logging
    log = logging.getLogger("db")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for d in conn.execute("SELECT connection_id, MIN(id) AS keep FROM servers WHERE connection_id IS NOT NULL "
                              "GROUP BY connection_id HAVING COUNT(*) > 1").fetchall():
            for s in conn.execute("SELECT id FROM servers WHERE connection_id=? AND id<>?", (d[0], d[1])).fetchall():
                conn.execute("UPDATE accounts SET server_id=? WHERE server_id=? AND email NOT IN "
                             "(SELECT email FROM accounts WHERE server_id=?)", (d[1], s[0], d[1]))
                if conn.execute("SELECT 1 FROM accounts WHERE server_id=?", (s[0],)).fetchone():
                    conn.execute("UPDATE servers SET connection_id=NULL WHERE id=?", (s[0],))
                    log.warning("server %s: second internal server of connection %s, kept as a plain server", s[0], d[0])
                else:
                    conn.execute("DELETE FROM servers WHERE id=?", (s[0],))
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS servers_connection ON servers(connection_id) "
                     "WHERE connection_id IS NOT NULL")
        seen: set[tuple[int, str]] = set()
        for a in conn.execute("SELECT id, target_connection_id, lower(json_extract(target_config, '$.mailbox')) "
                              "FROM accounts WHERE target_connection_id IS NOT NULL AND target_kind IS NOT NULL "
                              "ORDER BY id").fetchall():
            k = (a[1], a[2])
            if k in seen:
                conn.execute("UPDATE accounts SET target_connection_id=NULL WHERE id=?", (a[0],))
                log.warning("account %s: second account on mailbox %s of connection %s, link dropped", a[0], a[2], a[1])
            seen.add(k)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS accounts_target_mailbox ON accounts(target_connection_id, "
                     "lower(json_extract(target_config, '$.mailbox'))) WHERE target_connection_id IS NOT NULL AND "
                     "target_kind IS NOT NULL")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate(conn: sqlite3.Connection) -> None:
    """Migrations: psts.source/origin/received_bytes/fetch_spec, jobs.rate_bytes, jobs.tuning, servers.tuning/builders,
    items(pst_id) -> items(pst_key = PST fingerprint), kv keys `pst:<id>:crash_skips` -> `pst:<sha>:...`,
    accounts.source_* / target_* (NULL: the PST of the account, written to its server), accounts.source_connection_id,
    accounts.target_connection_id and servers.connection_id (a tenant used as destination),
    items.source_ref and the
    planning columns: servers.policy / accounts.policy (JSON: folder mapping, filters, allowed hours, bandwidth),
    jobs.batch_id / jobs.priority / jobs.pause_reason (see docs/planning.md)."""
    _add_column(conn, "servers", "policy TEXT")
    _add_column(conn, "servers", "last_test REAL")         # time of the last connection test (NULL: never)
    _add_column(conn, "servers", "last_test_result TEXT")  # JSON {imap, caldav, carddav: {ok, msg}}
    _add_column(conn, "accounts", "policy TEXT")
    _add_column(conn, "jobs", "batch_id INTEGER")
    _add_column(conn, "jobs", "priority INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "jobs", "pause_reason TEXT")  # NULL: paused by the administrator; 'window': outside allowed hours
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_batch ON jobs(batch_id)")
    for ddl in ("source_kind TEXT", "source_config TEXT", "source_secret_enc TEXT",
                "target_kind TEXT", "target_config TEXT", "target_secret_enc TEXT"):
        _add_column(conn, "accounts", ddl)
    # NULL: the source config and secrets are the account's own; set: they come from that source_connections row
    # (no FK: deleting a connection that accounts use is refused by the API)
    _add_column(conn, "accounts", "source_connection_id INTEGER")
    # JSON {app_object_id, sp_object_id, created_at}: the Entra app was created by "Connect with Microsoft" (not secret).
    # Only for a source_connections table created before the column (SCHEMA has it).
    _add_column(conn, "source_connections", "provisioned TEXT")
    # NULL: the account's own target (target_config + target_secret_enc) or its server; set: the connection-scoped
    # settings and the secrets of its target come from that source_connections row (a tenant used as destination).
    # No FK, as for source_connection_id: deleting a connection in use is refused by the API
    _add_column(conn, "accounts", "target_connection_id INTEGER")
    # set: the server is the internal one of that connection (a tenant used as destination, see tenant_server()):
    # it holds the accounts whose target is the connection, and is not listed on the Servers page
    _add_column(conn, "servers", "connection_id INTEGER")
    # what a job writes to (target_links.job_key): two jobs with the same key never run at once (worker.claim)
    _add_column(conn, "jobs", "target_key TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_target_key ON jobs(target_key)")
    _migrate_tenant_unique(conn)
    _add_column(conn, "items", "source_ref TEXT")
    # mirror mode (docs/planning.md "Mirror"): accounts.opt_mirror opts the account in; items.version is the version of
    # the item at the source when it was last written (mail: its flags, others: etag or equivalent); items.stamp is the
    # import id the item carries on the target when it differs from its key's (a mail the mirror moved); jobs.mirror
    # holds the options and the counters of a mirror job (JSON)
    _add_column(conn, "accounts", "opt_mirror INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "items", "version TEXT")
    _add_column(conn, "items", "stamp TEXT")
    _add_column(conn, "items", "src_ref TEXT")  # JSON of SourceItem.ref when written: for Source.exists() (mirror)
    # version (DAV etag) of the item on the target as mccb last wrote it: changed there since, the mirror leaves it
    _add_column(conn, "items", "target_etag TEXT")
    _add_column(conn, "jobs", "mirror TEXT")
    # fill missing (docs/fill-missing.md): {options, dry_run, kinds: {counters}, folders: [...], notes} of a fill job
    _add_column(conn, "jobs", "fill TEXT")
    # the list of a fill job, for a review before writing: recipients (To), size in bytes, attachments (None: not
    # known without reading the body), selected (the admin's choice on a dry run, None: the default, the missing ones
    # ticked and the weak matches not), forced (an apply: a weak match written because it was ticked)
    for ddl in ("recipients TEXT", "size INTEGER", "attachments INTEGER", "selected INTEGER",
                "forced INTEGER NOT NULL DEFAULT 0"):
        _add_column(conn, "fill_missing", ddl)
    # the items an apply of fill missing may write, as ticked on its dry run (fill.apply_from): one set per apply,
    # named in the state of the apply job (fill.selection.id); forced: a weak match ticked to be written all the same
    conn.execute("CREATE TABLE IF NOT EXISTS fill_selected (sel TEXT NOT NULL, kind TEXT NOT NULL, folder TEXT NOT NULL, "
                 "item_key TEXT NOT NULL, forced INTEGER NOT NULL DEFAULT 0)")
    conn.execute("CREATE INDEX IF NOT EXISTS fill_selected_sel ON fill_selected(sel)")
    _add_column(conn, "jobs", "rate_bytes REAL")  # bytes/s (sliding 60 s)
    _add_column(conn, "jobs", "tuning TEXT")      # JSON {mode, builders, connections, fallback}
    _add_column(conn, "jobs", "bytes_ok INTEGER")  # bytes of mail imported for the source of the job, all runs
    _migrate_tuning(conn)
    # size of the mail at the source (mailbox_size.py): bytes, messages, when, estimate (1) or exact (0), the source it
    # was measured on (items.pst_key); pending: a computation started at that time (web process), NULL once it ended
    for ddl in ("source_size_bytes INTEGER", "source_size_count INTEGER", "source_size_at REAL",
                "source_size_approx INTEGER", "source_size_key TEXT", "source_size_pending REAL"):
        _add_column(conn, "accounts", ddl)
    # server-side intake (drop folder, remote fetch): origin of a PST, fetch progress, encrypted fetch spec
    _add_column(conn, "psts", "source TEXT")             # 'upload' (NULL) | 'inbox' | 'fetch'
    _add_column(conn, "psts", "origin TEXT")             # display label (no secrets), e.g. host + file name
    _add_column(conn, "psts", "received_bytes INTEGER")  # progress while status is 'fetching'
    _add_column(conn, "psts", "fetch_spec TEXT")         # encrypted JSON: how to (re)fetch, credentials included
    _migrate_job_trigger(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    if "pst_key" not in cols:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if "pst_key" in {r[1] for r in conn.execute("PRAGMA table_info(items)")}:
                conn.execute("COMMIT")  # migrated in the meantime by the other process
                conn.executescript(ITEMS_INDEXES)
                return
            conn.execute("DROP TABLE IF EXISTS items_new")
            conn.execute(ITEMS_DDL.replace("{name}", "items_new"))
            # on collision (same PST uploaded twice), keep the most advanced state
            conn.execute(
                f"INSERT OR IGNORE INTO items_new({ITEMS_COLS}) "
                "SELECT i.id, i.account_id, i.pst_id, COALESCE(p.pst_sha, 'id:' || i.pst_id), i.kind, i.item_key, "
                "i.folder, i.target, i.status, i.error, i.warnings, i.subject, i.hash, i.size, i.job_id, i.updated_at "
                "FROM items i LEFT JOIN psts p ON p.id = i.pst_id ORDER BY CASE i.status WHEN 'ok' THEN 0 "
                "WHEN 'inflight' THEN 1 WHEN 'skipped' THEN 2 WHEN 'error' THEN 3 ELSE 4 END, i.id")
            conn.execute("DROP TABLE items")
            conn.execute("ALTER TABLE items_new RENAME TO items")
            for r in conn.execute("SELECT key FROM kv WHERE key LIKE 'pst:%:crash_skips'").fetchall():
                mid = r[0][4:-len(":crash_skips")]
                if mid.isdigit():
                    p = conn.execute("SELECT id, pst_sha FROM psts WHERE id=?", (int(mid),)).fetchone()
                    new = f"pst:{pst_key_of(p)}:crash_skips" if p else None
                    if new and new != r[0]:
                        conn.execute("INSERT OR REPLACE INTO kv(key, value) SELECT ?, value FROM kv WHERE key=?",
                                     (new, r[0]))
                    conn.execute("DELETE FROM kv WHERE key=?", (r[0],))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    conn.executescript(ITEMS_INDEXES)


_local = threading.local()
_init_lock = threading.Lock()
_initialized: set[str] = set()


def _connect() -> sqlite3.Connection:
    settings.ensure_dirs()
    path = str(settings.db_path)
    conn = sqlite3.connect(path, timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    # fewer checkpoints (one fsync each, every writer waits) and index pages of a huge items table kept in memory
    conn.execute("PRAGMA wal_autocheckpoint=8000")
    conn.execute("PRAGMA cache_size=-32000")
    with _init_lock:
        if path not in _initialized:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            _migrate(conn)
            _initialized.add(path)
    return conn


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    path = str(settings.db_path)
    if c is None or getattr(_local, "path", None) != path:
        c = _connect()
        _local.conn = c
        _local.path = path
    return c


def reset() -> None:
    """Forget the connections (tests)."""
    c = getattr(_local, "conn", None)
    if c is not None:
        c.close()
    _local.conn = None
    _initialized.clear()


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    c = conn()
    for attempt in range(50):
        try:
            c.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == 49:
                raise
            time.sleep(0.1)
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def q(sql: str, params: Any = ()) -> list[sqlite3.Row]:
    return conn().execute(sql, params).fetchall()


def q1(sql: str, params: Any = ()) -> sqlite3.Row | None:
    return conn().execute(sql, params).fetchone()


def ex(sql: str, params: Any = ()) -> sqlite3.Cursor:
    for attempt in range(50):
        try:
            return conn().execute(sql, params)
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == 49:
                raise
            time.sleep(0.1)
    raise RuntimeError("unreachable")


def jload(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except ValueError:
        return default


def jdump(o: Any) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)


def kv_set(key: str, value: str) -> None:
    ex("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def kv_get(key: str) -> str | None:
    r = q1("SELECT value FROM kv WHERE key=?", (key,))
    return r["value"] if r else None
