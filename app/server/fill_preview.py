"""Preview of one item of the list of a fill job (GET /api/jobs/{id}/missing/{row}/preview), read at the source now.

Read only: the source of the job (the file it compared, see fill.with_file) is opened through the read-only wrapper
of fill missing, the folder of the item listed and the item fetched. Run in a subprocess, as the PST preview is
(preview.py): a PST is read by native code that may crash.

    python -m app.server.fill_preview <job id> <row id>   ->  JSON on stdout
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from email import policy
from email.parser import BytesParser

SNIPPET = 2000      # characters of text shown
TIMEOUT = 90.0      # seconds: a PST folder may be long to list


class PreviewFailed(Exception):
    def __init__(self, msg: str, status: int = 502):
        super().__init__(msg)
        self.status = status


def _text(msg) -> str:
    """The plain text of a message, else its HTML without tags."""
    import html
    import re
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, ValueError):
        text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def describe(kind: str, raw: bytes) -> dict:
    """{headers, text, attachments: [{name, type, size}]} of a mail; {text} of an event or a contact."""
    if kind != "mail":
        return {"headers": {}, "text": raw.decode("utf-8", "replace")[:SNIPPET * 2], "attachments": []}
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    heads = {}
    for name in ("From", "To", "Cc", "Date", "Subject"):
        v = msg.get(name)
        if v is not None:
            heads[name.lower()] = str(v)[:1000]
    atts = []
    for p in msg.iter_attachments():
        try:
            size = len(p.get_payload(decode=True) or b"")
        except Exception:  # noqa: BLE001 - a broken part: named, size unknown
            size = None
        atts.append({"name": p.get_filename() or "", "type": p.get_content_type(), "size": size})
    text = _text(msg)
    return {"headers": heads, "text": text[:SNIPPET], "truncated": len(text) > SNIPPET, "attachments": atts}


def preview_row(job_id: int, row_id: int) -> dict:
    from ..connectors.base import ConnectorError
    from ..connectors import wiring
    from . import db, fill
    from . import mirror as mm
    from .runner import folder_key, import_id_of
    row = db.q1("SELECT * FROM fill_missing WHERE id=? AND job_id=?", (row_id, job_id))
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if row is None or job is None:
        raise PreviewFailed("unknown item", 404)
    acc = db.q1("SELECT * FROM accounts WHERE id=?", (job["account_id"],))
    if acc is None:
        raise PreviewFailed("unknown mailbox", 404)
    acc = fill.with_file(acc, fill.state_of(job).get("pst_id"))
    problem = wiring.source_problem(acc)
    if problem:
        raise PreviewFailed(problem, 409)
    key = wiring.items_key_of_account(acc) or ""
    try:
        src = mm.ReadOnlySource(wiring.source_of_account(acc, None))
        src.open()
        try:
            folder = next((f for f in src.folders() if f.kind == row["kind"] and folder_key(f.path) == row["folder"]),
                          None)
            if folder is None:
                raise PreviewFailed("the folder is no longer at the source", 404)
            item = next((it for it in src.iter_items(folder) if it.key == row["item_key"]), None)
            if item is None:
                raise PreviewFailed("the item is no longer at the source", 404)
            got = src.fetch(folder, item, import_id_of(key, item.key))
        finally:
            src.close()
    except ConnectorError as e:
        raise PreviewFailed(f"source: {e}") from e
    if got is None or not got.raw:
        raise PreviewFailed("the item cannot be read at the source", 404)
    return {"id": row_id, "kind": row["kind"], "folder": row["folder"], "size": len(got.raw),
            **describe(row["kind"], got.raw)}


async def run(job_id: int, row_id: int, timeout: float = TIMEOUT) -> dict:
    """preview_row() in a subprocess: a crash of the native code there is an answer, never the end of the web."""
    from .config import settings
    env = dict(os.environ, PSTMIG_ENGINE=settings.engine_module)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.server.fill_preview", str(job_id), str(row_id), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise PreviewFailed("the source took too long to answer", 504)
    if proc.returncode is not None and proc.returncode < 0:
        raise PreviewFailed("the reader of the file crashed on this item", 502)
    try:
        doc = json.loads(out.decode("utf-8") or "{}")
    except ValueError:
        raise PreviewFailed((err or b"").decode("utf-8", "replace")[-300:] or "preview failed")
    if "error" in doc:
        raise PreviewFailed(doc["error"], int(doc.get("status") or 502))
    return doc


def main(argv=None) -> int:
    a = argv if argv is not None else sys.argv[1:]
    try:
        doc = preview_row(int(a[0]), int(a[1]))
    except PreviewFailed as e:
        doc = {"error": str(e), "status": e.status}
    except Exception as e:  # noqa: BLE001 - said to the caller, never a traceback in the answer
        doc = {"error": f"{type(e).__name__}: {e}"[:300], "status": 502}
    sys.stdout.write(json.dumps(doc, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
