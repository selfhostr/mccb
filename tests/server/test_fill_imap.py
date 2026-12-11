"""Fill missing against GreenMail (and Radicale for the PST route): the IMAP index reads headers only and changes
nothing, a mailbox filled by another tool gets only what it lacks, a rerun writes nothing twice, and a PST written to
the server of the mailbox takes the same route."""
from datetime import datetime, timezone

import pytest

from app.connectors.base import MAIL
from app.connectors.imap import ImapSource, ImapTarget
from tests.server.test_connectors_imap import message, messages_of, seed, setup_route
from tests.server.test_idempotence import run_inproc
from tests.server.test_runner import (DAV_URL, IMAP_HOST, IMAP_PORT, N_CONTACT, N_EVENT, N_MAIL, _log, imap_conn,
                                      server_import_ids, setup_account, wait_services)  # noqa: F401 - autouse fixture

pytestmark = pytest.mark.skipif(not IMAP_HOST or not DAV_URL, reason="TEST_IMAP_HOST / TEST_DAV_URL not set")
WHEN = datetime(2023, 5, 17, 8, 30, 0, tzinfo=timezone.utc)


def dated(i: int, folder: str, mid: bool = True) -> bytes:
    return message(i, folder, mid).replace(b"MIME-Version", f"Date: Wed, 17 May 2023 08:{i:02d}:00 +0000\r\n"
                                           "MIME-Version".encode())


def flags_of(email_addr: str) -> dict[str, list[list[str]]]:
    return {f: sorted(m["flags"] for m in ms) for f, ms in messages_of(email_addr).items()}


def test_imap_index_reads_headers_and_changes_nothing(client, env):
    aid, src, dst = setup_route(client)
    c = imap_conn(dst)
    try:
        c.create("Archive")
        c.append("INBOX", dated(0, "INBOX"), [], WHEN)
        c.append("Archive", dated(1, "INBOX", mid=False), ["\\Flagged"], WHEN)
        c.append("INBOX", dated(2, "INBOX"), ["\\Deleted"], WHEN)  # deleted already: not counted
    finally:
        c.close()
    before = flags_of(dst)
    t = ImapTarget({"host": IMAP_HOST, "port": IMAP_PORT, "security": "none", "verify_tls": False, "login": dst},
                   {"password": "pw"})
    s = t.session()
    s.connect()
    try:
        names = s.index_folders(MAIL)
        assert {"INBOX", "Archive"} <= set(names)
        inbox = s.index("INBOX", MAIL)
        archive = s.index("Archive", MAIL)
        assert s.index("Nope", MAIL) == []
    finally:
        s.close()
    assert [e.message_id for e in inbox] == ["inbox.0@example.test"]
    assert inbox[0].sender == "h@example.test" and inbox[0].subject == "inbox 0"
    assert inbox[0].date == datetime(2023, 5, 17, 8, 0, tzinfo=timezone.utc).timestamp()
    assert archive[0].message_id is None and archive[0].date is not None
    assert flags_of(dst) == before  # no \Seen added, nothing removed


def test_imap_source_header_fields(client, env):
    aid, src, dst = setup_route(client)
    seed(src, 3)
    s = ImapSource({"host": IMAP_HOST, "port": IMAP_PORT, "security": "none", "verify_tls": False, "login": src},
                   {"password": "pw"})
    s.open()
    try:
        inbox = [f for f in s.folders() if f.path == ["INBOX"]][0]
        items = list(s.iter_items(inbox))
        heads = s.header_fields(inbox, items)
    finally:
        s.close()
    assert set(heads) == {it.key for it in items}
    assert all(b"Message-ID" in h and b"Corps" not in h for h in heads.values())


def test_fill_a_mailbox_another_tool_migrated(client, env):
    aid, src, dst = setup_route(client)
    seed(src, 6)
    # the target as another tool left it: most of the mail, one message moved by the user, nothing of mccb
    c = imap_conn(dst)
    try:
        c.create("Archive")
        for i in (0, 1, 2, 3):
            c.append("INBOX", message(i, "INBOX"), ["\\Seen"], WHEN)
        c.append("Archive", message(4, "INBOX"), [], WHEN)
        c.append("INBOX", message(99, "unrelated"), [], WHEN)
    finally:
        c.close()
    before = messages_of(dst)
    r = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill"}).json()
    jid = r["jobs"][0]["id"]
    j = run_inproc(client, jid)
    assert j["status"] == "done", _log(client, jid)
    k = j["fill"]["kinds"]["mail"]
    # INBOX 5, the nested folder (2) and Sent (1) are missing; INBOX 4 is in Archive
    assert (k["source"], k["missing"], k["present"]) == (9, 4, 5), j["fill"]
    assert messages_of(dst) == before  # the dry run wrote nothing, marked nothing read
    r = client.post(f"/api/jobs/{jid}/fill-apply")
    assert r.status_code == 200, r.text
    apply = r.json()["id"]
    j = run_inproc(client, apply)
    assert j["status"] == "done", _log(client, apply)
    assert j["fill"]["kinds"]["mail"]["written"] == 4
    after = messages_of(dst)
    for folder, msgs in before.items():  # everything that was there is still there, unchanged
        assert all(m in after[folder] for m in msgs), folder
    assert len(after["INBOX"]) == len(before["INBOX"]) + 1 and len(after["Archive"]) == 1
    ids = server_import_ids(dst)
    assert len(ids) == 4 and set(ids.values()) == {1}
    # once more: nothing twice
    j = run_inproc(client, apply, "retry")
    assert j["status"] == "done" and j["fill"]["kinds"]["mail"]["missing"] == 0
    assert server_import_ids(dst) == ids


def test_fill_from_a_pst_to_the_server_of_the_mailbox(client, env):
    """The historical route (PST to the IMAP and DAV of the server) runs fill missing through the connectors."""
    from app.server import db
    aid, email = setup_account(client, env)
    jid = client.post("/api/runs", json={"account_ids": [aid]}).json()[0]["id"]
    assert run_inproc(client, jid)["status"] == "done", _log(client, jid)
    full = server_import_ids(email)
    # as if another tool had copied the PST: mccb no longer knows what it wrote; then two mails are lost
    db.ex("DELETE FROM items WHERE account_id=?", (aid,))
    c = imap_conn(email)
    try:
        c.select("INBOX", readonly=False)
        c.M.store("1:2", "+FLAGS", "(\\Deleted)")
        c.M.expunge()
    finally:
        c.close()
    r = client.post("/api/runs", json={"account_ids": [aid], "mode": "fill", "dry_run": False}).json()
    fid = r["jobs"][0]["id"]
    j = run_inproc(client, fid)
    assert j["status"] == "done", _log(client, fid)
    k = j["fill"]["kinds"]
    assert k["mail"]["source"] == N_MAIL and k["mail"]["missing"] == 2 and k["mail"]["written"] == 2
    assert k["calendar"]["source"] == N_EVENT and k["calendar"]["missing"] == 0
    assert k["contacts"]["source"] == N_CONTACT and k["contacts"]["missing"] == 0
    assert server_import_ids(email) == full
