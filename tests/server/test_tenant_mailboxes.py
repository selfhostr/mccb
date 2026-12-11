"""A tenant used as destination, after review: what a change of address or of target settings keeps, one account per
tenant mailbox, the jobs of one tenant mailbox one at a time, the tenant mailbox without password or login, Grant
write access on the application in use only, the internal servers, the CSV, and a mailbox filled from a second file
(a PST and an OST of the same person)."""
import hashlib
import json
import sqlite3

import pytest

from tests.server import fake_engine
from tests.server.fake_engine import make_fake_pst
from tests.server.test_connectors import log_of, run_job
from tests.server.test_target_connections import (BOX, CLIENT, FOLDERS, READ_ROLES, SCHEMA_100, TENANT, WRITE_ROLES,
                                                   entra, graph, mail_in, server, tenant, tenant_account, wait_flow)

__all__ = ["entra", "graph"]  # fixtures


def items(aid):
    from app.server import db
    return db.q1("SELECT COUNT(*) n FROM items WHERE account_id=?", (aid,))["n"]


def add_item(aid, key="i1", pst_key="k"):
    from app.server import db
    db.ex("INSERT INTO items(account_id, pst_id, pst_key, kind, item_key, folder, status, updated_at) "
          "VALUES (?, 0, ?, 'mail', ?, 'INBOX', 'ok', 1)", (aid, pst_key, key))


def target_of(aid):
    from app.server import db
    return json.loads(db.q1("SELECT target_config FROM accounts WHERE id=?", (aid,))["target_config"])


# ------------------------------------------------------------------ H1: the address of a tenant mailbox renamed
def test_renaming_the_address_renames_the_tenant_mailbox(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    add_item(a["id"])
    # the case only: the same tenant mailbox, nothing forgotten
    r = client.put(f"/api/accounts/{a['id']}", json={"email": "Ann@Example.com"})
    assert r.status_code == 200, r.text
    assert target_of(a["id"])["mailbox"] == "Ann@Example.com" and items(a["id"]) == 1
    # another address: the mailbox it named follows, in the same update, and what was written is forgotten
    r = client.put(f"/api/accounts/{a['id']}", json={"email": "ann.smith@example.com"})
    assert r.status_code == 200, r.text
    assert r.json()["target"]["config"]["mailbox"] == "ann.smith@example.com" and items(a["id"]) == 0


def test_renaming_the_address_keeps_another_mailbox(client):
    """A mailbox that is not the address of the account (a shared mailbox, say) stays as it is, and so does what was
    written to it."""
    conn = tenant(client)
    a = tenant_account(client, conn["id"], target_config={"mailbox": "shared@example.com"})
    add_item(a["id"])
    r = client.put(f"/api/accounts/{a['id']}", json={"email": "other@example.com"})
    assert r.status_code == 200, r.text
    assert target_of(a["id"])["mailbox"] == "shared@example.com" and items(a["id"]) == 1


def test_renaming_onto_a_mailbox_taken_is_refused(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    b = tenant_account(client, conn["id"], "bob@example.com", target_config={"mailbox": "team@example.com"})
    r = client.put(f"/api/accounts/{a['id']}", json={"email": "TEAM@example.com"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "mailbox_exists"
    assert r.json()["detail"]["account_id"] == b["id"]
    assert client.get(f"/api/accounts/{a['id']}").json()["email"] == BOX  # nothing changed
    r = client.put(f"/api/accounts/{b['id']}", json={"email": BOX})  # same address on the internal server
    assert r.status_code == 409 and r.json()["detail"]["code"] == "mailbox_exists"


# ------------------------------------------------------------------ H2: target settings that keep what was written
def test_settings_that_do_not_change_the_mailbox_keep_what_was_written(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    add_item(a["id"])
    url = f"/api/accounts/{a['id']}/target"
    for cfg in ({"mailbox": BOX, "import_mode": "draft"}, {"mailbox": BOX, "time_zone": "Europe/Paris"},
                {"mailbox": BOX, "send_invitations": True}, {"mailbox": "ANN@example.com"}):
        r = client.put(url, json={"connection_id": conn["id"], "config": cfg})
        assert r.status_code == 200, r.text
        assert items(a["id"]) == 1, cfg
    r = client.put(url, json={"connection_id": conn["id"], "config": {"mailbox": "bob@example.com"}})
    assert r.status_code == 200 and items(a["id"]) == 0  # another mailbox: sent again


def test_another_root_folder_is_asked(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    url = f"/api/accounts/{a['id']}/target"
    # nothing written yet: nothing to ask
    assert client.put(url, json={"connection_id": conn["id"], "config": {"root_folder": "Old"}}).status_code == 200
    add_item(a["id"])
    r = client.put(url, json={"connection_id": conn["id"], "config": {"root_folder": "Older"}})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "root_folder_changed"
    assert target_of(a["id"])["root_folder"] == "Old" and items(a["id"]) == 1  # refused: nothing changed
    r = client.put(url, json={"connection_id": conn["id"], "config": {"root_folder": "Older"}, "resend": False})
    assert r.status_code == 200 and target_of(a["id"])["root_folder"] == "Older" and items(a["id"]) == 1
    r = client.put(url, json={"connection_id": conn["id"], "config": {}, "resend": True})
    assert r.status_code == 200 and "root_folder" not in target_of(a["id"]) and items(a["id"]) == 0


def test_an_own_target_made_a_link_keeps_what_was_written(client):
    """A mailbox that wrote to the tenant with its own settings, linked to the connection of the same tenant: the
    same mailbox, nothing sent twice. An own target with another import mode: the same too."""
    conn = tenant(client)
    sid = server(client)
    aid = client.post("/api/accounts", json={"server_id": sid, "email": BOX, "password": "pw"}).json()["id"]
    url = f"/api/accounts/{aid}/target"
    own = {"kind": "m365_graph", "config": {"tenant_id": TENANT.upper(), "client_id": CLIENT, "mailbox": BOX},
           "secrets": {"client_secret": "own"}}
    assert client.put(url, json=own).status_code == 200
    add_item(aid)
    r = client.put(url, json={**own, "config": {**own["config"], "import_mode": "draft"}})
    assert r.status_code == 200 and items(aid) == 1
    r = client.put(url, json={"connection_id": conn["id"], "config": {"mailbox": BOX.upper()}})
    assert r.status_code == 200, r.text
    assert r.json()["target"]["connection"]["id"] == conn["id"] and items(aid) == 1


# ------------------------------------------------------------------ M1: Grant write access, on the application in use
def test_another_client_id_forgets_the_provisioned_application(client, entra):
    res = wait_flow(client, client.post("/api/source-connections/provision", json={}).json()["flow_id"])
    conn = res["connection"]
    assert conn["provisioned"]
    r = client.put(f"/api/source-connections/{conn['id']}", json={"config": {**conn["config"], "client_id": "other"}})
    assert r.status_code == 200 and r.json()["provisioned"] is None
    r = client.post(f"/api/source-connections/{conn['id']}/grant-write")
    assert r.status_code == 409 and "by hand" in r.json()["detail"]


def test_grant_write_refuses_an_application_not_in_use(client, entra):
    """The application recorded by Connect with Microsoft no longer signs this connection in (changed out of
    band): nothing is added to it, nothing consented."""
    from app.server import db
    res = wait_flow(client, client.post("/api/source-connections/provision", json={}).json()["flow_id"])
    conn = res["connection"]
    cfg = {**conn["config"], "client_id": "someone-else"}
    db.ex("UPDATE source_connections SET config=? WHERE id=?", (json.dumps(cfg), conn["id"]))
    before = len(entra.assignments)
    out = wait_flow(client, client.post(f"/api/source-connections/{conn['id']}/grant-write").json()["flow_id"])
    assert out["status"] == "error" and out["error_code"] == "app_changed", out
    assert entra.patches == [] and len(entra.assignments) == before


def test_grant_write_needs_the_tenant_of_the_connection(client, entra, monkeypatch):
    from app.server import db
    res = wait_flow(client, client.post("/api/source-connections/provision", json={}).json()["flow_id"])
    conn = res["connection"]
    db.ex("UPDATE source_connections SET config=? WHERE id=?",
          (json.dumps({**conn["config"], "tenant_id": ""}), conn["id"]))
    r = client.post(f"/api/source-connections/{conn['id']}/grant-write")
    assert r.status_code == 409 and "tenant ID" in r.json()["detail"]
    from app.connectors import m365_provision as mp

    class Admin:
        def __init__(self, *a):
            pass

        def close(self):
            pass
    f = mp.Flow(kind="grant", cloud="global", client_id="boot-client-1", device={}, tenant_id="",
                app_object_id="x", sp_object_id="y", config={"client_id": CLIENT})
    monkeypatch.setattr(mp, "_signin", lambda flow: "delegated-token")
    monkeypatch.setattr(mp, "Admin", Admin)
    monkeypatch.setattr(mp, "tenant_of", lambda admin, token: ("tid-any", "Any"))
    mp._run_grant(f, lambda *a: None)
    assert f.status == "error" and f.error_code == "other_tenant"  # never skipped for an empty tenant


# ------------------------------------------------------------------ M2: one account per tenant mailbox
def test_one_account_per_tenant_mailbox_on_every_path(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    # create: another address, the same mailbox (case differs)
    r = client.post("/api/accounts", json={"target_connection_id": conn["id"], "email": "x@example.com",
                                           "target_config": {"mailbox": BOX.upper()}})
    assert r.status_code == 409 and r.json()["detail"]["account_id"] == a["id"]
    # PUT target of an account on a server
    sid = server(client)
    other = client.post("/api/accounts", json={"server_id": sid, "email": "z@example.com", "password": "pw"}).json()
    r = client.put(f"/api/accounts/{other['id']}/target", json={"connection_id": conn["id"],
                                                                "config": {"mailbox": "Ann@Example.com"}})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "mailbox_exists"
    # CSV: the row refused, the others go on
    files = {"file": ("m.csv", b"email;target_mailbox;target_connection\r\nc@example.com;ann@EXAMPLE.com;Contoso\r\n"
                               b"d@example.com;;Contoso\r\n", "text/csv")}
    out = client.post("/api/accounts/import-csv", files=files, data={"connection_id": str(conn["id"])}).json()
    assert out["created"] == 1 and len(out["errors"]) == 1 and "already" in out["errors"][0]["msg"]
    # the database itself refuses a second one
    from app.server import db
    with pytest.raises(sqlite3.IntegrityError):
        db.ex("UPDATE accounts SET target_config=? WHERE email='d@example.com'", (json.dumps({"mailbox": BOX}),))


def test_two_jobs_never_write_one_tenant_mailbox_at_once(client):
    """An own target of the same tenant and mailbox as a linked one (an older account): their jobs wait for each
    other, as the jobs of one account do."""
    from app.server import db, runs
    from app.server.worker import Worker
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    sid = server(client)
    b = client.post("/api/accounts", json={"server_id": sid, "email": "b@example.com", "password": "pw"}).json()
    assert client.put(f"/api/accounts/{b['id']}/target", json={
        "kind": "m365_graph", "config": {"tenant_id": TENANT, "client_id": CLIENT, "mailbox": BOX.upper()},
        "secrets": {"client_secret": "own"}}).status_code == 200
    c = client.post("/api/accounts", json={"server_id": sid, "email": "c@example.com", "password": "pw"}).json()
    for aid in (a["id"], b["id"], c["id"]):
        db.ex("UPDATE accounts SET pst_id=NULL WHERE id=?", (aid,))
    db.ex("INSERT INTO psts(id, filename, size, chunk_size, status, created_at, updated_at) VALUES (77, 'x.pst', 1, 1, 'valid', 1, 1)")
    db.ex("UPDATE accounts SET pst_id=77")
    jobs, errors, _ = runs.create_jobs([a["id"], b["id"], c["id"]])
    assert not errors
    keys = {j["account_id"]: db.q1("SELECT target_key FROM jobs WHERE id=?", (j["id"],))["target_key"] for j in jobs}
    assert keys[a["id"]] == keys[b["id"]] and keys[c["id"]] != keys[a["id"]]
    w = Worker(concurrency=3)
    first = w.claim()
    second = w.claim()
    assert {first, second} == {jobs[0]["id"], jobs[2]["id"]}  # b waits for a
    assert w.claim() is None
    db.ex("UPDATE jobs SET status='done' WHERE id=?", (first,))
    assert w.claim() == jobs[1]["id"]


# ------------------------------------------------------------------ M3: a tenant mailbox has no password or login
def test_a_tenant_mailbox_takes_no_password_and_tests_the_tenant(client, graph):
    from app.server import db
    from app.server.security import encrypt
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    url = f"/api/accounts/{a['id']}"
    assert client.put(url, json={"password": "pw"}).status_code == 422
    assert client.put(url, json={"login": "someone"}).status_code == 422
    assert client.put(url, json={"login": "", "options": {"contacts": False}}).status_code == 200
    # what Bulk edit sends when it changes the domain: the login follows the address, ignored
    r = client.put(url, json={"email": "ann@example.org", "login": "ann@example.org"})
    assert r.status_code == 200 and r.json()["target"]["config"]["mailbox"] == "ann@example.org"
    assert client.put(url, json={"email": BOX}).json()["target"]["config"]["mailbox"] == BOX
    # a password stored anyway (an older version): the test is still that of the tenant mailbox
    db.ex("UPDATE accounts SET password_enc=? WHERE id=?", (encrypt("pw"), a["id"]))
    graph.roles = READ_ROLES + WRITE_ROLES
    assert client.post(f"/api/accounts/{a['id']}/test").json() == {"target": {"ok": True,
                                                                             "msg": "connection successful"}}


# ------------------------------------------------------------------ L1: internal servers
def test_one_internal_server_per_connection(client):
    from app.server import db, target_links
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    with pytest.raises(sqlite3.IntegrityError):
        db.ex("INSERT INTO servers(name, imap_host, created_at, connection_id) VALUES ('x', '', 1, ?)", (conn["id"],))
    row = target_links.connection_row(conn["id"])
    assert target_links.tenant_server(row)["id"] == a["server_id"]  # found, never a second one


def test_upgrade_with_duplicate_internal_servers(env):
    """A database written before the unique indexes: duplicates merged or set apart, nothing lost."""
    from app.server import db
    env.db_path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(env.db_path)
    c.executescript(SCHEMA_100.read_text())
    c.commit()
    c.close()
    db.reset()
    for idx in ("servers_connection", "accounts_target_mailbox"):
        db.ex(f"DROP INDEX {idx}")
    db.ex("INSERT INTO source_connections(id, name, kind, config, created_at) VALUES (5, 'T', 'm365_graph', '{}', 1)")
    for sid in (1, 2, 3):
        db.ex("INSERT INTO servers(id, name, imap_host, created_at, connection_id) VALUES (?, 'T', '', 1, 5)", (sid,))
    tgt = json.dumps({"mailbox": "a@example.com"})
    db.ex("INSERT INTO accounts(id, server_id, email, login, created_at, target_kind, target_config, "
          "target_connection_id) VALUES (1, 1, 'a@example.com', '', 1, 'm365_graph', ?, 5)", (tgt,))
    db.ex("INSERT INTO accounts(id, server_id, email, login, created_at) VALUES (2, 2, 'b@example.com', '', 1)")
    db.ex("INSERT INTO accounts(id, server_id, email, login, created_at, target_kind, target_config, "
          "target_connection_id) VALUES (3, 3, 'a@example.com', '', 1, 'm365_graph', ?, 5)",
          (json.dumps({"mailbox": "A@example.com"}),))
    db.reset()
    assert {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='index'")} >= {
        "servers_connection", "accounts_target_mailbox"}
    assert db.q1("SELECT server_id FROM accounts WHERE id=2")["server_id"] == 1  # moved, server 2 deleted
    assert db.q1("SELECT 1 FROM servers WHERE id=2") is None
    assert db.q1("SELECT connection_id FROM servers WHERE id=3")["connection_id"] is None  # kept apart, listed
    assert db.q1("SELECT target_connection_id FROM accounts WHERE id=3")["target_connection_id"] is None
    assert db.q1("SELECT COUNT(*) n FROM accounts")["n"] == 3


def test_create_account_race_is_a_409(client, monkeypatch):
    """Created by another request between the check and the insert: a 409, never a 500, nothing half made."""
    from app.server import target_links
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    monkeypatch.setattr(target_links, "check_free", lambda *args, **kw: None)
    r = client.post("/api/accounts", json={"target_connection_id": conn["id"], "email": "x@example.com",
                                           "target_config": {"mailbox": BOX}})
    assert r.status_code == 409 and r.json()["detail"]["account_id"] == a["id"]
    assert [x["email"] for x in client.get("/api/accounts").json()] == [BOX]


# ------------------------------------------------------------------ L2, L3: CSV
def test_csv_row_refused_leaves_nothing(client, monkeypatch):
    """A row whose settings are refused is checked before anything is written: no account, no internal server."""
    from app.connectors.base import ConnectorError
    from app.server import db, target_links

    def refuse(role, config):
        raise ConnectorError("'mailbox' is refused", ConnectorError.CONFIG)
    conn = tenant(client)
    monkeypatch.setattr(target_links.registry, "normalize_config", refuse)
    files = {"file": ("m.csv", b"email\r\nann@example.com\r\n", "text/csv")}
    out = client.post("/api/accounts/import-csv", files=files, data={"connection_id": str(conn["id"])}).json()
    assert out["created"] == 0 and "refused" in out["errors"][0]["msg"]
    assert db.q1("SELECT COUNT(*) n FROM accounts")["n"] == 0
    assert db.q1("SELECT COUNT(*) n FROM servers")["n"] == 0  # no orphan internal server


def test_csv_export_and_reimport_keep_the_tenant(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"], target_config={"mailbox": "shared@example.com"})
    sid = server(client)
    client.post("/api/accounts", json={"server_id": sid, "email": "imap@example.com", "password": "pw"})
    text = client.get("/api/accounts/export-csv").text
    head, *lines = text.strip().split("\r\n")
    cols = head.split(";")
    assert cols[-2:] == ["target_connection", "target_mailbox"]
    rows = {ln.split(";")[0]: dict(zip(cols, ln.split(";"))) for ln in lines}
    assert rows[BOX]["target_connection"] == "Contoso" and rows[BOX]["target_mailbox"] == "shared@example.com"
    assert rows["imap@example.com"]["target_connection"] == ""
    # imported again into a server: the tenant row goes back to the tenant, no IMAP account is created
    client.delete(f"/api/accounts/{a['id']}")
    files = {"file": ("m.csv", text.encode(), "text/csv")}
    out = client.post("/api/accounts/import-csv", files=files, data={"server_id": str(sid)}).json()
    assert out["errors"] == [] and out["created"] == 1 and out["updated"] == 1, out
    back = next(x for x in client.get("/api/accounts").json() if x["email"] == BOX)
    assert back["target"]["connection"]["id"] == conn["id"] and back["target"]["config"]["mailbox"] == \
        "shared@example.com" and back["server_id"] != sid and not back["has_password"]
    # a tenant unknown here: said for that row
    files = {"file": ("m.csv", b"email;target_connection\r\nz@example.com;Nowhere\r\n", "text/csv")}
    out = client.post("/api/accounts/import-csv", files=files, data={"server_id": str(sid)}).json()
    assert out["created"] == 0 and "Nowhere" in out["errors"][0]["msg"]


# ------------------------------------------------------------------ L4 to L7
def test_policy_of_an_internal_server_is_refused(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    r = client.put(f"/api/servers/{a['server_id']}/policy", json={"max_size_mb": 10})
    assert r.status_code == 409
    assert client.put(f"/api/accounts/{a['id']}/policy", json={"max_size_mb": 10}).status_code == 200


def test_deprovision_refused_while_in_use(client, entra):
    res = wait_flow(client, client.post("/api/source-connections/provision", json={"access": "write"}).json()["flow_id"])
    conn = res["connection"]
    a = tenant_account(client, conn["id"])
    r = client.post(f"/api/source-connections/{conn['id']}/deprovision")
    assert r.status_code == 409 and r.json()["detail"]["accounts"] == 1
    client.delete(f"/api/accounts/{a['id']}")
    assert client.post(f"/api/source-connections/{conn['id']}/deprovision").status_code == 201


def test_file_of_a_mailbox_does_not_change_during_a_job(client):
    from app.server import db
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    db.ex("INSERT INTO psts(id, filename, size, chunk_size, status, created_at, updated_at) VALUES (7, 'a.pst', 1, 1, 'valid', 1, 1)")
    db.ex("INSERT INTO jobs(account_id, status, phase, created_at) VALUES (?, 'running', 'mail', 1)", (a["id"],))
    r = client.put(f"/api/accounts/{a['id']}/pst", json={"pst_id": 7})
    assert r.status_code == 409
    assert client.put(f"/api/accounts/{a['id']}", json={"pst_id": 7}).status_code == 409
    db.ex("UPDATE jobs SET status='done'")
    assert client.put(f"/api/accounts/{a['id']}/pst", json={"pst_id": 7}).json()["pst_id"] == 7


def test_a_route_from_a_tenant_mailbox_to_itself_is_refused(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    r = client.put(f"/api/accounts/{a['id']}/source", json={"connection_id": conn["id"],
                                                            "config": {"mailbox": BOX.upper()}})
    assert r.status_code == 422 and "same mailbox" in r.json()["detail"]
    # another mailbox of the same tenant is fine
    r = client.put(f"/api/accounts/{a['id']}/source", json={"connection_id": conn["id"],
                                                            "config": {"mailbox": "old@example.com"}})
    assert r.status_code == 200, r.text
    # the destination pointed at the source mailbox: refused too
    r = client.put(f"/api/accounts/{a['id']}/target", json={"connection_id": conn["id"],
                                                            "config": {"mailbox": "old@example.com"}})
    assert r.status_code == 422 and "same mailbox" in r.json()["detail"]


def test_source_probe_through_a_connection_takes_its_own_settings(client, monkeypatch):
    """A connection-scoped field in the form of a source probe is not used: the connection's own is."""
    from app.connectors import registry
    conn = tenant(client)
    seen = {}

    class Src:
        def __enter__(self):
            raise registry.ConnectorError("stop", registry.ConnectorError.CONFIG)

        def __exit__(self, *a):
            return False

    def make(kind, config, secrets, ctx=None):
        seen.update(config)
        return Src()
    monkeypatch.setattr(registry, "make_source", make)
    client.post("/api/connectors/m365_graph/test", json={"role": "source", "connection_id": conn["id"],
                                                         "config": {"mailbox": BOX, "client_id": "evil"}})
    assert seen["client_id"] == CLIENT and seen["mailbox"] == BOX


# ------------------------------------------------------------------ a PST and an OST of the same person
def upload(client, env, name):
    from app.server.uploads import validate
    data = make_fake_pst(str(env.data_dir / name), 200_000)
    up = client.post("/api/uploads", json={"filename": name, "size": len(data), "last_modified": 1}).json()
    cs = up["chunk_size"]
    for n in range(up["chunks"]):
        c = data[n * cs:(n + 1) * cs]
        assert client.put(f"/api/uploads/{up['id']}/chunks/{n}", content=c,
                          headers={"X-Chunk-Sha256": hashlib.sha256(c).hexdigest()}).status_code == 200
    client.post(f"/api/uploads/{up['id']}/complete")
    validate(up["id"])
    return up["id"]


@pytest.fixture
def files(client, env):
    old = list(fake_engine.CONFIG["folders"])
    fake_engine.CONFIG.update(folders=FOLDERS, fail_keys=set(), reject_keys=set(), unreadable=set(), delay=0.0,
                              dates={})
    yield upload(client, env, "ann.pst"), upload(client, env, "ann.ost")
    fake_engine.CONFIG.update(folders=old)


def test_pst_then_ost_into_one_tenant_mailbox(client, graph, files):
    """Migrated from the PST, then compared with the OST (which has an archive folder more): only what the OST adds
    is written, the mailbox keeps its PST, each file keeps its own history."""
    from app.server import db
    pst, ost = files
    conn = tenant(client)
    a = tenant_account(client, conn["id"], pst_id=pst)
    r = client.post("/api/runs", json={"account_ids": [a["id"]]})
    job = run_job(client, r.json()[0]["id"])
    assert job["status"] == "done", log_of(client, job["id"])
    assert len(mail_in(graph)) == 6
    # the same address again for the OST: the mailbox is named, so that the OST can be used for it
    r = client.post("/api/accounts", json={"target_connection_id": conn["id"], "email": BOX, "pst_id": ost})
    assert r.status_code == 409 and r.json()["detail"] == {
        "code": "mailbox_exists", "msg": "this mailbox already exists in this tenant", "account_id": a["id"],
        "pst_id": pst}
    # the OST holds one folder more
    fake_engine.CONFIG.update(folders=FOLDERS + [(["Archive"], "mail", "IPF.Note", None, 3)])
    r = client.post("/api/runs", json={"account_ids": [a["id"]], "mode": "fill", "pst_id": ost, "fill": {}})
    assert r.status_code == 200, r.text
    dry = run_job(client, r.json()["jobs"][0]["id"])
    assert dry["status"] == "done", log_of(client, dry["id"])
    assert dry["fill"]["pst"] == {"id": ost, "filename": "ann.ost"} and dry["fill"]["pst_id"] == ost
    m = dry["fill"]["kinds"]["mail"]
    assert (m["source"], m["present"], m["missing"]) == (9, 6, 3), dry["fill"]
    assert "ann.ost" in log_of(client, dry["id"])
    assert len(mail_in(graph)) == 6  # a dry run writes nothing
    # apply from that comparison: from the OST
    r = client.post(f"/api/jobs/{dry['id']}/fill-apply")
    assert r.status_code == 200, r.text
    job = run_job(client, r.json()["id"])
    assert job["status"] == "done", log_of(client, job["id"])
    assert job["fill"]["pst_id"] == ost and job["fill"]["kinds"]["mail"]["written"] == 3
    assert len(mail_in(graph)) == 9
    # the mailbox still has its PST; what each file wrote is kept apart
    assert client.get(f"/api/accounts/{a['id']}").json()["pst_id"] == pst
    keys = {r["pst_key"]: r["n"] for r in db.q("SELECT pst_key, COUNT(*) n FROM items WHERE account_id=? AND "
                                                  "status='ok' GROUP BY pst_key", (a["id"],))}
    assert len(keys) == 2 and sorted(keys.values()) == [3, 6]
    # compared again, nothing is missing any more; a rerun keeps the file it was asked with
    r = client.post(f"/api/jobs/{dry['id']}/retry")
    again = run_job(client, r.json()["id"])
    assert again["fill"]["pst_id"] == ost and again["fill"]["kinds"]["mail"]["missing"] == 0


def test_fill_with_a_file_refusals(client, files):
    from app.server import db
    pst, ost = files
    conn = tenant(client)
    a = tenant_account(client, conn["id"])  # no file of its own: the one given is read
    body = {"account_ids": [a["id"]], "mode": "fill", "fill": {}}
    assert client.post("/api/runs", json={**body, "pst_id": 999}).status_code == 404
    db.ex("UPDATE psts SET status='validating' WHERE id=?", (ost,))
    r = client.post("/api/runs", json={**body, "pst_id": ost})
    assert r.status_code == 422 and "not ready" in r.json()["detail"]
    db.ex("UPDATE psts SET status='valid' WHERE id=?", (ost,))
    out = client.post("/api/runs", json={**body, "pst_id": ost}).json()
    assert out["accounts"][0]["ready"] is True and len(out["jobs"]) == 1
    # one job at a time for a mailbox, whatever file it compares
    out = client.post("/api/runs", json={**body, "pst_id": pst}).json()
    assert out["jobs"] == [] and out["accounts"][0]["blocked"][0]["code"] == "job_active"


def test_switching_the_file_of_a_mailbox_keeps_the_history(client, files):
    pst, ost = files
    conn = tenant(client)
    a = tenant_account(client, conn["id"], pst_id=pst)
    add_item(a["id"], pst_key="pst-key")
    r = client.put(f"/api/accounts/{a['id']}/pst", json={"pst_id": ost})
    assert r.status_code == 200 and r.json()["pst_id"] == ost and items(a["id"]) == 1


def test_cli_fill_with_a_file():
    from app.cli import mccb
    sent = {}

    class Api:
        def call(self, method, path, body=None):
            sent.update(body or {})
            return {"accounts": [{"account_id": 4, "email": BOX, "job_id": 9}], "jobs": [{"id": 9}]}
    assert mccb.cmd_fill(Api(), mccb.build_parser().parse_args(["fill", "4", "--pst", "12"])) == 0
    assert sent["pst_id"] == 12 and sent["mode"] == "fill" and sent["dry_run"] is True
