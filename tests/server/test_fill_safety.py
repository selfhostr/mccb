"""Fill missing never deletes, moves, changes or duplicates anything on the target: a DAV write never lands on a
resource already there, a target folder that cannot be listed stops an apply (and marks a dry run incomplete), the
flags of earlier copies are left alone, a dry run creates nothing, a rerun stays a fill job, and the items a fill
job compares are checked on the target whatever their items row says."""
import logging
import xml.etree.ElementTree as ET

import httpx
import pytest

from app.connectors import dav as cdav
from app.connectors.base import (CONTACTS, MAIL, PRESENT_ON_TARGET, ConnectorError, OutgoingItem, SourceFolder)
from app.server import db
from app.server import fillmatch as fm
from tests.server import connector_fakes as fakes
from tests.server.test_connectors import run_job
from tests.server.test_dav_smartermail import account as dav_account
from tests.server.test_dav_smartermail import session_on, sm, vcf  # noqa: F401 - sm is a fixture
from tests.server.test_fill import dated, fill_route, fill_run, log_of, mail, mem, snapshot  # noqa: F401 - mem
from tests.server.test_fill_index import StrictDav, davf  # noqa: F401 - davf is a fixture


def entry(raw, folder="INBOX"):
    return fm.entry_from_header(folder, raw)


# ------------------------------------------------------------------ 1. DAV: never written over a resource
def test_dav_add_only_put_refuses_an_existing_resource_on_412(sm):
    _src, dst = sm
    dst.inm_500 = False  # a server that answers If-None-Match as RFC 7232 says: 412
    col = "https://dst.test" + dst.add("b64=Q29udGFjdHM", "Contacts", items={"c1.vcf": vcf("c1", "Theirs")})
    s = session_on(dst)
    s.add_only = True
    with pytest.raises(ConnectorError) as e:
        s.put(col, OutgoingItem(CONTACTS, vcf("c1", "Ours").encode(), "<x>", name="c1.vcf"))
    assert str(e.value).startswith(PRESENT_ON_TARGET) and "resource name exists" in str(e.value)
    assert e.value.kind == ConnectorError.REJECTED
    assert b"Theirs" in dst.by_name("Contacts")["c1.vcf"]
    assert [m for m, p in dst.methods if m == "PUT"] == ["PUT"]  # one PUT, with If-None-Match, never If-Match
    assert not s.breaker.blocked(col)


def test_dav_add_only_put_refuses_an_existing_resource_after_a_500(sm):
    _src, dst = sm  # inm_500: SmarterMail answers 500 to If-None-Match over an existing resource
    col = "https://dst.test" + dst.add("b64=Q29udGFjdHM", "Contacts", items={"c1.vcf": vcf("c1", "Theirs")})
    s = session_on(dst)
    s.add_only = True
    with pytest.raises(ConnectorError) as e:
        s.put(col, OutgoingItem(CONTACTS, vcf("c1", "Ours").encode(), "<x>", name="c1.vcf"))
    assert str(e.value).startswith(PRESENT_ON_TARGET)
    assert b"Theirs" in dst.by_name("Contacts")["c1.vcf"]
    assert len(dst.puts()) == 1


def test_dav_add_only_put_writes_a_new_resource_with_if_none_match(sm, monkeypatch):
    _src, dst = sm
    col = "https://dst.test" + dst.add("b64=Q29udGFjdHM", "Contacts")
    seen = []
    real = type(dst).__call__

    def spy(self, req):
        if req.method == "PUT":
            seen.append((req.headers.get("if-none-match"), req.headers.get("if-match")))
        return real(self, req)
    monkeypatch.setattr(type(dst), "__call__", spy)
    s = session_on(dst)
    s.add_only = True
    assert s.put(col, OutgoingItem(CONTACTS, vcf("n1", "New").encode(), "<x>", name="n1.vcf")) == "n1.vcf"
    assert b"New" in dst.by_name("Contacts")["n1.vcf"]
    assert seen == [("*", None)]


def test_dav_target_session_inherits_add_only():
    t = cdav.CardDavTarget({"url": "https://dst.test/dav/me/", "login": "me"}, {"password": "p"})
    assert t.session().add_only is False
    t.add_only = True
    assert t.session().add_only is True


def test_present_at_write_is_skipped_not_an_error(client, mem, monkeypatch):
    """The runner records a write the target refused as 'present' as skipped, and the report says so."""
    aid, box, store = fill_route(client)
    real = fakes.MemorySession.put

    def put(self, folder, item):
        if b"Subject: INBOX 4" in item.raw:
            raise ConnectorError(f"{PRESENT_ON_TARGET}present (resource name exists): 'x' is already there",
                                 ConnectorError.REJECTED)
        return real(self, folder, item)
    monkeypatch.setattr(fakes.MemorySession, "put", put)
    jid = fill_run(client, aid, dry_run=False)
    job = run_job(client, jid)
    assert job["status"] == "done", log_of(client, jid)
    k = job["fill"]["kinds"]["mail"]
    assert (k["written"], k["present_at_write"], k["errors"]) == (3, 1, 0)
    rows = {x["subject"]: x for x in client.get(f"/api/jobs/{jid}/missing").json()["items"]}
    assert rows["INBOX 4"]["status"] == "skipped" and "resource name exists" in rows["INBOX 4"]["error"]


def test_dav_fill_end_to_end_counts_a_resource_of_the_same_name_as_present(client, sm):
    """The target has 'c1.vcf' holding another contact (another UID, another name): the source's c1 would be written
    over it. It is counted present by its resource name, and the apply leaves it as it was."""
    src, dst = sm
    src.add("b64=Q29udGFjdHM", "Contacts", items={"c1.vcf": vcf("c1", "Alice"), "c2.vcf": vcf("c2", "Bob")})
    dst.add("b64=Q29udGFjdHM", "Contacts", items={"c1.vcf": vcf("zzz", "Someone else")})
    aid = dav_account(client)
    jid = fill_run(client, aid, dry_run=False)
    job = run_job(client, jid)
    assert job["status"] == "done", log_of(client, jid)
    k = job["fill"]["kinds"]["contacts"]
    assert (k["present"], k["missing"], k["written"]) == (1, 1, 1), job["fill"]
    assert k["by"] == {"resource": 1}
    held = dst.by_name("Contacts")
    assert b"Someone else" in held["c1.vcf"] and b"Bob" in held["c2.vcf"]
    assert not [m for m, _p in dst.methods if m in ("DELETE", "MOVE", "MKCOL", "MKCALENDAR")]


# ------------------------------------------------------------------ 1. DAV index: all or nothing
def test_dav_index_fails_on_an_incomplete_listing(davf):
    fake, _seen = davf
    fake.add("/book/", "c.vcf", vcf("card-1", "Zoe"))
    real = fake.handle

    def handle(req):
        resp = real(req)
        if req.method == "PROPFIND":  # the server cuts the listing short (RFC 4918 507)
            root = ET.fromstring(resp.content)
            r = ET.SubElement(root, "{DAV:}response")
            ET.SubElement(r, "{DAV:}href").text = "/book/more/"
            ET.SubElement(r, "{DAV:}status").text = "HTTP/1.1 507 Insufficient Storage"
            return httpx.Response(207, content=ET.tostring(root))
        return resp
    fake.transport = httpx.MockTransport(handle)
    book = cdav.DavSession("carddav", {"url": "http://dav.test/book/", "login": "u"}, {"password": "p"})
    with pytest.raises(ConnectorError) as e:
        book.index("http://dav.test/book/", CONTACTS)
    assert not e.value.retryable


def _client_on(transport):
    from app.server.dav import DavClient
    return lambda u, p, v: DavClient(u, p, v, transport=transport)


def test_dav_index_fails_on_an_object_the_multiget_does_not_give_back(davf, monkeypatch):
    fake, _seen = davf
    fake.add("/book/", "a.vcf", vcf("card-1", "Zoe"))
    fake.add("/book/", "B%20c.vcf", vcf("card-2", "Bob"))
    real = fake.handle

    def handle(req):
        if req.method == "REPORT":  # the server leaves the second object out of its answer
            root = ET.fromstring(req.content)
            for h in list(root.findall("{DAV:}href")):
                if "B%20c" in (h.text or ""):
                    root.remove(h)
            req = httpx.Request("REPORT", req.url, headers={"Depth": "1"}, content=ET.tostring(root))
        return real(req)
    monkeypatch.setattr(cdav, "DavClient", _client_on(httpx.MockTransport(handle)))
    book = cdav.DavSession("carddav", {"url": "http://dav.test/book/", "login": "u"}, {"password": "p"})
    with pytest.raises(ConnectorError) as e:
        book.index("http://dav.test/book/", CONTACTS)
    assert "not given back" in str(e.value)


def test_dav_index_fails_on_an_object_it_cannot_parse(davf):
    fake, _seen = davf
    fake.add("/cal/", "a.ics", "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:x\r\nEND:VCALENDAR\r\n")  # broken
    cal = cdav.DavSession("caldav", {"url": "http://dav.test/cal/", "login": "u"}, {"password": "p"})
    with pytest.raises(ConnectorError) as e:
        cal.index("http://dav.test/cal/", "calendar")
    assert "cannot be read" in str(e.value)


def test_dav_index_entries_carry_their_resource_name(davf):
    fake, _seen = davf
    fake.add("/book/", "Card-1.VCF", vcf("other", "Zoe"))
    book = cdav.DavSession("carddav", {"url": "http://dav.test/book/", "login": "u"}, {"password": "p"})
    got = book.index("http://dav.test/book/", CONTACTS)
    assert [e.resource for e in got] == ["card-1.vcf"]
    idx = fm.Index()
    idx.extend(got)
    assert idx.has_name("http://dav.test/book/", "card-1.vcf") and idx.has_name("http://dav.test/book", "CARD-1.vcf")
    assert not idx.has_name("http://dav.test/other/", "card-1.vcf")


# ------------------------------------------------------------------ 2. a folder that cannot be listed
def test_apply_fails_when_a_target_folder_cannot_be_listed(client, mem):
    aid, box, store = fill_route(client)
    store.index_errors["Archive"] = ConnectorError("refused", ConnectorError.REJECTED)
    before = snapshot(store)
    jid = fill_run(client, aid, dry_run=False)
    job = run_job(client, jid)
    assert job["status"] == "failed" and "Archive" in (job["error"] or ""), job
    assert snapshot(store) == before  # nothing written: INBOX 2 (in Archive) would have been copied twice


def test_dry_run_with_a_folder_not_listed_is_incomplete(client, mem):
    aid, box, store = fill_route(client)
    store.index_errors["Archive"] = ConnectorError("refused", ConnectorError.REJECTED)
    jid = fill_run(client, aid)
    job = run_job(client, jid)
    assert job["status"] == "done_with_errors", log_of(client, jid)
    assert [(x["kind"], x["folder"]) for x in job["fill"]["incomplete"]] == [("mail", "Archive")]
    assert "comparison incomplete" in log_of(client, jid)
    got = client.get(f"/api/jobs/{jid}/missing").json()
    assert got["incomplete"][0]["folder"] == "Archive"
    lines = client.get(f"/api/jobs/{jid}/missing.csv").content.decode("utf-8-sig").splitlines()
    assert lines[1].startswith('mail,,Archive,,,,not_compared,"comparison incomplete')


# ------------------------------------------------------------------ 3. flags of earlier copies left alone
def test_apply_never_repairs_flags_nor_cleans_collections(client, mem, monkeypatch):
    from app.server import connector_runner as cr
    calls = []
    monkeypatch.setattr(cr.ConnectorJobRunner, "_repair_flags", lambda self: calls.append("flags"))
    monkeypatch.setattr(cr.davcleanup, "clean", lambda runner, phases: calls.append("clean"))
    aid, box, store = fill_route(client)
    jid = fill_run(client, aid, dry_run=False)
    job = run_job(client, jid)
    assert job["status"] == "done" and calls == []
    # the items written now carry their flags from the write itself
    added = {raw.split(b"Subject: ")[1].split(b"\r\n")[0]: fl for _f, i, raw, fl, _d in store.items if i}
    assert added[b"INBOX 5"] == ["\\Seen"] and added[b"INBOX 4"] == []


# ------------------------------------------------------------------ 4. a dry run creates nothing
def test_dry_run_sessions_are_read_only_from_the_precheck_on(client, mem):
    aid, box, store = fill_route(client)
    jid = fill_run(client, aid)
    run_job(client, jid)
    assert store.sessions and all(s.no_create for s in store.sessions)


def test_read_only_dav_plan_creates_no_collection(sm):
    from app.server.connector_runner import FillReadOnly
    _src, dst = sm  # an account without any address book
    ro = FillReadOnly(session_on(dst))
    plan = ro.plan_folders([SourceFolder(["Contacts"], CONTACTS, special=None)])
    assert list(plan.values())[0].name.endswith("-contacts/")
    assert not [m for m, _p in dst.methods if m.startswith("MK") or m in ("PUT", "DELETE")]
    for name in ("ensure_folder", "put", "delete", "update", "move", "set_flags"):
        with pytest.raises(AttributeError):
            getattr(ro, name)


# ------------------------------------------------------------------ 5. reruns stay fill jobs
def test_batch_retry_failed_keeps_a_fill_job_a_fill_job(client, mem):
    aid, box, store = fill_route(client)
    box.fetch_errors[box.key("INBOX", 5)] = ConnectorError("bad item", ConnectorError.REJECTED)
    r = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill", "dry_run": False, "name": "batch fill"})
    jid = r.json()["jobs"][0]["id"]
    job = run_job(client, jid)
    assert job["status"] == "done_with_errors", log_of(client, jid)
    bid = job["batch_id"]
    assert client.post(f"/api/batches/{bid}/retry-failed").status_code == 200
    assert client.get(f"/api/jobs/{jid}").json()["mode"] == "fill"
    for path in ("retry", "retry-errors"):
        run_job(client, jid)
        r = client.post(f"/api/jobs/{jid}/{path}")
        if r.status_code == 200:
            assert r.json()["mode"] == "fill"


# ------------------------------------------------------------------ 6. an ok row is checked on the target
def test_a_migrated_item_gone_from_the_target_is_missing_again(client, mem):
    aid, box, store = fill_route(client)
    first = fill_run(client, aid, dry_run=False)
    assert run_job(client, first)["status"] == "done"
    n_rows = db.q1("SELECT COUNT(*) n FROM items WHERE account_id=?", (aid,))["n"]
    with store.lock:  # the user deleted INBOX 4 from the target since
        store.items = [x for x in store.items if b"Subject: INBOX 4" not in x[2]]
    dry = fill_run(client, aid)
    job = run_job(client, dry)
    assert job["fill"]["kinds"]["mail"]["missing"] == 1
    assert [x["subject"] for x in client.get(f"/api/jobs/{dry}/missing?status=missing").json()["items"]] == ["INBOX 4"]
    jid = fill_run(client, aid, dry_run=False)
    job = run_job(client, jid)
    assert job["fill"]["kinds"]["mail"]["written"] == 1
    assert db.q1("SELECT COUNT(*) n FROM items WHERE account_id=?", (aid,))["n"] == n_rows  # its row reused
    assert sum(b"Subject: INBOX 4" in x[2] for x in store.items) == 1


# ------------------------------------------------------------------ 7. matching rules
def test_header_matches_are_one_to_one():
    """Two source messages alike (no Message-ID) and one on the target: one present, one missing."""
    idx = fm.Index()
    idx.add(entry(mail(None)))
    assert idx.match(entry(mail(None))) == fm.BY_HEADERS
    assert idx.match(entry(mail(None))) is None


def test_message_id_matches_may_share_one_target_message():
    """The same message twice at the source (same Message-ID): both are the one the target holds."""
    idx = fm.Index()
    idx.add(entry(mail("<same@example.com>")))
    assert idx.match(entry(mail("<same@example.com>"))) == fm.BY_MESSAGE_ID
    assert idx.match(entry(mail("<same@example.com>"))) == fm.BY_MESSAGE_ID


def test_a_message_id_match_is_not_taken_by_a_weak_one_first(client, mem):
    """A source message without a Message-ID compared before the one carrying the target's id never takes it."""
    box = fakes.MemoryMailbox({"A": 1, "B": 1})
    box.custom[("A", 0)] = mail(None)                    # alike by its headers
    box.custom[("B", 0)] = mail("<real@example.com>")    # the very message the target holds
    aid, _box, store = fill_route(client, folders={"A": 1, "B": 1})
    fakes.SOURCES["s"] = box
    with store.lock:
        store.items.clear()
    store.add_foreign("INBOX", mail("<real@example.com>"))
    jid = fill_run(client, aid)
    job = run_job(client, jid)
    k = job["fill"]["kinds"]["mail"]
    assert (k["present"], k["missing"]) == (1, 1) and k["by"] == {"message_id": 1}
    assert [x["folder"] for x in client.get(f"/api/jobs/{jid}/missing?status=missing").json()["items"]] == ["A"]


def test_content_matches_are_one_to_one_for_events_and_contacts():
    idx = fm.Index()
    idx.add(fm.contact_entry("ab", "t1", "Bob", ["bob@example.com"]))
    assert idx.match(fm.contact_entry("x", "s1", "Bob", ["bob@example.com"])) == fm.BY_CONTENT
    assert idx.match(fm.contact_entry("x", "s2", "Bob", ["bob@example.com"])) is None


# ------------------------------------------------------------------ 8. rows given up are not source problems
def test_rows_given_up_are_counted_apart_and_present_rows_compared_again(client, mem):
    from app.server import crash
    from app.server.connector_runner import FILL_PRESENT
    aid, box, store = fill_route(client)
    first = fill_run(client, aid, dry_run=False)
    assert run_job(client, first)["status"] == "done"
    k5 = box.key("INBOX", 5)
    db.ex("UPDATE items SET status='error', error=? WHERE account_id=? AND item_key=?",
          (crash.CRASH_MSG + " earlier", aid, k5))
    k4 = box.key("INBOX", 4)
    db.ex("UPDATE items SET status='skipped', error=? WHERE account_id=? AND item_key=?",
          (FILL_PRESENT + " (headers)", aid, k4))
    with store.lock:
        store.items = [x for x in store.items if b"Subject: INBOX 4" not in x[2]]
    jid = fill_run(client, aid)
    job = run_job(client, jid)
    assert job["status"] == "done", log_of(client, jid)
    k = job["fill"]["kinds"]["mail"]
    assert (k["skipped"], k["unreadable"], k["missing"]) == (1, 0, 1), k
    jid = fill_run(client, aid)  # and again: still done, never done_with_errors for those
    assert run_job(client, jid)["status"] == "done"


# ------------------------------------------------------------------ index coverage
def test_imap_index_folders_keeps_the_personal_namespace_only(monkeypatch):
    from app.connectors import imap as cimap
    from app.server.imap import Mailbox

    class Conn:
        def list(self):
            return [Mailbox(n, ".", []) for n in ("INBOX", "INBOX.Archive", "Other Users.bob.INBOX",
                                                  "Shared.Team", "Orphan")]
    monkeypatch.setattr(cimap, "namespaces", lambda conn: (["INBOX."], ["Other Users."], ["Shared."]))
    s = object.__new__(cimap.ImapSession)
    s.conn = Conn()
    assert s.index_folders(MAIL) == ["INBOX", "INBOX.Archive"]
    monkeypatch.setattr(cimap, "namespaces", lambda conn: ([""], ["Other Users."], ["Shared."]))
    assert s.index_folders(MAIL) == ["INBOX", "INBOX.Archive", "Orphan"]


def test_ews_index_takes_every_mail_folder_class():
    from app.connectors.ews import index_kind
    for cls in ("IPF.Note", "IPF.Note.OutlookHomepage", "IPF.Imap", "IPF", "", None):
        assert index_kind(cls) == MAIL, cls
    assert index_kind("IPF.Appointment") == "calendar" and index_kind("IPF.Contact") == "contacts"
    assert index_kind("", "CalendarFolder") == "calendar"
    assert index_kind("IPF.Contact.GalContacts") is None


def test_jmap_index_pages_until_the_total(monkeypatch):
    from app.connectors.jmap import JmapTarget
    from tests.server.http_fakes import JmapServer
    srv = JmapServer()
    try:
        for i in range(7):
            srv.add_email(dated("INBOX", i), [next(b for b, m in srv.mailboxes.items() if m.get("role") == "inbox")])
        real = srv.m_Email_query

        def capped(a):  # a server that gives fewer ids than the limit asked, before the end
            return real({**a, "limit": min(int(a.get("limit") or 1000), 2)})
        srv.m_Email_query = capped
        s = JmapTarget({"url": srv.url, "auth": "basic", "login": "me", "verify_tls": True}, {"password": "pw"}).session()
        s.connect()
        try:
            assert len(s.index("Inbox", MAIL)) == 7
        finally:
            s.close()
    finally:
        srv.close()


# ------------------------------------------------------------------ audit, source read only
def test_fill_apply_is_audited(client, mem, caplog):
    aid, box, store = fill_route(client)
    dry = fill_run(client, aid)
    run_job(client, dry)
    with caplog.at_level(logging.WARNING, logger="web"):
        assert client.post(f"/api/jobs/{dry}/fill-apply").status_code == 200
    msgs = [r.getMessage() for r in caplog.records]
    assert any("AUDIT fill missing apply requested" in m and f"job={dry}" in m for m in msgs)
    assert any("AUDIT fill missing apply answered" in m for m in msgs)


def test_the_source_of_a_fill_job_is_read_only(client, mem, monkeypatch):
    from app.server import connector_runner as cr
    from app.server import mirror as mm
    seen = []
    real = cr.ConnectorJobRunner._run_fill

    def spy(self, phases):
        seen.append(isinstance(self.source, mm.ReadOnlySource))
        return real(self, phases)
    monkeypatch.setattr(cr.ConnectorJobRunner, "_run_fill", spy)
    aid, box, store = fill_route(client)
    jid = fill_run(client, aid)
    assert run_job(client, jid)["status"] == "done" and seen == [True]
