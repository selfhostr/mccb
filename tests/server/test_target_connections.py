"""A Microsoft 365 tenant (a connection) used as destination: the target of an account linked to the connection, the
internal server of a tenant, the write permissions (precheck, Test, Connect with Microsoft, Grant write access), and
a PST migrated into a simulated tenant then filled (fill missing)."""
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from tests.server import connector_fakes as fakes
from tests.server import fake_engine
from tests.server import fake_exchange as fx
from tests.server.fake_engine import make_fake_pst
from tests.server.test_connectors import SRV, log_of, run_job

SCHEMA_100 = Path(__file__).resolve().parents[1] / "fixtures" / "schema-1.0.0.sql"
TENANT = "00000000-0000-0000-0000-000000000000"
CLIENT = "00000000-0000-0000-0000-000000000001"
BOX = "ann@example.com"
READ_ROLES = ["User.Read.All", "Mail.Read", "Calendars.Read", "Contacts.Read", "MailboxSettings.Read", "Tasks.Read.All"]
WRITE_ROLES = ["Mail.ReadWrite", "Calendars.ReadWrite", "Contacts.ReadWrite", "Tasks.ReadWrite.All"]


@pytest.fixture
def graph(monkeypatch):
    from app.connectors import m365, oauth
    monkeypatch.setattr(m365, "_sleep", lambda s: None)
    fake = fx.FakeGraph(mailbox=BOX)
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(fake))
    return fake


def tenant(client, name="Contoso", secret=fx.FakeGraph.SECRET):
    r = client.post("/api/source-connections", json={
        "name": name, "kind": "m365_graph", "config": {"tenant_id": TENANT, "client_id": CLIENT},
        "secrets": {"client_secret": secret}})
    assert r.status_code == 201, r.text
    return r.json()


def tenant_account(client, cid, email=BOX, **extra):
    r = client.post("/api/accounts", json={"target_connection_id": cid, "email": email, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def server(client):
    return client.post("/api/servers", json=SRV).json()["id"]


def run(client, aid, **body):
    r = client.post("/api/runs", json={"account_ids": [aid], **body})
    assert r.status_code == 200, r.text
    out = r.json()
    jobs = out["jobs"] if isinstance(out, dict) else out
    return run_job(client, jobs[0]["id"])


# ------------------------------------------------------------------ schema and upgrade
def test_fresh_schema_has_the_columns(env):
    from app.server import db
    assert "target_connection_id" in {r[1] for r in db.q("PRAGMA table_info(accounts)")}
    assert "connection_id" in {r[1] for r in db.q("PRAGMA table_info(servers)")}


def test_old_database_gains_the_columns(env):
    from app.server import db
    env.db_path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(env.db_path)
    c.executescript(SCHEMA_100.read_text())
    c.execute("INSERT INTO servers(id,name,imap_host,created_at) VALUES (1,'s','h',1)")
    c.execute("INSERT INTO accounts(id,server_id,email,login,created_at) VALUES (1,1,'a@example.test','',1)")
    c.commit()
    c.close()
    db.reset()
    assert db.q1("SELECT target_connection_id FROM accounts WHERE id=1")["target_connection_id"] is None
    assert db.q1("SELECT connection_id FROM servers WHERE id=1")["connection_id"] is None
    db.reset()  # second start: idempotent
    assert db.q1("SELECT COUNT(*) n FROM servers")["n"] == 1


# ------------------------------------------------------------------ an account created for a tenant
def test_create_a_mailbox_in_a_tenant(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    assert a["email"] == BOX and a["has_password"] is False
    assert a["target"] == {"kind": "m365_graph", "config": {"mailbox": BOX, "import_mode": "import_mime",
                                                            "send_invitations": False},
                           "has_secret": True, "connection": {"id": conn["id"], "name": "Contoso",
                                                              "kind": "m365_graph"}}
    # the internal server of the tenant: not on the Servers page, listed with internal=1
    assert client.get("/api/servers").json() == []
    (srv,) = client.get("/api/servers?internal=1").json()
    assert srv["id"] == a["server_id"] and srv["connection_id"] == conn["id"] and srv["name"] == "Contoso"
    assert client.get(f"/api/servers/{srv['id']}").status_code == 200
    assert client.put(f"/api/servers/{srv['id']}", json=SRV).status_code == 409
    assert client.delete(f"/api/servers/{srv['id']}").status_code == 409
    # a second mailbox goes to the same internal server; a tenant mailbox has one account
    b = tenant_account(client, conn["id"], "bob@example.com", target_config={"import_mode": "draft"})
    assert b["server_id"] == a["server_id"] and b["target"]["config"]["import_mode"] == "draft"
    r = client.post("/api/accounts", json={"target_connection_id": conn["id"], "email": BOX})
    assert r.status_code == 409 and r.json()["detail"] == {
        "code": "mailbox_exists", "msg": "this mailbox already exists in this tenant", "account_id": a["id"],
        "pst_id": None}
    # the view of the connection counts its destinations
    got = client.get(f"/api/source-connections/{conn['id']}").json()
    assert got["targets"] == 2 and got["accounts"] == 0 and got["can_target"] is True


def test_create_refusals(client):
    conn = tenant(client)
    sid = server(client)
    url = "/api/accounts"
    assert client.post(url, json={"email": BOX}).status_code == 422
    assert client.post(url, json={"server_id": sid, "target_connection_id": conn["id"], "email": BOX}).status_code == 422
    assert client.post(url, json={"target_connection_id": 999, "email": BOX}).status_code == 404
    assert client.post(url, json={"target_connection_id": conn["id"], "email": "nope"}).status_code == 422
    r = client.post(url, json={"target_connection_id": conn["id"], "email": BOX, "target_config": {"tenant_id": "x"}})
    assert r.status_code == 422 and "comes from the connection" in r.json()["detail"]
    r = client.post(url, json={"target_connection_id": conn["id"], "email": BOX,
                               "target_config": {"import_mode": "fax"}})
    assert r.status_code == 422
    assert client.get("/api/accounts").json() == [] and client.get("/api/servers?internal=1").json() == [
        client.get(f"/api/servers/{sid}").json()]  # nothing created by a refusal
    # a server of a tenant takes no account by server_id, and no account moves in or out of it
    a = tenant_account(client, conn["id"])
    r = client.post(url, json={"server_id": a["server_id"], "email": "x@example.com", "password": "pw"})
    assert r.status_code == 422
    other = client.post(url, json={"server_id": sid, "email": "c@example.com", "password": "pw"}).json()
    assert client.put(f"/api/accounts/{other['id']}", json={"server_id": a["server_id"]}).status_code == 422
    assert client.put(f"/api/accounts/{a['id']}", json={"server_id": sid}).status_code == 422


def test_a_connection_that_cannot_write_is_refused(client):
    """A shared server saved as a connection (imap) holds no secret of its own: it cannot be a destination."""
    r = client.post("/api/source-connections", json={"name": "Old IMAP", "kind": "imap",
                                                     "config": {"host": "imap.example.com"}})
    assert r.status_code == 201, r.text
    assert r.json()["can_target"] is False
    r = client.post("/api/accounts", json={"target_connection_id": r.json()["id"], "email": BOX})
    assert r.status_code == 422 and "cannot be a destination" in r.json()["detail"]


def test_tenant_account_target_stays_the_tenant(client):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    url = f"/api/accounts/{a['id']}/target"
    assert client.put(url, json={"kind": None}).status_code == 422
    assert client.put(url, json={"kind": "imap", "config": {"host": "h", "login": "x"}}).status_code == 422
    other = tenant(client, "Fabrikam")
    assert client.put(url, json={"connection_id": other["id"]}).status_code == 422
    r = client.put(url, json={"connection_id": conn["id"], "config": {"mailbox": BOX, "import_mode": "draft",
                                                                      "root_folder": "Imported"}})
    assert r.status_code == 200, r.text
    assert r.json()["target"]["config"] == {"mailbox": BOX, "import_mode": "draft", "root_folder": "Imported",
                                            "send_invitations": False}


# ------------------------------------------------------------------ linking the target of any account
def test_link_the_target_of_an_account_on_a_server(client):
    from app.server import db
    conn = tenant(client)
    sid = server(client)
    aid = client.post("/api/accounts", json={"server_id": sid, "email": "ann@old.example.com", "password": "pw"}).json()["id"]
    url = f"/api/accounts/{aid}/target"
    db.ex("INSERT INTO items(account_id, pst_id, pst_key, kind, item_key, folder, status, updated_at) "
          "VALUES (?, 0, 'k', 'mail', 'i1', 'INBOX', 'ok', 1)", (aid,))
    # mailbox fields only; secrets and connection fields come from the connection
    r = client.put(url, json={"connection_id": conn["id"], "config": {"client_id": "x", "mailbox": BOX}})
    assert r.status_code == 422 and "client_id" in r.json()["detail"]
    r = client.put(url, json={"connection_id": conn["id"], "secrets": {"client_secret": "x"}})
    assert r.status_code == 422
    assert client.put(url, json={"connection_id": conn["id"], "kind": "imap"}).status_code == 422
    assert client.put(url, json={"connection_id": 999}).status_code == 404
    r = client.put(url, json={"connection_id": conn["id"], "kind": "m365_graph", "config": {"mailbox": BOX}})
    assert r.status_code == 200, r.text
    t = r.json()["target"]
    assert t["connection"]["id"] == conn["id"] and t["has_secret"] is True
    assert t["config"] == {"mailbox": BOX, "import_mode": "import_mime", "send_invitations": False}
    row = db.q1("SELECT * FROM accounts WHERE id=?", (aid,))
    assert row["target_secret_enc"] is None and row["target_connection_id"] == conn["id"]
    assert json.loads(row["target_config"]) == t["config"]
    # another destination: everything is sent again
    assert db.q1("SELECT COUNT(*) n FROM items WHERE account_id=?", (aid,))["n"] == 0
    db.ex("INSERT INTO items(account_id, pst_id, pst_key, kind, item_key, folder, status, updated_at) "
          "VALUES (?, 0, 'k', 'mail', 'i1', 'INBOX', 'ok', 1)", (aid,))
    assert client.put(url, json={"connection_id": conn["id"], "config": {"mailbox": BOX}}).status_code == 200
    assert db.q1("SELECT COUNT(*) n FROM items WHERE account_id=?", (aid,))["n"] == 1  # same: kept
    # an own target again drops the link; back to the server too
    r = client.put(url, json={"kind": "m365_graph", "config": {"tenant_id": TENANT, "client_id": CLIENT,
                                                                "mailbox": BOX}, "secrets": {"client_secret": "own"}})
    assert r.status_code == 200 and r.json()["target"]["connection"] is None
    assert db.q1("SELECT target_connection_id FROM accounts WHERE id=?", (aid,))["target_connection_id"] is None
    assert client.put(url, json={"connection_id": conn["id"]}).json()["target"]["config"]["mailbox"] == \
        "ann@old.example.com"  # no mailbox given: the address of the account
    assert client.put(url, json={"kind": None}).json()["target"]["kind"] is None


def test_delete_and_rename_a_connection_in_use(client):
    from app.server import db
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    r = client.delete(f"/api/source-connections/{conn['id']}")
    assert r.status_code == 409 and r.json()["detail"]["accounts"] == 1
    # the tenant cannot change while mailboxes write to it, the name follows on the internal server
    r = client.put(f"/api/source-connections/{conn['id']}", json={"config": {"tenant_id": TENANT.replace("0", "1"),
                                                                             "client_id": CLIENT}})
    assert r.status_code == 409
    assert client.put(f"/api/source-connections/{conn['id']}", json={"name": "Contoso EU"}).status_code == 200
    assert client.get(f"/api/servers/{a['server_id']}").json()["name"] == "Contoso EU"
    assert client.delete(f"/api/accounts/{a['id']}").status_code == 200
    assert client.delete(f"/api/source-connections/{conn['id']}").status_code == 200
    assert db.q1("SELECT COUNT(*) n FROM servers")["n"] == 0  # its internal server went with it


# ------------------------------------------------------------------ wiring
def test_wiring_merges_the_connection_into_the_target(client, monkeypatch):
    from app.connectors import m365, wiring
    from app.server import db
    conn = tenant(client)
    a = tenant_account(client, conn["id"], target_config={"root_folder": "Old mail"})
    row = db.q1("SELECT * FROM accounts WHERE id=?", (a["id"],))
    assert wiring.target_config(row) == {"mailbox": BOX, "root_folder": "Old mail", "import_mode": "import_mime",
                                         "send_invitations": False, "tenant_id": TENANT, "client_id": CLIENT,
                                         "cloud": "global"}
    assert wiring.target_secrets(row) == {"client_secret": fx.FakeGraph.SECRET}
    assert wiring.target_problem(row) is None
    srv = db.q1("SELECT * FROM servers WHERE id=?", (row["server_id"],))
    targets = wiring.targets_of_account(row, srv)
    assert set(targets) == {"mail", "calendar", "contacts", "tasks"}
    assert isinstance(targets["mail"], m365.GraphTarget) and targets["mail"].root == "Old mail"
    # the connection gone (forced): said before a job starts, never a half-built target
    db.ex("DELETE FROM source_connections WHERE id=?", (conn["id"],))
    row = db.q1("SELECT * FROM accounts WHERE id=?", (a["id"],))
    assert wiring.target_problem(row) == "target connection missing"
    with pytest.raises(Exception, match="target connection missing"):
        wiring.targets_of_account(row, srv)
    from app.server import runs
    monkeypatch.setattr(runs, "source_problem", lambda acc: None)  # the source is fine: the target is not
    r = client.post("/api/runs", json={"account_ids": [a["id"]]})
    assert r.status_code == 422 and "target connection missing" in r.text


# ------------------------------------------------------------------ the tenant test and the write permissions
def test_tenant_test_reports_write_when_used_as_a_destination(client, graph):
    from app.server import db
    conn = tenant(client)
    graph.roles = READ_ROLES
    graph.directory = [{"id": "oid-ann", "mail": BOX, "userType": "Member"}]
    res = client.post(f"/api/source-connections/{conn['id']}/test").json()
    assert res["ok"] is True and res["write"] is False
    assert not any(c["key"] == "mail_write" for c in res["checks"])  # a source only: write not listed
    res = client.post(f"/api/source-connections/{conn['id']}/test?target=1").json()
    checks = {c["key"]: c for c in res["checks"]}
    assert res["ok"] is False and checks["mail_write"]["level"] == "required"
    assert checks["mail_write"]["missing"] == ["Mail.ReadWrite"] and "Mail.ReadWrite" in checks["mail_write"]["msg"]
    assert checks["mail_import"]["level"] == "optional" and checks["tasks_write"]["level"] == "optional"
    tenant_account(client, conn["id"])  # now a destination: checked without asking
    res = client.post(f"/api/source-connections/{conn['id']}/test").json()
    assert res["ok"] is False and {c["key"]: c["ok"] for c in res["checks"]}["mail_write"] is False
    assert db.q1("SELECT last_test_result FROM source_connections")["last_test_result"]
    graph.roles = READ_ROLES + WRITE_ROLES
    res = client.post(f"/api/source-connections/{conn['id']}/test").json()
    assert res["ok"] is True and res["write"] is True
    assert {c["key"]: c["ok"] for c in res["checks"]}["mail_import"] is False  # optional, not granted


def test_testing_a_tenant_mailbox_tests_the_tenant(client, graph):
    conn = tenant(client)
    a = tenant_account(client, conn["id"])
    graph.roles = READ_ROLES
    res = client.post(f"/api/accounts/{a['id']}/test").json()
    # read only: a warning (fill missing can compare), not an error
    assert set(res) == {"target"} and res["target"]["ok"] is True and res["target"]["warning"] is True
    assert "Mail.ReadWrite" in res["target"]["msg"]
    assert client.get(f"/api/accounts/{a['id']}").json()["status"] == "ok"
    graph.roles = READ_ROLES + WRITE_ROLES
    res = client.post(f"/api/accounts/{a['id']}/test").json()
    assert res == {"target": {"ok": True, "msg": "connection successful"}}
    got = client.get(f"/api/accounts/{a['id']}").json()
    assert got["status"] == "ok" and got["last_test_result"] == res
    other = tenant_account(client, conn["id"], "nobody@example.com")
    res = client.post(f"/api/accounts/{other['id']}/test").json()
    assert res["target"]["ok"] is False  # unknown mailbox in the tenant


def test_target_probe_through_the_connection(client, graph):
    conn = tenant(client)
    graph.roles = READ_ROLES
    body = {"role": "target", "connection_id": conn["id"], "config": {"mailbox": BOX}}
    r = client.post("/api/connectors/m365_graph/test", json=body).json()
    assert r["ok"] is True and "Mail.ReadWrite" in r["warning"]  # reached and readable, not writable
    graph.roles = READ_ROLES + WRITE_ROLES
    r = client.post("/api/connectors/m365_graph/test", json=body).json()
    assert r["ok"] is True and "warning" not in r, r
    assert fx.FakeGraph.SECRET not in json.dumps(r)


# ------------------------------------------------------------------ a PST into a tenant, then fill missing
FOLDERS = [(["Inbox"], "mail", "IPF.Note", "inbox", 4), (["Projects"], "mail", "IPF.Note", None, 2)]


def pst_mime(path: list[str], i: int) -> bytes:
    """The message the fake engine builds for this item, as another tool would have put it in the tenant."""
    m = EmailMessage()
    m["From"] = "Hélène Dupré <helene@example.test>"
    m["To"] = "client@example.test"
    m["Subject"] = f"Réunion d'été n°{i} – « {path[-1]} »"
    m["Date"] = format_datetime(datetime(2024, 7, 1, 10, 0, tzinfo=timezone.utc) + timedelta(hours=i))
    m["Message-ID"] = f"<{fake_engine.item_key(path, i)}@fake.pst>"
    m.set_content(f"Bonjour,\n\nCorps accentué éàùç € n°{i}.\n", charset="utf-8")
    return m.as_bytes().replace(b"\n", b"\r\n")


@pytest.fixture
def pst(client, env):
    from app.server.uploads import validate
    old = list(fake_engine.CONFIG["folders"])
    fake_engine.CONFIG.update(folders=FOLDERS, fail_keys=set(), reject_keys=set(), unreadable=set(), delay=0.0,
                              dates={})
    data = make_fake_pst(str(env.data_dir / "src.pst"), 200_000)
    up = client.post("/api/uploads", json={"filename": "ann.pst", "size": len(data), "last_modified": 1}).json()
    cs = up["chunk_size"]
    for n in range(up["chunks"]):
        c = data[n * cs:(n + 1) * cs]
        assert client.put(f"/api/uploads/{up['id']}/chunks/{n}", content=c,
                          headers={"X-Chunk-Sha256": hashlib.sha256(c).hexdigest()}).status_code == 200
    client.post(f"/api/uploads/{up['id']}/complete")
    validate(up["id"])
    yield up["id"]
    fake_engine.CONFIG.update(folders=old)


def mail_in(graph):
    return [m for m in graph.messages.values()]


def test_pst_into_a_tenant_full_migration(client, graph, pst):
    conn = tenant(client)
    a = tenant_account(client, conn["id"], pst_id=pst)
    assert a["pst_id"] == pst and a["source"]["kind"] == "pst"
    job = run(client, a["id"])
    assert job["status"] == "done", log_of(client, job["id"])
    assert len(mail_in(graph)) == 6
    assert sum(1 for m in mail_in(graph) if m["parentFolderId"] == "mf-inbox") == 4
    assert all(m["isDraft"] is False for m in mail_in(graph))  # import_mime
    assert "Route: pst to m365_graph" in log_of(client, job["id"])
    # a rerun writes nothing twice
    job = run(client, a["id"])
    assert job["status"] == "done" and len(mail_in(graph)) == 6


def test_pst_into_a_read_only_tenant_is_stopped_before_writing(client, graph, pst):
    conn = tenant(client)
    graph.roles = READ_ROLES
    a = tenant_account(client, conn["id"], pst_id=pst)
    job = run(client, a["id"])
    assert job["status"] == "failed"
    assert "missing application permission Mail.ReadWrite" in job["error"]
    assert "Grant write access" in job["error"]
    assert mail_in(graph) == []


def test_fill_missing_into_a_tenant(client, graph, pst):
    """The dry run only reads the tenant (no write permission needed); applying needs Mail.ReadWrite."""
    conn = tenant(client)
    for i in (0, 1):  # already in the mailbox, put there by another tool
        raw = pst_mime(["Inbox"], i)
        graph.add_message("mf-inbox", raw, **fx._graph_fields(raw))
    graph.roles = READ_ROLES
    a = tenant_account(client, conn["id"], pst_id=pst)
    dry = run(client, a["id"], mode="fill", dry_run=True, fill={})
    assert dry["status"] == "done", log_of(client, dry["id"])
    m = dry["fill"]["kinds"]["mail"]
    assert (m["source"], m["present"], m["missing"]) == (6, 2, 4), dry["fill"]
    assert len(mail_in(graph)) == 2
    sent = [r for r in graph.requests if not r.url.host.startswith("login.")]
    assert sent and all(r.method == "GET" for r in sent)  # read only
    # applying without the write permission: refused before anything is written, the permission named
    r = client.post(f"/api/jobs/{dry['id']}/fill-apply")
    assert r.status_code == 200, r.text
    job = run_job(client, r.json()["id"])
    assert job["status"] == "failed" and "Mail.ReadWrite" in job["error"], job
    assert len(mail_in(graph)) == 2
    # write granted: the four missing ones are written, nothing else
    graph.roles = READ_ROLES + WRITE_ROLES
    r = client.post(f"/api/jobs/{dry['id']}/fill-apply")
    job = run_job(client, r.json()["id"])
    assert job["status"] == "done", log_of(client, job["id"])
    assert job["fill"]["kinds"]["mail"]["written"] == 4 and len(mail_in(graph)) == 6
    assert "Mail-Advanced.ReadWrite.All is not granted" in log_of(client, job["id"])  # import_mime: said, not blocked


def test_tasks_without_write_drop_out(client, graph, monkeypatch):
    """Tasks.ReadWrite.All missing: the tasks are left out with a warning, the rest goes on."""
    fakes.register()
    try:
        fakes.SOURCES["s"] = fakes.MemoryMailbox({"INBOX": 2})
        conn = tenant(client)
        graph.roles = READ_ROLES + ["Mail.ReadWrite", "Calendars.ReadWrite", "Contacts.ReadWrite"]
        a = tenant_account(client, conn["id"])
        assert client.put(f"/api/accounts/{a['id']}/source", json={"kind": "memory", "config": {"name": "s"},
                                                                   "secrets": {"token": "ok"}}).status_code == 200
        job = run(client, a["id"])
        assert job["status"] == "done", log_of(client, job["id"])
        assert len(mail_in(graph)) == 2
    finally:
        fakes.unregister()


# ------------------------------------------------------------------ CSV
def test_csv_import_into_a_tenant(client):
    conn = tenant(client)
    files = {"file": ("m.csv", b"email\r\nann@example.com\r\nbob@example.com\r\nnope\r\n", "text/csv")}
    r = client.post("/api/accounts/import-csv", files=files, data={"connection_id": str(conn["id"])})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["created"] == 2 and len(out["errors"]) == 1
    accounts = client.get("/api/accounts").json()
    assert sorted(a["email"] for a in accounts) == ["ann@example.com", "bob@example.com"]
    assert all(a["target"]["connection"]["id"] == conn["id"] and a["target"]["config"]["mailbox"] == a["email"]
               for a in accounts)
    assert all(not a["has_password"] for a in accounts)
    # again: updated, not duplicated
    files = {"file": ("m.csv", b"email\r\nann@example.com\r\n", "text/csv")}
    out = client.post("/api/accounts/import-csv", files=files, data={"connection_id": str(conn["id"])}).json()
    assert out["created"] == 0 and out["updated"] == 1
    assert client.post("/api/accounts/import-csv", files=files).status_code == 422  # neither server nor tenant


# ------------------------------------------------------------------ Connect with Microsoft: read and write
@pytest.fixture
def entra(monkeypatch):
    from app.connectors import m365, m365_provision as mp, oauth
    from app.server import api_sources
    monkeypatch.setenv("M365_BOOTSTRAP_CLIENT_ID", "boot-client-1")
    monkeypatch.setattr(m365, "_sleep", lambda s: None)
    monkeypatch.setattr(mp, "_wait", lambda ev, s: ev.wait(0.002))
    api_sources._cache.clear()
    f = fx.FakeEntra()
    f.directory = [{"id": "oid-me", "displayName": "Me", "mail": "me@contoso.test",
                    "userPrincipalName": "me@contoso.test", "proxyAddresses": [], "accountEnabled": True,
                    "assignedLicenses": [{"skuId": "x"}], "userType": "Member"}]
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(f))
    yield f
    with mp._flows_lock:
        flows = list(mp._flows.values())
    for fl in flows:
        fl.cancel.set()


def wait_flow(client, fid, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/api/source-connections/provision/{fid}")
        assert r.status_code == 200, r.text
        if r.json()["status"] in ("done", "error", "expired"):
            return r.json()
        time.sleep(0.01)
    raise AssertionError("flow did not finish")


def granted(entra, sp):
    return {entra.role_value(a["appRoleId"]) for a in entra.assignments if a["principalId"] == sp}


def test_roles_for_each_access():
    from app.connectors import m365_provision as mp
    assert mp.roles_for("read") == (mp.APP_ROLES, ())
    req, opt = mp.roles_for("write")
    assert set(req) == set(READ_ROLES) | set(WRITE_ROLES) and opt == ("Mail-Advanced.ReadWrite.All",)


def test_connect_with_microsoft_read_and_write(client, entra):
    r = client.post("/api/source-connections/provision", json={"access": "write"})
    assert r.status_code == 201, r.text
    res = wait_flow(client, r.json()["flow_id"])
    assert res["status"] == "done" and res["error"] is None, res
    conn = res["connection"]
    sp = conn["provisioned"]["sp_object_id"]
    want = set(READ_ROLES) | set(WRITE_ROLES) | {"Mail-Advanced.ReadWrite.All"}
    assert granted(entra, sp) == want
    (app,) = entra.applications.values()
    assert {entra.role_value(x["id"]) for x in app["requiredResourceAccess"][0]["resourceAccess"]} == want
    assert conn["provisioned"]["access"] == "write" and set(conn["provisioned"]["roles"]) == want
    assert conn["last_test_result"]["ok"] is True and conn["last_test_result"]["write"] is True
    assert {c["key"] for c in conn["last_test_result"]["checks"]} >= {"mail_write", "mail_import"}
    assert client.post("/api/source-connections/provision", json={"access": "all"}).status_code == 422


def test_connect_with_microsoft_write_without_the_optional_role(client, entra):
    """A tenant that does not offer Mail-Advanced.ReadWrite.All: the rest is granted, nothing fails."""
    entra.graph_sp["appRoles"] = [r for r in entra.graph_sp["appRoles"] if r["value"] != "Mail-Advanced.ReadWrite.All"]
    r = client.post("/api/source-connections/provision", json={"access": "write"})
    res = wait_flow(client, r.json()["flow_id"])
    assert res["status"] == "done", res
    assert granted(entra, res["connection"]["provisioned"]["sp_object_id"]) == set(READ_ROLES) | set(WRITE_ROLES)


def test_grant_write_access_extends_the_same_application(client, entra):
    r = client.post("/api/source-connections/provision", json={})
    res = wait_flow(client, r.json()["flow_id"])
    conn = res["connection"]
    assert conn["provisioned"]["access"] == "read" and conn["last_test_result"]["write"] is False
    sp = conn["provisioned"]["sp_object_id"]
    assert granted(entra, sp) == set(READ_ROLES)
    r = client.post(f"/api/source-connections/{conn['id']}/grant-write")
    assert r.status_code == 201, r.text
    assert set(r.json()) == {"flow_id", "user_code", "verification_uri", "expires_in", "interval", "message"}
    res = wait_flow(client, r.json()["flow_id"])
    assert res["status"] == "done" and res["error"] is None, res
    assert len(entra.applications) == 1 and entra.deleted == []  # no second application
    (app,) = entra.applications.values()
    want = set(READ_ROLES) | set(WRITE_ROLES) | {"Mail-Advanced.ReadWrite.All"}
    assert {entra.role_value(x["id"]) for x in app["requiredResourceAccess"][0]["resourceAccess"]} == want
    assert granted(entra, sp) == want
    assert len([a for a in entra.assignments if a["principalId"] == sp]) == len(want)  # nothing granted twice
    after = res["connection"]
    assert after["id"] == conn["id"] and after["config"] == conn["config"]  # same app, same secret
    assert after["provisioned"]["access"] == "write" and after["last_test_result"]["write"] is True
    for s in [*entra.delegated, *entra.passwords.values()]:
        assert s not in json.dumps(res)
    # again: nothing to add, nothing granted twice
    r = client.post(f"/api/source-connections/{conn['id']}/grant-write")
    assert wait_flow(client, r.json()["flow_id"])["status"] == "done"
    assert len([a for a in entra.assignments if a["principalId"] == sp]) == len(want)
    assert len(entra.patches) == 1


def test_grant_write_refusals(client, entra):
    manual = tenant(client)
    r = client.post(f"/api/source-connections/{manual['id']}/grant-write")
    assert r.status_code == 409 and "by hand" in r.json()["detail"]
    assert client.post("/api/source-connections/999/grant-write").status_code == 404


def test_grant_write_in_another_tenant_is_refused(client, entra):
    res = wait_flow(client, client.post("/api/source-connections/provision", json={}).json()["flow_id"])
    entra.tenant_id = "tid-other"
    r = client.post(f"/api/source-connections/{res['connection']['id']}/grant-write")
    out = wait_flow(client, r.json()["flow_id"])
    assert out["status"] == "error" and out["error_code"] == "other_tenant"
    assert entra.patches == []
