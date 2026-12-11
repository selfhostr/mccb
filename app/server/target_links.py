"""A connection (a Microsoft 365 tenant) used as the destination of accounts. See docs/exchange.md and docs/api.md.

The target of such an account is linked to the connection as its source can be: the account stores its mailbox-scoped
fields only (mailbox, import mode, root folder...), the connection-scoped ones and every secret come from the
connection (accounts.target_connection_id).

An account belongs to a server. An account created for a tenant, with no server of its own, goes to the internal server
of that connection (servers.connection_id, one per connection): created on first use, named like the connection, never
listed on the Servers page. Everything that reads the server of an account (jobs, planning, allowed hours, workers)
keeps working.

A tenant mailbox is written by one account only: the pair (connection, mailbox) is unique, the mailbox compared
without case (index accounts_target_mailbox), whatever the address of the account.

What was written stays known (items) as long as the identity of the target is the same: the tenant and the mailbox,
without case (registry.namespace of the target). Changing the import mode, the time zone or the invitations changes
nothing written. Another root folder is asked: sent again (`resend`), or kept."""
from __future__ import annotations

import sqlite3
import time

from fastapi import HTTPException

from ..connectors import registry, wiring
from ..connectors.base import ConnectorError
from . import db, planning

MAILBOX_EXISTS = "mailbox_exists"
ROOT_FOLDER_CHANGED = "root_folder_changed"


def connection_row(cid: int):
    r = db.q1("SELECT * FROM source_connections WHERE id=?", (cid,))
    if r is None:
        raise HTTPException(404, "unknown source connection")
    return r


def target_role(conn) -> registry.Role:
    if not wiring.can_target(conn["kind"]):
        raise HTTPException(422, f"the connection '{conn['name']}' cannot be a destination: only a tenant can "
                                 "(a connection whose kind writes and holds its own credentials)")
    return registry.role_of(conn["kind"], "target")


def tenant_server(conn, create: bool = True):
    """The internal server of a connection (None when create is False and there is none yet). Two requests creating
    it at once get the same row (unique index servers_connection)."""
    row = db.q1("SELECT * FROM servers WHERE connection_id=? ORDER BY id LIMIT 1", (conn["id"],))
    if row is not None or not create:
        return row
    db.ex("INSERT OR IGNORE INTO servers(name, imap_host, dav_enabled, notes, created_at, connection_id) "
          "VALUES (?, '', 0, '', ?, ?)", (conn["name"], time.time(), conn["id"]))
    return db.q1("SELECT * FROM servers WHERE connection_id=? ORDER BY id LIMIT 1", (conn["id"],))


def is_tenant_server(server_id: int | None) -> bool:
    if server_id is None:
        return False
    r = db.q1("SELECT connection_id FROM servers WHERE id=?", (server_id,))
    return r is not None and r["connection_id"] is not None


def is_tenant_account(acc) -> bool:
    """Created for a tenant (its internal server) or writing to one: no password, no login of its own."""
    return acc["target_connection_id"] is not None or is_tenant_server(acc["server_id"])


def linked_config(conn, given: dict | None, default_mailbox: str | None = None) -> tuple[str, dict]:
    """(kind, mailbox-scoped config to store) for a target linked to `conn`. The merged config is validated; a
    connection-scoped field or a secret given here is refused (they come from the connection)."""
    role = target_role(conn)
    mailbox = {f.name for f in registry.split_fields(role, "mailbox")}
    given = dict(given or {})
    extra = sorted(k for k in given if k not in mailbox)
    if extra:
        raise HTTPException(422, f"'{extra[0]}' is not a mailbox setting: it comes from the connection")
    if default_mailbox and "mailbox" in mailbox and not str(given.get("mailbox") or "").strip():
        given["mailbox"] = default_mailbox
    try:
        merged = registry.normalize_config(role, {**given, **(db.jload(conn["config"], {}) or {})})
    except ConnectorError as e:
        raise HTTPException(422, str(e)) from e
    return conn["kind"], {k: v for k, v in merged.items() if k in mailbox}


# ------------------------------------------------------------------ identity of a target
def identity(kind: str | None, config: dict | None) -> str | None:
    """Identity of a target (None: the server of the account, or a config that says no mailbox)."""
    if not kind:
        return None
    try:
        return registry.namespace(kind, "target", config or {})
    except (ConnectorError, KeyError, TypeError):
        return None


def identity_of(acc) -> str | None:
    """Identity of the account's own target as stored (merged with its connection when linked)."""
    if not acc["target_kind"]:
        return None
    try:
        return identity(acc["target_kind"], wiring.target_config(acc))
    except ConnectorError:
        return None


def job_key(acc) -> str:
    """What a job of this account writes to: two jobs with the same key never run at once (worker.claim). An own
    target: its identity; the server of the account: that server and the address, without case."""
    return identity_of(acc) or f"server:{acc['server_id']}:{str(acc['email'] or '').lower()}"


def _root(config: dict | None) -> str:
    return str((config or {}).get("root_folder") or "").strip().strip("/")


def forget_items(aid: int) -> None:
    """Everything must be sent again: the target is another one."""
    db.ex("DELETE FROM items WHERE account_id=?", (aid,))
    planning.forget_cursors(aid)


def after_change(acc, kind: str | None, merged: dict | None, resend: bool | None) -> bool:
    """Whether the items of the account must be forgotten for its new target (kind, merged config). Another identity:
    yes. The same one with another root folder, once something was written: as asked by `resend` (None: refused with
    409, the caller must ask).
    Any other change (import mode, time zone, invitations, case of the mailbox): no."""
    before = identity_of(acc)
    after = identity(kind, merged)
    if before != after or before is None:
        return before != after
    if _root(wiring.target_config(acc)) != _root(merged):
        if not db.q1("SELECT 1 FROM items WHERE account_id=? LIMIT 1", (acc["id"],)):
            return False  # nothing written yet: nothing to ask
        if resend is None:
            raise HTTPException(409, {"code": ROOT_FOLDER_CHANGED,
                                      "msg": "the root folder changes: send everything again under the new root "
                                             "folder (resend: true), or keep what was written where it is and put "
                                             "only the new items there (resend: false)"})
        return bool(resend)
    return False


# ------------------------------------------------------------------ one account per tenant mailbox
def mailbox_owner(cid: int, mailbox: str, exclude: int | None = None):
    """The account that writes to this mailbox of the connection (None: free). Compared without case."""
    return db.q1("SELECT id, email, pst_id FROM accounts WHERE target_connection_id=? AND target_kind IS NOT NULL AND "
                 "lower(json_extract(target_config, '$.mailbox'))=lower(?) AND id<>? ORDER BY id LIMIT 1",
                 (cid, str(mailbox or "").strip(), exclude if exclude is not None else -1))


def exists_error(row, where: str = "in this tenant") -> HTTPException:
    """409 for a mailbox already there: names the account, so that the caller can offer to use it."""
    return HTTPException(409, {"code": MAILBOX_EXISTS, "msg": f"this mailbox already exists {where}",
                               "account_id": row["id"] if row is not None else None,
                               "pst_id": row["pst_id"] if row is not None else None})


def check_free(cid: int, mailbox: str, exclude: int | None = None) -> None:
    row = mailbox_owner(cid, mailbox, exclude)
    if row is not None:
        raise exists_error(row)


def is_unique_error(e: Exception) -> bool:
    return isinstance(e, sqlite3.IntegrityError) and "UNIQUE" in str(e)


def link(account, conn, given: dict | None, resend: bool | None = None) -> None:
    """Points the account's own target at the connection. Another mailbox (or another tenant) than before means
    everything must be sent again, as when the server of an account changes; the same mailbox keeps what was written
    (an own target of the same tenant and mailbox made a link included)."""
    kind, config = linked_config(conn, given, account["email"])
    check_free(conn["id"], str(config.get("mailbox") or ""), account["id"])
    merged = {**config, **(db.jload(conn["config"], {}) or {})}
    forget = after_change(account, kind, merged, resend)
    try:
        db.ex("UPDATE accounts SET target_kind=?, target_config=?, target_secret_enc=NULL, target_connection_id=? "
              "WHERE id=?", (kind, db.jdump(config), conn["id"], account["id"]))
    except sqlite3.IntegrityError as e:  # another request took the mailbox meanwhile
        if is_unique_error(e):
            raise exists_error(mailbox_owner(conn["id"], str(config.get("mailbox") or ""), account["id"])) from e
        raise
    if forget:
        forget_items(account["id"])


def same_mailbox(acc, source: tuple[str | None, dict] | None = None, target: tuple[str | None, dict] | None = None
                 ) -> bool:
    """The source and the target of the account would be the same mailbox (same kind, same identity): a route that
    reads and writes the same place. `source`/`target`: (kind, merged config) to check instead of the stored ones."""
    skind, sconf = source if source is not None else (acc["source_kind"], None)
    tkind, tconf = target if target is not None else (acc["target_kind"], None)
    if not skind or not tkind or skind != tkind:
        return False
    try:
        if sconf is None:
            sconf = wiring.source_config(acc)
        if tconf is None:
            tconf = wiring.target_config(acc)
        return (registry.role_of(skind, "source").identity(sconf).lower()
                == registry.role_of(tkind, "target").identity(tconf).lower())
    except (ConnectorError, KeyError, TypeError, AttributeError):
        return False


SAME_MAILBOX_MSG = "the source and the destination are the same mailbox of the same tenant"


def in_use(cid: int) -> int:
    """Accounts reading from (source) or writing to (target) this connection."""
    return db.q1("SELECT COUNT(*) AS n FROM accounts WHERE source_connection_id=? OR "
                 "(target_connection_id=? AND target_kind IS NOT NULL)", (cid, cid))["n"]


def forget_server(cid: int) -> None:
    """After the connection was deleted: its internal server, empty by then (in_use() was 0)."""
    db.ex("DELETE FROM servers WHERE connection_id=? AND NOT EXISTS (SELECT 1 FROM accounts a WHERE "
          "a.server_id=servers.id)", (cid,))


def rename_server(cid: int, name: str) -> None:
    db.ex("UPDATE servers SET name=? WHERE connection_id=?", (name, cid))
