"""A connection (a Microsoft 365 tenant) used as the destination of accounts. See docs/exchange.md and docs/api.md.

The target of such an account is linked to the connection as its source can be: the account stores its mailbox-scoped
fields only (mailbox, import mode, root folder...), the connection-scoped ones and every secret come from the
connection (accounts.target_connection_id).

An account belongs to a server. An account created for a tenant, with no server of its own, goes to the internal server
of that connection (servers.connection_id): created on first use, named like the connection, never listed on the
Servers page. Everything that reads the server of an account (jobs, planning, allowed hours, workers) keeps working,
and an address is unique per tenant as it is per server."""
from __future__ import annotations

import time

from fastapi import HTTPException

from ..connectors import registry, wiring
from ..connectors.base import ConnectorError
from . import db, planning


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
    """The internal server of a connection (None when create is False and there is none yet)."""
    row = db.q1("SELECT * FROM servers WHERE connection_id=? ORDER BY id LIMIT 1", (conn["id"],))
    if row is not None or not create:
        return row
    sid = db.ex("INSERT INTO servers(name, imap_host, dav_enabled, notes, created_at, connection_id) "
                "VALUES (?, '', 0, '', ?, ?)", (conn["name"], time.time(), conn["id"])).lastrowid
    return db.q1("SELECT * FROM servers WHERE id=?", (sid,))


def is_tenant_server(server_id: int | None) -> bool:
    if server_id is None:
        return False
    r = db.q1("SELECT connection_id FROM servers WHERE id=?", (server_id,))
    return r is not None and r["connection_id"] is not None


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


def link(account, conn, given: dict | None) -> None:
    """Points the account's own target at the connection. Another mailbox (or another tenant) than before means
    everything must be sent again, as when the server of an account changes."""
    kind, config = linked_config(conn, given, account["email"])
    before = (account["target_kind"], db.jload(account["target_config"], None),
              account["target_connection_id"] if "target_connection_id" in account.keys() else None)
    db.ex("UPDATE accounts SET target_kind=?, target_config=?, target_secret_enc=NULL, target_connection_id=? "
          "WHERE id=?", (kind, db.jdump(config), conn["id"], account["id"]))
    if before != (kind, config, conn["id"]):
        db.ex("DELETE FROM items WHERE account_id=?", (account["id"],))
        planning.forget_cursors(account["id"])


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
