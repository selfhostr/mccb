"""Fill missing reviewed before anything is written: the list (recipients, size, attachments, search, sort, pages), the
preview of an item read at the source, the selection kept on the dry run (per item, per folder, weak matches forced),
the summary of the confirmation step, an apply that writes only what was ticked, and its report."""
import csv
import io
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime

import pytest

from tests.server import fake_engine
from tests.server import fake_exchange as fx
from tests.server.test_connectors import log_of, run_job
from tests.server.test_target_connections import BOX, graph, mail_in, pst_mime, tenant, tenant_account
from tests.server.test_tenant_mailboxes import files

__all__ = ["graph", "files"]  # fixtures


def weak_twin(i: int, folder: str = "Inbox") -> bytes:
    """The mail the fake PST holds, put there by another tool that dropped its Message-ID: found by its headers only."""
    m = EmailMessage()
    m["From"] = "Hélène Dupré <helene@example.test>"
    m["To"] = "client@example.test"
    m["Subject"] = f"Réunion d'été n°{i} – « {folder} »"
    m["Date"] = format_datetime(datetime(2024, 7, 1, 10, 0, tzinfo=timezone.utc) + timedelta(hours=i))
    m.set_content("Bonjour", charset="utf-8")
    return m.as_bytes().replace(b"\n", b"\r\n")


@pytest.fixture
def dry(client, graph, files):
    """A dry run of a tenant mailbox from a PST of 6 mails: 2 present by Message-ID, 1 by its headers, 3 missing."""
    pst, _ost = files
    conn = tenant(client)
    for i in (0, 1):
        raw = pst_mime(["Inbox"], i)
        graph.add_message("mf-inbox", raw, **fx._graph_fields(raw))
    raw = weak_twin(2)
    graph.add_message("mf-inbox", raw, **fx._graph_fields(raw))
    a = tenant_account(client, conn["id"], pst_id=pst)
    r = client.post("/api/runs", json={"account_ids": [a["id"]], "mode": "fill", "fill": {"into": "recovered"}})
    job = run_job(client, r.json()["jobs"][0]["id"])
    assert job["status"] == "done", log_of(client, job["id"])
    m = job["fill"]["kinds"]["mail"]
    assert (m["present"], m["missing"]) == (3, 3), job["fill"]
    return job


def listing(client, jid, **params):
    r = client.get(f"/api/jobs/{jid}/missing", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_the_list_says_what_each_item_is(client, dry):
    out = listing(client, dry["id"])
    assert out["total"] == 4 and out["selected"] == 3 and out["selected_forced"] == 0
    missing = [x for x in out["items"] if x["status"] == "missing"]
    assert len(missing) == 3 and all(x["selected"] == 1 and x["forced"] == 0 for x in missing)
    x = missing[0]
    assert x["recipients"] == "client@example.test" and x["attachments"] == 1 and x["size"] > 0 and x["id"]
    assert out["selected_bytes"] == sum(x["size"] for x in missing)
    (weak,) = [x for x in out["items"] if x["status"] == "present_by_headers"]
    assert weak["selected"] == 0
    # search, folder, sort, pages
    assert listing(client, dry["id"], q="projects")["total"] == 2
    assert listing(client, dry["id"], q="RÉUNION D'ÉTÉ N°3")["total"] == 1
    assert listing(client, dry["id"], folder="Projects")["total"] == 2
    subjects = [x["subject"] for x in listing(client, dry["id"], sort="subject", order="asc")["items"]]
    assert subjects == sorted(subjects)
    page = listing(client, dry["id"], sort="subject", order="asc", limit=2, offset=2)
    assert [x["subject"] for x in page["items"]] == subjects[2:4] and page["total"] == 4
    assert client.get(f"/api/jobs/{dry['id']}/missing", params={"sort": "evil; DROP"}).status_code == 422


def test_selection_is_kept_and_applied(client, graph, dry):
    jid = dry["id"]
    url = f"/api/jobs/{jid}/missing/selection"
    # a folder unticked, a weak match ticked (written all the same), all kept on the dry run
    r = client.put(url, json={"selected": False, "folder": "Projects"})
    assert r.status_code == 200 and r.json()["selected"] == 1
    weak = listing(client, jid, weak=True)["items"][0]
    assert client.put(url, json={"selected": True, "ids": [weak["id"]]}).json() == {
        "selected": 2, "selected_bytes": r.json()["selected_bytes"] + (weak["size"] or 0), "selected_forced": 1}
    assert [x["id"] for x in listing(client, jid, selected=True)["items"]] != []
    assert listing(client, jid, selected=True)["total"] == 2  # a reload shows the same
    s = client.get(f"/api/jobs/{jid}/missing/summary").json()
    assert s["items"] == 2 and s["forced"] == 1 and s["kinds"] == {"mail": 2}
    assert s["destination"]["tenant"] == "Contoso" and s["destination"]["mailbox"] == BOX
    assert s["options"]["into"] == "recovered" and "nothing on the destination" in s["note"]
    # the apply writes only those two, below the recovered folder
    r = client.post(f"/api/jobs/{jid}/fill-apply")
    assert r.status_code == 200, r.text
    job = run_job(client, r.json()["id"])
    assert job["status"] == "done", log_of(client, job["id"])
    m = job["fill"]["kinds"]["mail"]
    assert (m["written"], m["not_selected"], m["forced"]) == (2, 2, 1), m
    assert job["fill"]["selection"]["from_job"] == jid and job["fill"]["selection"]["items"] == 2
    assert len(mail_in(graph)) == 3 + 2
    # the report: the same list, with what became of each
    rows = listing(client, job["id"])["items"]
    by = {}
    for x in rows:
        by.setdefault(x["status"], []).append(x)
    assert len(by["written"]) == 2 and len(by["not_selected"]) == 2
    assert sum(x["forced"] for x in by["written"]) == 1
    text = client.get(f"/api/jobs/{job['id']}/missing.csv").content.decode("utf-8-sig")
    table = list(csv.reader(io.StringIO(text)))
    assert table[0][-5:] == ["to", "size", "attachments", "selected", "forced"]
    assert sorted(r[6] for r in table[1:]) == ["not_selected", "not_selected", "written", "written"]
    # the selection belongs to a dry run
    assert client.put(f"/api/jobs/{job['id']}/missing/selection", json={"selected": True}).status_code == 409


def test_nothing_selected_writes_nothing(client, graph, dry):
    jid = dry["id"]
    r = client.put(f"/api/jobs/{jid}/missing/selection", json={"selected": False})
    assert r.json()["selected"] == 0
    r = client.post(f"/api/jobs/{jid}/fill-apply")
    assert r.status_code == 409 and "no item is selected" in r.json()["detail"]
    # select all on a filter: the weak match is not missing, the filter weak=false leaves it out
    r = client.put(f"/api/jobs/{jid}/missing/selection", json={"selected": True, "weak": False})
    assert r.json()["selected"] == 3 and r.json()["selected_forced"] == 0


def test_the_destination_is_confirmed_at_apply(client, graph, dry):
    r = client.post(f"/api/jobs/{dry['id']}/fill-apply", json={"into": "recovered",
                                                              "recovered_folder": "Restored by IT"})
    assert r.status_code == 200, r.text
    job = run_job(client, r.json()["id"])
    assert job["fill"]["options"]["into"] == "recovered"
    assert job["fill"]["options"]["recovered_folder"] == "Restored by IT"
    assert client.post(f"/api/jobs/{dry['id']}/fill-apply", json={"into": "elsewhere"}).status_code == 422


def test_preview_reads_the_item_at_the_source(client, dry):
    from app.server import fill_preview
    row = listing(client, dry["id"], status="missing", sort="subject", order="asc")["items"][0]
    doc = fill_preview.preview_row(dry["id"], row["id"])  # in this process
    assert doc["headers"]["to"] == "client@example.test" and "Hélène" in doc["headers"]["from"]
    assert "Corps accentué" in doc["text"] and doc["truncated"] is False
    assert doc["attachments"] == [{"name": "Compte-rendu été.pdf", "type": "application/pdf", "size": 13}]
    # through the API: in a subprocess
    r = client.get(f"/api/jobs/{dry['id']}/missing/{row['id']}/preview")
    assert r.status_code == 200, r.text
    assert r.json()["attachments"][0]["name"] == "Compte-rendu été.pdf"
    assert client.get(f"/api/jobs/{dry['id']}/missing/999999/preview").status_code == 404


def test_preview_of_an_item_gone_from_the_source(client, dry):
    from app.server import db
    row = listing(client, dry["id"], status="missing")["items"][0]
    db.ex("UPDATE fill_missing SET item_key='gone' WHERE id=?", (row["id"],))
    r = client.get(f"/api/jobs/{dry['id']}/missing/{row['id']}/preview")
    assert r.status_code == 404 and "no longer" in r.json()["detail"]


def test_list_fields_from_a_header_only():
    from app.server import fill
    assert fill.list_fields(b"To: =?utf-8?q?Andr=C3=A9?= <a@example.test>\r\nSubject: x\r\n", False) == (
        "André <a@example.test>", None)
    raw = (b"To: b@example.test\r\n\r\n--x\r\nContent-Disposition: attachment; filename=a.pdf\r\n\r\n%PDF\r\n"
           b"--x\r\ncontent-disposition:attachment\r\n\r\nz\r\n--x--\r\n")
    assert fill.list_fields(raw, True) == ("b@example.test", 2)
    assert fill.list_fields(None, True) == (None, None)


@pytest.fixture(autouse=True)
def _engine_reset():
    yield
    fake_engine.CONFIG.update(fail_keys=set())
