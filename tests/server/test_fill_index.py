"""Fill missing: TargetSession.index_folders() and index() of m365_graph, exchange_ews, jmap and caldav / carddav,
against the simulated servers. Every folder once, the keys normalised as fillmatch.py does for the source, our import
id read back, a missing folder empty, and no write while indexing."""
from datetime import datetime, timezone

import httpx
import pytest

from app.connectors import dav as cdav
from app.connectors import ews, m365, oauth
from app.connectors.base import CALENDAR, CAP_INDEX, CONTACTS, MAIL, OutgoingItem
from app.connectors.jmap import JmapTarget
from app.server import fillmatch
from tests.server import fake_exchange as fx
from tests.server.dedup_fakes import FakeDav
from tests.server.dedup_fakes import ics as dav_ics
from tests.server.dedup_fakes import vcf as dav_vcf
from tests.server.http_fakes import JmapServer

UTC = timezone.utc
EWS_CONFIG = {"url": "https://ews.example.test/EWS/Exchange.asmx", "login": "me@example.test", "auth": "basic"}
GRAPH_CONFIG = {"tenant_id": "contoso", "client_id": "app-1", "mailbox": "me@contoso.test"}
T_NOON = datetime(2024, 3, 1, 12, 0, tzinfo=UTC).timestamp()

OURS = (b"From: Alice <Alice@Example.TEST>\r\nTo: b@example.test\r\nSubject: Hello\r\nMessage-ID: <1@example.test>\r\n"
        b"Date: Fri, 01 Mar 2024 13:00:00 +0100\r\n\r\nbody\r\n")
FOREIGN = (b"From: =?utf-8?q?Zo=C3=A9?= <zoe@example.test>\r\nTo: me@example.test\r\n"
           b"Subject: =?utf-8?q?R=C3=A9union_=C3=A0?=  demain\r\nMessage-ID: <Other@Example.test>\r\n"
           b"Date: Fri, 01 Mar 2024 12:00:00 +0000\r\n\r\nbody\r\n")
EVENT = (b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r\nBEGIN:VEVENT\r\nUID:ev-1@example.test\r\n"
         b"DTSTAMP:20240301T000000Z\r\nDTSTART;TZID=Europe/Zurich:20240305T100000\r\n"
         b"DTEND;TZID=Europe/Zurich:20240305T110000\r\nSUMMARY:Team  Meeting\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
CARD = (b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:card-1\r\nFN:Zoe Muller\r\nN:Muller;Zoe;;;\r\n"
        b"EMAIL;TYPE=INTERNET:Zoe@Example.com\r\nEND:VCARD\r\n")


def check_ours(e):
    assert e.message_id == "1@example.test"
    assert e.date == T_NOON
    assert e.sender == "alice@example.test"
    assert e.subject == "hello"
    assert e.import_id == "<ns-k1>"


def check_foreign(e):
    assert e.message_id == "other@example.test"
    assert e.date == T_NOON
    assert e.sender == "zoe@example.test"
    assert e.subject == "réunion à demain"
    assert e.import_id is None


def check_event(e):
    assert e.kind == CALENDAR and e.subject == "team meeting" and e.start == "2024-03-05T09:00Z"


def check_card(e):
    assert e.kind == CONTACTS and e.subject == "zoe muller" and e.emails == ("zoe@example.com",)


def test_index_capability_declared():
    for target in (m365.GraphTarget, ews.EwsTarget, JmapTarget, cdav.CalDavTarget, cdav.CardDavTarget):
        assert CAP_INDEX in target.capabilities


# ------------------------------------------------------------------ Graph
@pytest.fixture
def graph(monkeypatch):
    monkeypatch.setattr(m365, "_sleep", lambda s: None)
    fake = fx.FakeGraph()
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(fake))
    fake.mail_folders["sub"] = {"id": "mf-sub", "displayName": "Projects", "parent": "mf-inbox"}
    fake.mail_folders["deep"] = {"id": "mf-deep", "displayName": "2024", "parent": "mf-sub"}
    s = m365.GraphTarget(GRAPH_CONFIG, {"client_secret": fx.FakeGraph.SECRET}).session()
    s.connect()
    yield fake, s
    s.close()


def _graph_reads_only(fake, since):
    sent = [(r.method, r.url.path) for r in fake.requests[since:] if not r.url.host.startswith("login.")]
    assert sent and all(m == "GET" for m, _p in sent), sent


def test_graph_index_mail(graph):
    fake, s = graph
    s.put("mail:@inbox", OutgoingItem(MAIL, OURS, "<ns-k1>"))
    fake.add_message("mf-deleteditems", FOREIGN, **fx._graph_fields(FOREIGN))
    fake.add_message("mf-deep", FOREIGN, **fx._graph_fields(FOREIGN))
    since = len(fake.requests)
    names = s.index_folders(MAIL)
    assert len(names) == len(set(names)) == len(fake.mail_folders)
    assert {"mail:Inbox", "mail:Inbox/Projects", "mail:Inbox/Projects/2024", "mail:Deleteditems"} <= set(names)
    inbox = s.index("mail:Inbox", MAIL)
    assert len(inbox) == 1
    check_ours(inbox[0])
    check_foreign(s.index("mail:Deleteditems", MAIL)[0])
    check_foreign(s.index("mail:Inbox/Projects/2024", MAIL)[0])
    assert s.index("mail:@inbox", MAIL)[0].import_id == "<ns-k1>"  # the plan's well-known spec too
    assert s.index("mail:Nowhere/At all", MAIL) == []
    _graph_reads_only(fake, since)


def test_graph_index_calendar_and_contacts(graph):
    fake, s = graph
    s.put("calendar:@default", OutgoingItem(CALENDAR, EVENT, "<ns-e1>"))
    s.put("contacts:@default", OutgoingItem(CONTACTS, CARD, "<ns-c1>"))
    since = len(fake.requests)
    cals = s.index_folders(CALENDAR)
    assert cals == ["calendar:@default"]
    got = s.index(cals[0], CALENDAR)
    assert len(got) == 1
    check_event(got[0])
    assert got[0].import_id == "<ns-e1>"
    books = s.index_folders(CONTACTS)
    assert books[0] == "contacts:@default"
    cards = s.index(books[0], CONTACTS)
    assert len(cards) == 1
    check_card(cards[0])
    assert cards[0].import_id == "<ns-c1>"
    assert s.index("calendar:Nope", CALENDAR) == []
    _graph_reads_only(fake, since)


# ------------------------------------------------------------------ EWS
@pytest.fixture
def ewsf(monkeypatch):
    monkeypatch.setattr(ews, "_sleep", lambda s: None)
    fake = fx.FakeEws()
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(fake))
    fake.add_folder("projects", "Projects", "inbox")
    fake.add_folder("y2024", "2024", "projects")
    s = ews.EwsTarget(EWS_CONFIG, {"password": "pw"}).session()
    s.connect()
    yield fake, s
    s.close()


FOREIGN_XML = ("<t:Message><t:Subject>Réunion à  demain</t:Subject><t:InternetMessageId>&lt;Other@Example.test&gt;"
               "</t:InternetMessageId><t:DateTimeSent>2024-03-01T12:00:00Z</t:DateTimeSent><t:DateTimeReceived>"
               "2024-03-01T12:00:05Z</t:DateTimeReceived><t:From><t:Mailbox><t:Name>Zoé</t:Name><t:EmailAddress>"
               "zoe@example.test</t:EmailAddress></t:Mailbox></t:From></t:Message>")


def test_ews_index_mail(ewsf):
    fake, s = ewsf
    s.put("mail:@inbox", OutgoingItem(MAIL, OURS, "<ns-k1>"))
    fake.add_item("id-deleteditems", FOREIGN_XML)
    fake.add_item("id-y2024", FOREIGN_XML)
    since = len(fake.calls)
    names = s.index_folders(MAIL)
    assert len(names) == len(set(names))
    assert {"mail:Inbox", "mail:Inbox/Projects", "mail:Inbox/Projects/2024", "mail:Deleteditems",
            "mail:Junkemail"} <= set(names)
    assert not any(n.startswith("mail:Calendar") for n in names)
    inbox = s.index("mail:Inbox", MAIL)
    assert len(inbox) == 1
    check_ours(inbox[0])
    check_foreign(s.index("mail:Deleteditems", MAIL)[0])
    check_foreign(s.index("mail:Inbox/Projects/2024", MAIL)[0])
    assert s.index("mail:Nowhere", MAIL) == []
    assert set(fake.calls[since:]) <= {"FindFolder", "FindItem", "GetItem", "GetFolder"}


def test_ews_index_calendar_and_contacts(ewsf):
    fake, s = ewsf
    s.put("calendar:@default", OutgoingItem(CALENDAR, EVENT, "<ns-e1>"))
    s.put("contacts:@default", OutgoingItem(CONTACTS, CARD, "<ns-c1>"))
    since = len(fake.calls)
    cals = s.index_folders(CALENDAR)
    assert cals == ["calendar:Calendar"]
    got = s.index(cals[0], CALENDAR)
    assert len(got) == 1
    check_event(got[0])
    assert got[0].uid == "ev-1@example.test" and got[0].import_id == "<ns-e1>"
    books = s.index_folders(CONTACTS)
    assert books == ["contacts:Contacts"]
    cards = s.index(books[0], CONTACTS)
    assert len(cards) == 1
    check_card(cards[0])
    assert cards[0].import_id == "<ns-c1>"
    assert set(fake.calls[since:]) <= {"FindFolder", "FindItem", "GetItem", "GetFolder"}


# ------------------------------------------------------------------ JMAP
@pytest.fixture
def jmap():
    srv = JmapServer()
    srv.mailboxes["mb-sub"] = {"id": "mb-sub", "name": "Sub", "parentId": "mb-work", "role": None}
    srv.add_trash()
    s = JmapTarget({"url": srv.url, "auth": "basic", "login": "me", "verify_tls": True}, {"password": "pw"}).session()
    s.connect()
    yield srv, s
    s.close()
    srv.close()


def test_jmap_index_mail_and_contacts(jmap):
    srv, s = jmap
    from app.connectors.base import stamp_import_id
    s.put("Inbox", OutgoingItem(MAIL, stamp_import_id(OURS, "<ns-k1>"), "<ns-k1>"))
    srv.add_email(FOREIGN, ["mb-sub"])
    srv.add_email(FOREIGN, ["mb-trash"])
    s.put("@book:Personal", OutgoingItem(CONTACTS, CARD, "<ns-c1>", name="c1.vcf"))
    since = len(srv.calls)
    names = s.index_folders(MAIL)
    assert sorted(names) == ["Inbox", "Sent", "Trash", "Work", "Work/Sub"]  # the All view is not a folder
    inbox = s.index("Inbox", MAIL)
    assert len(inbox) == 1
    check_ours(inbox[0])
    check_foreign(s.index("Work/Sub", MAIL)[0])
    check_foreign(s.index("Trash", MAIL)[0])
    assert s.index("Nowhere", MAIL) == []
    books = s.index_folders(CONTACTS)
    assert books == ["@book:Personal"]
    cards = s.index(books[0], CONTACTS)
    assert len(cards) == 1
    check_card(cards[0])
    assert s.index("@book:Nope", CONTACTS) == []
    assert not [c for c in srv.calls[since:] if c.endswith("/set") or c.endswith("/import")]


# ------------------------------------------------------------------ CalDAV / CardDAV
class StrictDav(FakeDav):
    """FakeDav that answers 404 for a collection it does not have, and records every method."""

    def __init__(self):
        super().__init__()
        self.methods: list[str] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, req):
        self.methods.append(req.method)
        if req.method == "PROPFIND" and req.url.path not in self.collections:
            return httpx.Response(404)
        return super().handle(req)


@pytest.fixture
def davf(monkeypatch):
    fake = StrictDav()
    fake.collections = {"/cal/": "caldav", "/todo/": "caldav", "/book/": "carddav"}
    real = cdav.DavClient
    monkeypatch.setattr(cdav, "DavClient", lambda u, p, v: real(u, p, v, transport=fake.transport))
    seen = {}

    def discover(self, kind, url, email, host, create, component="VEVENT"):
        seen["create"] = create
        return ("http://dav.test/cal/" if kind == "caldav" else "http://dav.test/book/"), "http://dav.test/"

    def listing(self, kind, coll, home, privileges=False):
        if kind == "carddav":
            return [("http://dav.test/book/", "Contacts", [], True)]
        return [("http://dav.test/cal/", "Agenda", ["VEVENT", "VTODO"], True),
                ("http://dav.test/todo/", "Tasks", ["VTODO"], True)]

    monkeypatch.setattr(real, "_discover", discover)
    monkeypatch.setattr(real, "listing", listing)
    return fake, seen


def test_dav_index(davf):
    fake, seen = davf
    fake.add("/cal/", "a.ics", dav_ics("ev-1@example.test", "Team  Meeting"))
    fake.add("/cal/", "t.ics", "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VTODO\r\nUID:t1\r\nSUMMARY:x\r\n"
                               "END:VTODO\r\nEND:VCALENDAR\r\n")
    fake.add("/book/", "c.vcf", dav_vcf("card-1", "Zoe Muller", emails=("Zoe@Example.com",)))
    cal = cdav.DavSession("caldav", {"url": "http://dav.test/cal/", "login": "u"}, {"password": "p"})
    book = cdav.DavSession("carddav", {"url": "http://dav.test/book/", "login": "u"}, {"password": "p"})
    names = cal.index_folders(CALENDAR)
    assert names == ["http://dav.test/cal/"] and seen["create"] is False  # discovery never creates a collection
    got = cal.index(names[0], CALENDAR)
    assert len(got) == 1  # the task is not an event
    check_event(got[0])
    assert got[0].uid == "ev-1@example.test"
    assert book.index_folders(CONTACTS) == ["http://dav.test/book/"]
    cards = book.index("http://dav.test/book/", CONTACTS)
    assert len(cards) == 1
    check_card(cards[0])
    assert cards[0].uid == "card-1"
    assert cal.index("http://dav.test/gone/", CALENDAR) == []
    assert set(fake.methods) <= {"PROPFIND", "REPORT"}
    # the same keys as the source side computes from the same object
    assert fillmatch.entry_from_object("x", CALENDAR, dav_ics("ev-1@example.test", "Team  Meeting").encode()).start \
        == got[0].start
