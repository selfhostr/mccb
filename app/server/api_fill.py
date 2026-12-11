"""Fill missing (docs/fill-missing.md): the items a fill job found missing, as JSON or CSV, and the apply of a dry run.
Jobs are created by POST /api/runs {mode: "fill"} (web.py)."""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request, Response

from . import db, fill

router = APIRouter(prefix="/api")
log = logging.getLogger("web")


def _fill_job(jid: int):
    r = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    if r is None:
        raise HTTPException(404, "unknown job")
    if r["mode"] != "fill":
        raise HTTPException(409, "not a fill missing job")
    return r


@router.get("/jobs/{jid}/missing")
def job_missing(jid: int, kind: str | None = None, status: str | None = None, offset: int = 0, limit: int = 200,
                weak: bool | None = None):
    """The items the job found missing on the target, and those it found present only by a weaker rule: {total,
    items: [{kind, folder, target, item_key, date, sender, subject, status, error}], incomplete: [{kind, folder,
    error}]}. status: missing (dry run), written, error, pending, inflight, skipped (apply: a DAV resource of its name
    found there when written, left as it was), present_by_headers, present_by_content (found present without an id
    both sides share: worth a look). `incomplete`: target folders that could not be listed (the comparison is
    incomplete, an apply refuses to run). `weak`: true only the present_by_* rows, false all but them."""
    _fill_job(jid)
    return fill.missing(jid, kind, status, offset, limit, weak)


@router.get("/jobs/{jid}/missing.csv")
def job_missing_csv(jid: int):
    _fill_job(jid)
    return Response(fill.missing_csv(jid).encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="missing-items-job-{jid}.csv"'})


@router.post("/jobs/{jid}/fill-apply")
def job_fill_apply(jid: int, request: Request):
    """Writes the missing items: a new fill job with the options of this one (a dry run, typically), which compares
    again first (the target may have changed since)."""
    r = _fill_job(jid)
    # audit trail, as POST /api/runs with dry_run false: it writes to the target. Written BEFORE the job is created
    via = getattr(request.state, "via", "session")
    who = f"token {getattr(request.state, 'token_prefix', '?')}" if via == "token" else "session"
    ip = request.client.host if request.client else "?"
    log.warning("AUDIT fill missing apply requested: job=%s account=%s %s via=%s from=%s", jid, r["account_id"],
                " ".join(f"{k}={v}" for k, v in (fill.state_of(r).get("options") or {}).items() if v is not None),
                who, ip)
    try:
        job = fill.apply_from(r)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    except LookupError as e:
        raise HTTPException(409, str(e)) from e
    log.warning("AUDIT fill missing apply answered: job=%s apply job=%s", jid, job["id"])
    return job
