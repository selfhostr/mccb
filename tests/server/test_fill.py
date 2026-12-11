"""Fill missing (docs/fill-missing.md): the matching rules (pure), then dry run, apply and rerun through the API and the
real runner against the in-memory connectors: nothing is written by a dry run, nothing on the target is ever deleted
or changed, a rerun never duplicates."""
from datetime import datetime, timedelta, timezone

import pytest

from app.connectors.base import CALENDAR, CONTACTS, MAIL
from app.server import fillmatch as fm
from tests.server import connector_fakes as fakes
from tests.server.test_connectors import log_of, make_account, run_job

UTC = timezone.utc


def mail(mid=None, date="Fri, 01 Mar 2024 12:00:00 +0000", sender="Alice <alice@example.com>", subject="Hello",
         extra=""):
    head = ""
    if mid:
        head += f"Message-ID: {mid}\r\n"
    if date:
        head += f"Date: {date}\r\n"
    if sender:
        head += f"From: {sender}\r\n"
    if subject is not None:
        head += f"Subject: {subject}\r\n"
    return (head + extra + "To: bob@example.com\r\n\r\nbody\r\n").encode("utf-8")


def index_of(*raws, folder="INBOX", tolerance=fm.DEFAULT_TOLERANCE):
    idx = fm.Index(tolerance=tolerance)
    for r in raws:
        idx.add(fm.entry_from_header(folder, r))
    return idx


# ------------------------------------------------------------------ matching
def test_message_id_matches_whatever_the_brackets_case_and_spaces():
    idx = index_of(mail("<ABC.1@Example.com>"))
    assert idx.match(fm.entry_from_header("x", mail(" <abc.1@example.com> "))) == fm.BY_MESSAGE_ID
    assert idx.match(fm.entry_from_header("x", mail("<abc.2@example.com>", subject="Other"))) is None


def test_without_message_id_date_from_and_subject_decide():
    idx = index_of(mail(None))
    assert idx.match(fm.entry_from_header("x", mail(None))) == fm.BY_HEADERS
    assert idx.match(fm.entry_from_header("x", mail(None, subject="Hello again"))) is None
    assert idx.match(fm.entry_from_header("x", mail(None, sender="carol@example.com"))) is None
    assert idx.match(fm.entry_from_header("x", mail(None, date=None))) is None  # no date: never by the headers


def test_date_tolerance_and_time_zones():
    idx = index_of(mail(None, date="Fri, 01 Mar 2024 13:00:00 +0100"))  # 12:00 UTC
    assert idx.match(fm.entry_from_header("x", mail(None, date="Fri, 01 Mar 2024 12:00:04 +0000"))) == fm.BY_HEADERS
    assert idx.match(fm.entry_from_header("x", mail(None, date="Fri, 01 Mar 2024 12:00:10 +0000"))) is None
    wide = index_of(mail(None), tolerance=30)
    assert wide.match(fm.entry_from_header("x", mail(None, date="Fri, 01 Mar 2024 12:00:10 +0000"))) == fm.BY_HEADERS


def test_header_encodings_are_compared_decoded():
    def idx():
        out = fm.Index()
        out.add(fm.mail_entry("INBOX", "<m1@example.com>", datetime(2024, 3, 1, 12, tzinfo=UTC), "alice@example.com",
                              "Réunion   de  lundi"))  # as Graph gives it: decoded, its own spacing
        return out
    src = fm.entry_from_header("x", mail(None, subject="=?utf-8?q?R=C3=A9union_de?=\r\n lundi",
                                         sender="=?iso-8859-1?q?Alice_D=E9?= <ALICE@EXAMPLE.COM>"))
    assert src.subject == "réunion de lundi" and src.sender == "alice@example.com"
    assert idx().match(src) == fm.BY_HEADERS
    raw8 = "Date: Fri, 01 Mar 2024 12:00:00 +0000\r\nFrom: alice@example.com\r\nSubject: Réunion de lundi\r\n\r\n"
    assert idx().match(fm.entry_from_header("x", raw8.encode("utf-8"))) == fm.BY_HEADERS  # 8-bit header
    assert idx().match(fm.entry_from_header("x", raw8.encode("latin-1"))) == fm.BY_HEADERS


def test_duplicated_message_ids_are_told_apart():
    """Some mailers reuse a Message-ID: the same id with another subject, or months apart, is another message."""
    idx = index_of(mail("<dup@example.com>", subject="Invoice March"))
    same = fm.entry_from_header("x", mail("<dup@example.com>", subject="Invoice March"))
    other = fm.entry_from_header("x", mail("<dup@example.com>", date="Mon, 01 Jul 2024 08:00:00 +0000",
                                           subject="Invoice July"))
    assert idx.match(same) == fm.BY_MESSAGE_ID
    assert idx.match(other) is None
    # the same id and subject months apart: not the same message either (the date must be close)
    later = fm.entry_from_header("x", mail("<dup@example.com>", date="Mon, 01 Jul 2024 08:00:00 +0000",
                                           subject="Invoice March"))
    assert idx.match(later) is None
    # another subject the same day: the id alone does not make it the same message
    tagged = fm.entry_from_header("x", mail("<dup@example.com>", date="Fri, 01 Mar 2024 12:00:30 +0000",
                                            subject="[EXT] Invoice March"))
    assert idx.match(tagged) is None
    # one side without a subject: the id and the date decide
    bare = index_of(mail("<bare@example.com>", subject=""))
    assert bare.match(fm.entry_from_header("x", mail("<bare@example.com>", date="Fri, 01 Mar 2024 18:00:00 +0000",
                                                     subject="Hello"))) == fm.BY_MESSAGE_ID


def test_message_id_without_a_date_needs_the_same_subject():
    idx = index_of(mail("<nd@example.com>", date=None, subject="Hello"))
    assert idx.match(fm.entry_from_header("x", mail("<nd@example.com>", subject="Hello"))) == fm.BY_MESSAGE_ID
    idx = index_of(mail("<nd@example.com>", date=None, subject=""))
    assert idx.match(fm.entry_from_header("x", mail("<nd@example.com>", subject="Hello"))) is None


def test_another_message_id_on_the_target_is_another_message():
    """The headers fallback never takes a target message whose own Message-ID differs from the source's."""
    idx = index_of(mail("<new-id@target.example.com>"))
    assert idx.match(fm.entry_from_header("x", mail("<orig@example.com>"))) is None
    # without a Message-ID on one side, the headers decide (weaker, reported as such)
    assert idx.match(fm.entry_from_header("x", mail(None))) == fm.BY_HEADERS


def test_generated_message_ids_count_as_none():
    assert fm.norm_mid("<0123abc@pst-import.invalid>") is None
    idx = index_of(mail("<0123abc@pst-import.invalid>", subject="A"))
    assert idx.match(fm.entry_from_header("x", mail("<0123abc@pst-import.invalid>", subject="B"))) is None


def test_x500_sender_does_not_make_a_difference():
    e = fm.mail_entry("Inbox", None, "2024-03-01T12:00:00Z", "/O=EXCHANGELABS/OU=EXCHANGE ADMINISTRATIVE GROUP/CN=ALICE",
                      "Hello")
    idx = fm.Index()
    idx.add(e)
    assert idx.match(fm.entry_from_header("x", mail(None))) == fm.BY_HEADERS


def test_import_id_counts_as_present():
    idx = index_of(mail("<a@example.com>", extra="X-PST-Import-Id: <ns-1>\r\n"))
    probe = fm.entry_from_header("x", mail("<b@example.com>", subject="Z", extra="X-PST-Import-Id: <ns-1>\r\n"))
    assert idx.match(probe) == fm.BY_IMPORT_ID


def test_moved_mail_is_found_in_another_folder():
    idx = fm.Index()
    idx.add(fm.entry_from_header("Archive/2024", mail("<moved@example.com>")))
    assert idx.match(fm.entry_from_header("INBOX", mail("<moved@example.com>"))) == fm.BY_MESSAGE_ID


ICS = """BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//example//EN\r\nBEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20240101T000000Z\r
DTSTART{start}\r\nDTEND{end}\r\nSUMMARY:{summary}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"""


def ics(uid="u1", start=";TZID=Europe/Zurich:20240305T100000", end=";TZID=Europe/Zurich:20240305T110000",
        summary="Team"):
    return ICS.format(uid=uid, start=start, end=end, summary=summary).encode()


def test_calendar_by_uid_else_summary_and_start():
    idx = fm.Index()
    idx.add(fm.entry_from_object("cal", CALENDAR, ics()))
    assert idx.match(fm.entry_from_object("x", CALENDAR, ics(summary="Renamed"))) == fm.BY_UID
    idx = fm.Index()  # the entry above answers for the event of its UID: a fresh index for the content rule
    idx.add(fm.entry_from_object("cal", CALENDAR, ics()))
    # another UID (a tool made new ones), the same instant written in UTC
    utc = fm.entry_from_object("x", CALENDAR, ics(uid="other", start=":20240305T090000Z", end=":20240305T100000Z",
                                                  summary="team"))
    assert idx.match(utc) == fm.BY_CONTENT
    later = fm.entry_from_object("x", CALENDAR, ics(uid="other", start=":20240305T100000Z", end=":20240305T110000Z"))
    assert idx.match(later) is None
    allday = fm.Index()
    allday.add(fm.event_entry("cal", "x1", "Holiday", datetime(2024, 3, 5).date()))
    probe = fm.entry_from_object("x", CALENDAR, ics(uid="x2", start=";VALUE=DATE:20240305", end=";VALUE=DATE:20240306",
                                                    summary="Holiday"))
    assert allday.match(probe) == fm.BY_CONTENT


VCF = "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{fn}\r\nN:;;;;\r\n{emails}END:VCARD\r\n"


def vcf(uid="c1", fn="Alice Example", emails=("alice@example.com",)):
    return VCF.format(uid=uid, fn=fn, emails="".join(f"EMAIL:{e}\r\n" for e in emails)).encode()


def test_contacts_by_uid_else_name_and_addresses():
    idx = fm.Index()
    idx.add(fm.entry_from_object("ab", CONTACTS, vcf()))
    assert idx.match(fm.entry_from_object("x", CONTACTS, vcf(fn="Renamed"))) == fm.BY_UID
    idx = fm.Index()
    idx.add(fm.entry_from_object("ab", CONTACTS, vcf()))
    assert idx.match(fm.entry_from_object("x", CONTACTS, vcf(uid="c9", emails=("ALICE@example.com",)))) == fm.BY_CONTENT
    assert idx.match(fm.entry_from_object("x", CONTACTS, vcf(uid="c9", emails=("a2@example.com",)))) is None
    graph = fm.contact_entry("ab", None, "Bob", ["Bob@Example.com", "b2@example.com"])
    idx.add(graph)
    assert idx.match(fm.contact_entry("x", "z", "bob", ["b2@example.com", "bob@example.com"])) == fm.BY_CONTENT


def test_unreadable_objects_give_no_entry():
    assert fm.entry_from_object("x", CALENDAR, b"not ical") is None
    assert fm.entry_from_item("x", MAIL, b"") is not None  # an empty header is still an entry, never matched by it


def test_date_range():
    assert fm.parse_day("2024-03-01") == datetime(2024, 3, 1, tzinfo=UTC).timestamp()
    before = fm.parse_day("2024-03-01")
    assert fm.outside(before, None, before) and not fm.outside(before - 1, None, before)
    assert not fm.outside(None, None, before)
    with pytest.raises(ValueError):
        fm.parse_day("01/03/2024")


# ------------------------------------------------------------------ jobs (memory connectors)
@pytest.fixture
def mem():
    fakes.register()
    yield fakes
    fakes.unregister()


T0 = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)


def dated(folder: str, i: int, mid: bool = True) -> bytes:
    when = (T0 + timedelta(hours=i)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    return mail(f"<{folder}.{i}@example.com>" if mid else None, date=when, subject=f"{folder} {i}")


def fill_route(client, folders=None):
    """A source of INBOX (6) and Projects (3); the target already holds most of it, put there by another tool."""
    box = fakes.MemoryMailbox(folders or {"INBOX": 6, "Projects": 3})
    for name, n in box.folders.items():
        for i in range(n):
            box.custom[(name, i)] = dated(name, i, mid=not (name == "Projects" and i == 2))
    fakes.SOURCES["s"] = box
    store = fakes.MemoryStore()
    fakes.TARGETS["t"] = store
    store.add_foreign("INBOX", dated("INBOX", 0))
    store.add_foreign("INBOX", dated("INBOX", 1))
    store.add_foreign("Archive", dated("INBOX", 2))          # moved by the user after the migration
    store.add_foreign("INBOX", dated("INBOX", 3).replace(b"Message-ID: <INBOX.3@example.com>",
                                                         b"Message-ID: <rewritten@target.example.com>"))
    store.add_foreign("Projects", dated("Projects", 0))
    store.add_foreign("Projects", dated("Projects", 2, mid=False))  # no Message-ID on either side
    store.add_foreign("Other", mail("<unrelated@example.com>", subject="not from the source"))
    aid = make_account(client)
    assert client.put(f"/api/accounts/{aid}/source", json={"kind": "memory", "config": {"name": "s"},
                                                           "secrets": {"token": "ok"}}).status_code == 200
    assert client.put(f"/api/accounts/{aid}/target", json={"kind": "memory", "config": {"name": "t"}}).status_code == 200
    return aid, box, store


def fill_run(client, aid, dry_run=True, **opts):
    r = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill", "dry_run": dry_run, "fill": opts})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["accounts"][0]["ready"], out
    return out["jobs"][0]["id"]


def snapshot(store):
    return [(f, i, raw, list(fl)) for f, i, raw, fl, _d in store.items]


def test_dry_run_lists_the_missing_items_and_writes_nothing(client, mem):
    aid, box, store = fill_route(client)
    before = snapshot(store)
    calls = []
    store.on_put = calls.append
    jid = fill_run(client, aid)
    job = run_job(client, jid)
    assert job["status"] == "done", log_of(client, jid)
    assert job["mode"] == "fill" and job["fill"]["dry_run"] is True
    m = job["fill"]["kinds"]["mail"]
    # INBOX 3 (another Message-ID on the target), 4, 5 and Projects 1 are missing; INBOX 2 moved to Archive is present
    assert (m["source"], m["present"], m["missing"]) == (9, 5, 4), job["fill"]
    assert m["by"] == {"message_id": 4, "headers": 1}
    assert snapshot(store) == before and calls == []
    got = client.get(f"/api/jobs/{jid}/missing?status=missing").json()
    assert got["total"] == 4 and got["incomplete"] == []
    assert sorted(x["subject"] for x in got["items"]) == ["INBOX 3", "INBOX 4", "INBOX 5", "Projects 1"]
    assert all(x["sender"] == "alice@example.com" and x["date"] for x in got["items"])
    # the one found by its headers only is listed too, with its own status
    weak = client.get(f"/api/jobs/{jid}/missing?status=present_by_headers").json()["items"]
    assert [x["subject"] for x in weak] == ["Projects 2"]
    assert client.get(f"/api/jobs/{jid}/missing").json()["total"] == 5
    assert client.get(f"/api/jobs/{jid}/missing?weak=false").json()["total"] == 4
    assert [x["status"] for x in client.get(f"/api/jobs/{jid}/missing?weak=true").json()["items"]] == [
        "present_by_headers"]
    csv = client.get(f"/api/jobs/{jid}/missing.csv")
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    lines = csv.content.decode("utf-8-sig").splitlines()
    assert lines[0].startswith("kind,folder,target_folder,date_utc,from,subject") and len(lines) == 6
    assert sum(",present_by_headers," in x for x in lines) == 1
    folders = {f["folder"]: f for f in job["fill"]["folders"]}
    assert (folders["INBOX"]["missing"], folders["Projects"]["missing"]) == (3, 1)
    assert "dry run" in log_of(client, jid)


def test_apply_writes_only_the_missing_items_then_a_rerun_writes_nothing(client, mem):
    aid, box, store = fill_route(client)
    foreign = snapshot(store)
    dry = fill_run(client, aid)
    run_job(client, dry)
    r = client.post(f"/api/jobs/{dry}/fill-apply")
    assert r.status_code == 200, r.text
    jid = r.json()["id"]
    job = run_job(client, jid)
    assert job["status"] == "done", log_of(client, jid)
    assert job["fill"]["dry_run"] is False and job["fill"]["kinds"]["mail"]["written"] == 4
    assert snapshot(store)[:len(foreign)] == foreign  # nothing of the target changed
    added = store.items[len(foreign):]
    assert sorted((f, raw.split(b"Subject: ")[1].split(b"\r\n")[0].decode()) for f, _i, raw, _fl, _d in added) == [
        ("INBOX", "INBOX 3"), ("INBOX", "INBOX 4"), ("INBOX", "INBOX 5"), ("Projects", "Projects 1")]
    assert all(i.startswith("<src-") for _f, i, _r, _fl, _d in added)
    items = client.get(f"/api/jobs/{jid}/missing").json()["items"]
    assert sorted(x["status"] for x in items) == ["present_by_headers"] + ["written"] * 4
    # a rerun (retry of the job, or a new apply): compared again, nothing written twice
    r = client.post(f"/api/jobs/{jid}/retry")
    assert r.status_code == 200 and r.json()["mode"] == "fill"
    job = run_job(client, jid)
    assert job["status"] == "done"
    assert job["fill"]["kinds"]["mail"]["missing"] == 0 and job["fill"]["kinds"]["mail"]["by"]["migrated"] == 4
    assert len(store.items) == len(foreign) + 4 and max(store.copies().values()) == 1


def test_apply_into_a_separate_folder_keeps_the_tree(client, mem):
    aid, box, store = fill_route(client)
    jid = fill_run(client, aid, dry_run=False, into="recovered", recovered_folder="Recovered items 2026-12-11")
    job = run_job(client, jid)
    assert job["status"] == "done", log_of(client, jid)
    added = sorted({f for f, i, *_ in store.items if i})
    assert added == ["Recovered items 2026-12-11/INBOX", "Recovered items 2026-12-11/Projects"]
    # a rerun finds them where they were written (whole mailbox): nothing twice
    second = fill_run(client, aid, dry_run=False, into="recovered", recovered_folder="Recovered items 2026-12-12")
    job = run_job(client, second)
    assert job["fill"]["kinds"]["mail"]["missing"] == 0
    assert sum(1 for _f, i, *_ in store.items if i) == 4


def test_scope_folder_counts_a_moved_mail_as_missing(client, mem):
    aid, box, store = fill_route(client)
    jid = fill_run(client, aid, scope="folder")
    job = run_job(client, jid)
    assert job["fill"]["kinds"]["mail"]["missing"] == 5  # INBOX 2 is in Archive, not in INBOX
    assert job["fill"]["options"]["scope"] == "folder"


def test_date_range_leaves_items_out(client, mem):
    aid, box, store = fill_route(client)
    jid = fill_run(client, aid, before="2024-03-02")
    job = run_job(client, jid)
    assert job["fill"]["kinds"]["mail"]["filtered"] == 0  # every item is on 2024-03-01
    jid = fill_run(client, aid, before="2024-03-01")
    job = run_job(client, jid)
    k = job["fill"]["kinds"]["mail"]
    assert (k["filtered"], k["missing"], k["present"]) == (9, 0, 0)


def test_requests_refused_and_guards(client, mem, monkeypatch):
    aid, box, store = fill_route(client)
    r = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill", "fill": {"before": "2024/03/01"}})
    assert r.status_code == 422
    r = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill",
                                       "fill": {"after": "2024-03-02", "before": "2024-03-01"}})
    assert r.status_code == 422
    jid = fill_run(client, aid)
    again = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill"}).json()
    assert again["jobs"] == [] and again["accounts"][0]["blocked"][0]["code"] == "job_active"
    run_job(client, jid)
    assert client.post(f"/api/jobs/{jid}/delta").status_code == 409
    normal = client.post("/api/runs", json={"account_ids": [aid]}).json()[0]["id"]
    assert client.get(f"/api/jobs/{normal}/missing").status_code == 409
    assert client.post(f"/api/jobs/{normal}/fill-apply").status_code == 409
    client.post(f"/api/jobs/{normal}/stop")
    monkeypatch.setattr(fakes.MemoryTarget, "capabilities", frozenset())
    out = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill"}).json()
    assert out["jobs"] == [] and out["accounts"][0]["blocked"][0]["code"] == "no_index"


def test_dry_run_target_is_read_only():
    from app.server.connector_runner import FillReadOnly

    class S:
        def put(self, *a):
            raise AssertionError("written")

        def index(self, folder, kind):
            return []
    ro = FillReadOnly(S())
    assert ro.index("INBOX", MAIL) == []
    for name in ("put", "ensure_folder", "delete", "delete_many", "update", "set_flags", "move", "add_missing_flags"):
        with pytest.raises(AttributeError):
            getattr(ro, name)


def test_source_errors_are_counted_not_guessed(client, mem):
    from app.connectors.base import ConnectorError
    aid, box, store = fill_route(client)
    box.fetch_errors[box.key("INBOX", 5)] = ConnectorError("bad item", ConnectorError.REJECTED)
    jid = fill_run(client, aid)
    job = run_job(client, jid)
    k = job["fill"]["kinds"]["mail"]
    assert k["unreadable"] == 1 and k["missing"] == 3
    assert job["status"] == "done_with_errors"
