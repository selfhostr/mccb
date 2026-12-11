"""CSV import and export of accounts (the parsing is in csvimport.py).

Import: `email;password[;login]` as ever; with a header it may also carry the PST file name, the content toggles and
the settings of a source connector (`source_kind`, `source_<field>`). Export: the same columns, never a password
or any secret (`source_<secret field>` is left out). An account linked to a source connection exports the merged
settings; importing a `source_kind` onto it replaces the link with the file's settings. A mailbox written to a tenant
exports `target_connection` (the name of the connection) and `target_mailbox`: imported again, it goes to that
tenant."""
from __future__ import annotations

import csv
import io
import os
import sqlite3
import time

from ..connectors import registry, wiring
from ..connectors.base import ConnectorError
from . import csvimport, db
from .security import encrypt

ACTIVE = "('queued','running','paused','stopping')"


def _find_pst(name: str):
    base = os.path.basename(name.replace("\\", "/")).strip().lower()
    rows = db.q("SELECT * FROM psts ORDER BY (status='valid') DESC, id DESC")
    for r in rows:
        if r["filename"].lower() == base:
            return r
    return None


def _flag(v):
    """A cell is text: 1/true/yes/oui become True, 0/false/no/non False, anything else is left to the validation."""
    t = str(v).strip().lower()
    return True if t in csvimport.TRUE_WORDS else False if t in csvimport.FALSE_WORDS else v


def _split_source(kind: str, cfg: dict, current: dict) -> tuple[dict, dict | None]:
    """(normalized config, secrets to store or None to keep) of a `source_*` group. Raises ConnectorError."""
    role = registry.role_of(kind, "source")
    names = {f.name for f in role.fields if f.secret}
    flags = {f.name for f in role.fields if f.type == "boolean"}
    plain = {k: (_flag(v) if k in flags else v) for k, v in cfg.items() if k not in names}
    given = {k: v for k, v in cfg.items() if k in names}
    return registry.normalize_config(role, plain), registry.merge_secrets(role, current, given or None)


def _keep_link(ex, src: dict) -> dict | None:
    """Mailbox config to store when a row re-imports the settings of a linked account (an exported file): same kind,
    no secret, the connection's own settings unchanged. None: the row replaces the link. Raises ConnectorError."""
    if ex is None or ex["source_connection_id"] is None or ex["source_kind"] != src["kind"]:
        return None
    conn = wiring.connection_of(ex)
    if conn is None:
        return None
    role = registry.role_of(src["kind"], "source")
    shared = {f.name: f for f in registry.split_fields(role, "connection")}
    conn_cfg = db.jload(conn["config"], {}) or {}
    for k, v in src["config"].items():
        f = shared.get(k)
        if f is None:
            continue
        if f.secret or str(v).strip().lower() != str(conn_cfg.get(k, "")).lower():
            return None
    flags = {f.name for f in role.fields if f.type == "boolean"}
    own = {k: (_flag(v) if k in flags else v) for k, v in src["config"].items() if k not in shared}
    merged = registry.normalize_config(role, {**own, **conn_cfg})
    return {k: v for k, v in merged.items() if k not in shared}


def _find_connection(name: str):
    """The connection a `target_connection` cell names: its name (without case) or its id."""
    name = name.strip()
    rows = db.q("SELECT * FROM source_connections WHERE lower(name)=lower(?) ORDER BY id", (name,))
    if not rows and name.isdigit():
        rows = db.q("SELECT * FROM source_connections WHERE id=?", (int(name),))
    return rows[0] if len(rows) == 1 else None


def _tenant_of(row: dict, target_connection, errors: list[dict]):
    """(connection the row writes to or None, ok). A `target_connection` cell sends the row to that tenant."""
    from fastapi import HTTPException
    from . import target_links
    name = row.get("target_connection")
    if not name:
        return target_connection, True
    conn = _find_connection(name)
    if conn is None:
        errors.append({"line": row.get("line"), "msg": f"unknown or ambiguous tenant connection {name!r}"})
        return None, False
    if target_connection is not None and conn["id"] != target_connection["id"]:
        errors.append({"line": row.get("line"), "msg": f"{row['email']} is for the tenant {conn['name']!r}, "
                                                       f"not {target_connection['name']!r}"})
        return None, False
    try:
        target_links.target_role(conn)
    except HTTPException as e:
        errors.append({"line": row.get("line"), "msg": str(e.detail)})
        return None, False
    return conn, True


def _detail(e) -> str:
    d = getattr(e, "detail", None)
    return str(d.get("msg") if isinstance(d, dict) else d or e)


def apply(server_id: int | None, rows: list[dict], errors: list[dict], target_connection=None) -> dict:
    """`target_connection`: the mailboxes are those of this tenant (server_id is its internal server): no password,
    each new one is linked to it, its mailbox the `target_mailbox` cell or its address. A row with a
    `target_connection` cell (an exported file) goes to that tenant whatever the server chosen. Every row is checked
    before anything is written for it: a refused row leaves no account and no internal server behind."""
    from fastapi import HTTPException
    from . import target_links
    created = updated = 0
    warnings: list[dict] = []
    for row in rows:
        line = row.get("line")
        conn, ok = _tenant_of(row, target_connection, errors)
        if not ok:
            continue
        tenant_srv = target_links.tenant_server(conn, create=False) if conn is not None else None
        sid = (tenant_srv["id"] if tenant_srv is not None else None) if conn is not None else server_id
        ex = db.q1("SELECT * FROM accounts WHERE server_id=? AND email=?", (sid, row["email"])) \
            if sid is not None else None
        mine = None  # tenant: the mailbox config to link with
        if conn is not None:
            row = {**row, "password": "", "login": ""}
            given = {"mailbox": row["target_mailbox"]} if row.get("target_mailbox") else None
            try:
                if ex is not None and ex["target_connection_id"] == conn["id"]:
                    current = db.jload(ex["target_config"], {}) or {}
                    if given is None or str(current.get("mailbox") or "").lower() == given["mailbox"].lower():
                        given = None  # unchanged: the link stays as it is
                    else:
                        given = {**current, **given}
                if given is not None or ex is None:
                    _, mine = target_links.linked_config(conn, given, row["email"])
                    owner = target_links.mailbox_owner(conn["id"], str(mine.get("mailbox") or ""),
                                                       ex["id"] if ex is not None else None)
                    if owner is not None:
                        raise HTTPException(409, f"the mailbox {mine.get('mailbox')} of this tenant is already "
                                                 f"written by {owner['email']}")
            except HTTPException as e:
                errors.append({"line": line, "msg": _detail(e)})
                continue
        elif row.get("target_mailbox"):
            errors.append({"line": line, "msg": "target_mailbox needs a tenant: a target_connection column, or the "
                                                "tenant as destination"})
            continue
        elif not row["password"] and ex is None:
            errors.append({"line": line, "msg": f"missing password for {row['email']}"})
            continue
        sets: dict[str, object] = {}
        pst = None
        if row.get("pst"):
            pst = _find_pst(row["pst"])
            if pst is None:
                warnings.append({"line": line, "msg": f"PST {row['pst']!r} is not on the server: not linked"})
        for t, v in (row.get("options") or {}).items():
            sets[f"opt_{t}"] = int(v)
        if row.get("source"):
            src = row["source"]
            try:
                # a source in the file replaces the current one, a link to a source connection included
                if src["kind"] == wiring.PST:
                    sets.update(source_kind=None, source_config=None, source_secret_enc=None,
                                source_connection_id=None)
                elif (kept := _keep_link(ex, src)) is not None:
                    sets.update(source_config=db.jdump(kept))
                else:
                    linked = ex is not None and ex["source_connection_id"] is not None
                    current = wiring.load_secrets(ex["source_secret_enc"]) if ex is not None and not linked and \
                        ex["source_kind"] == src["kind"] else {}
                    config, secrets = _split_source(src["kind"], src["config"], current)
                    sets.update(source_kind=src["kind"], source_config=db.jdump(config),
                                source_secret_enc=wiring.dump_secrets(secrets), source_connection_id=None)
            except ConnectorError as e:
                errors.append({"line": line, "msg": f"source: {e}"})
                continue
        if pst is not None:
            sets["pst_id"] = pst["id"]
        if ex is not None and (pst is not None or row.get("source") or mine is not None) and db.q1(
                f"SELECT id FROM jobs WHERE account_id=? AND status IN {ACTIVE}", (ex["id"],)):
            errors.append({"line": line, "msg": f"a job is active for {row['email']}: source not changed"})
            continue
        try:
            with db.tx():  # the account, its link and its settings, or nothing
                if ex is not None:
                    if row["password"]:
                        sets.update(password_enc=encrypt(row["password"]), status="new")
                    if row["login"] or row["password"]:
                        sets["login"] = row["login"]
                    aid = ex["id"]
                    if mine is not None:
                        target_links.link(ex, conn, mine)
                elif conn is not None:
                    sid = target_links.tenant_server(conn)["id"]
                    aid = db.ex("INSERT INTO accounts(server_id,email,login,password_enc,created_at) "
                                "VALUES (?,?,'',NULL,?)", (sid, row["email"], time.time())).lastrowid
                    target_links.link(db.q1("SELECT * FROM accounts WHERE id=?", (aid,)), conn, mine)
                else:
                    aid = db.ex("INSERT INTO accounts(server_id,email,login,password_enc,created_at) VALUES (?,?,?,?,?)",
                                (server_id, row["email"], row["login"], encrypt(row["password"]), time.time())).lastrowid
                if sets:
                    db.ex(f"UPDATE accounts SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), aid))
        except HTTPException as e:
            errors.append({"line": line, "msg": _detail(e)})
            continue
        except sqlite3.IntegrityError as e:  # created by another request meanwhile
            errors.append({"line": line, "msg": f"{row['email']}: already exists ({e})"})
            continue
        if ex is not None:
            updated += 1
        else:
            created += 1
    out = {"created": created, "updated": updated, "errors": errors}
    if warnings:  # only when there is something to say: the answer to an old three-column file is unchanged
        out["warnings"] = warnings
    return out


def _cell(v) -> str:
    return "" if v is None else ("true" if v is True else "false" if v is False else str(v))


def _target_cells(r, tenants: dict) -> list[str]:
    """target_connection, target_mailbox of a mailbox written to a tenant (blank otherwise): a re-import sends it back
    to that tenant instead of creating an IMAP account."""
    cid = r["target_connection_id"]
    if cid is None or not r["target_kind"]:
        return ["", ""]
    return [tenants.get(cid, str(cid)), str((db.jload(r["target_config"], {}) or {}).get("mailbox") or "")]


def export(server_id: int | None = None) -> str:
    """One line per account. Source settings of the connectors in use get a column each, secrets excluded."""
    rows = db.q("SELECT a.*, s.name AS server_name, p.filename AS pst_name FROM accounts a "
                "JOIN servers s ON s.id=a.server_id LEFT JOIN psts p ON p.id=a.pst_id "
                + ("WHERE a.server_id=? " if server_id else "") + "ORDER BY s.name, a.email",
                (server_id,) if server_id else ())
    fields: list[str] = []
    for r in rows:
        if r["source_kind"]:
            try:
                for f in registry.role_of(r["source_kind"], "source").fields:
                    if not f.secret and f.name not in fields:
                        fields.append(f.name)
            except ConnectorError:
                pass
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    tenants = {r["id"]: r["name"] for r in db.q("SELECT id, name FROM source_connections")}
    w.writerow(["email", "login", "server", "pst", "mail", "calendar", "contacts", "source_kind",
                *[f"source_{f}" for f in fields], "target_connection", "target_mailbox"])
    for r in rows:
        # linked to a source connection: its settings too (the secret is never written)
        cfg = wiring.source_config(r) if r["source_kind"] and r["source_connection_id"] is not None else \
            db.jload(r["source_config"], {}) or {}
        w.writerow([r["email"], r["login"] or "", r["server_name"], r["pst_name"] or "", int(r["opt_mail"]),
                    int(r["opt_calendar"]), int(r["opt_contacts"]), r["source_kind"] or "",
                    *[_cell(cfg.get(f)) for f in fields], *_target_cells(r, tenants)])
    return buf.getvalue()
