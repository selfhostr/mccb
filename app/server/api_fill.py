"""Fill missing (docs/fill-missing.md): the items a fill job found missing, as JSON or CSV, and the apply of a dry run.
Jobs are created by POST /api/runs {mode: "fill"} (web.py)."""
from __future__ import annotations

import logging

from typing import Annotated, Literal

from fastapi import APIRouter, Body, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import db, fill, fill_preview, repo

router = APIRouter(prefix="/api")
log = logging.getLogger("web")


def _fill_job(jid: int):
    r = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    if r is None:
        raise HTTPException(404, "unknown job")
    if r["mode"] != "fill":
        raise HTTPException(409, "not a fill missing job")
    return r


class SelectionIn(BaseModel):
    """Ticks (selected true) or unticks rows of the list of a finished dry run: `ids`, or every row matching the
    filters (the same as GET .../missing). Only missing rows and weak matches can be ticked."""
    selected: bool
    ids: list[int] | None = Field(None, max_length=100_000)
    kind: str | None = None
    status: str | None = None
    weak: bool | None = None
    folder: str | None = None
    q: str | None = Field(None, max_length=200)


class ApplyIn(BaseModel):
    """Where the items go, as confirmed (omitted: those of the dry run)."""
    into: Literal["original", "recovered"] | None = None
    recovered_folder: Annotated[str, Field(max_length=120)] | None = None


def _dry_run(jid: int):
    r = _fill_job(jid)
    if not fill.state_of(r).get("dry_run", True):
        raise HTTPException(409, "not a dry run: the selection is made on the list of a dry run")
    if r["status"] not in repo.JOB_FINAL:
        raise HTTPException(409, f"the job is not finished ('{r['status']}')")
    return r


@router.put("/jobs/{jid}/missing/selection")
def job_missing_selection(jid: int, body: SelectionIn):
    """Kept on the dry run: a reload shows it again, and its apply writes only the rows ticked."""
    _dry_run(jid)
    return fill.set_selection(jid, body.selected, body.ids, kind=body.kind, status=body.status, weak=body.weak,
                              folder=body.folder, q=body.q)


@router.get("/jobs/{jid}/missing/summary")
def job_missing_summary(jid: int):
    """What an apply would write: the confirmation step."""
    return fill.summary(_fill_job(jid))


@router.get("/jobs/{jid}/missing/{row:int}/preview")
async def job_missing_preview(jid: int, row: int):
    """One item of the list as read at the source now, read only: its header, the start of its text, its
    attachments. Read in a subprocess (a PST is read by native code)."""
    _fill_job(jid)
    if db.q1("SELECT id FROM fill_missing WHERE id=? AND job_id=?", (row, jid)) is None:
        raise HTTPException(404, "unknown item")
    try:
        return await fill_preview.run(jid, row)
    except fill_preview.PreviewFailed as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/jobs/{jid}/missing")
def job_missing(jid: int, kind: str | None = None, status: str | None = None, offset: int = 0, limit: int = 200,
                weak: bool | None = None, folder: str | None = None, q: str | None = None, sort: str | None = None,
                order: str = "desc", selected: bool | None = None):
    """The items the job found missing on the target, and those it found present only by a weaker rule: {total,
    items: [{kind, folder, target, item_key, date, sender, subject, status, error}], incomplete: [{kind, folder,
    error}]}. status: missing (dry run), written, error, pending, inflight, skipped (apply: a DAV resource of its name
    found there when written, left as it was), present_by_headers, present_by_content (found present without an id
    both sides share: worth a look). `incomplete`: target folders that could not be listed (the comparison is
    incomplete, an apply refuses to run). `weak`: true only the present_by_* rows, false all but them. Each row also
    has id, recipients, size, attachments (null: not known), selected (ticked for the apply) and forced (an apply:
    a weak match written because it was ticked); not_selected (an apply: missing, not ticked, not written). `q`
    searches, `sort` (date, sender, recipients, subject, folder, size, attachments, kind, status) and `order`
    (asc, desc) order, `folder` and `selected` filter. The answer adds selected, selected_bytes, selected_forced."""
    _fill_job(jid)
    if sort is not None and sort not in fill.SORTS:
        raise HTTPException(422, f"sort must be one of {', '.join(fill.SORTS)}")
    return fill.missing(jid, kind, status, offset, limit, weak, folder, q, sort, order, selected)


@router.get("/jobs/{jid}/missing.csv")
def job_missing_csv(jid: int):
    _fill_job(jid)
    return Response(fill.missing_csv(jid).encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="missing-items-job-{jid}.csv"'})


@router.post("/jobs/{jid}/fill-apply")
def job_fill_apply(jid: int, request: Request, body: ApplyIn | None = Body(None)):
    """Writes the missing items: a new fill job with the options of this one (a dry run, typically), which compares
    again first (the target may have changed since). From a dry run, only the rows ticked there (409 when none is);
    `into`/`recovered_folder` replace where they go."""
    r = _fill_job(jid)
    # audit trail, as POST /api/runs with dry_run false: it writes to the target. Written BEFORE the job is created
    via = getattr(request.state, "via", "session")
    who = f"token {getattr(request.state, 'token_prefix', '?')}" if via == "token" else "session"
    ip = request.client.host if request.client else "?"
    log.warning("AUDIT fill missing apply requested: job=%s account=%s %s via=%s from=%s", jid, r["account_id"],
                " ".join(f"{k}={v}" for k, v in (fill.state_of(r).get("options") or {}).items() if v is not None),
                who, ip)
    try:
        job = fill.apply_from(r, body.into if body else None, body.recovered_folder if body else None)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    except LookupError as e:
        raise HTTPException(409, str(e)) from e
    log.warning("AUDIT fill missing apply answered: job=%s apply job=%s", jid, job["id"])
    return job
