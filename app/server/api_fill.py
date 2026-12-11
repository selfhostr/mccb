"""Fill missing (docs/fill-missing.md): the items a fill job found missing, as JSON or CSV, and the apply of a dry run.
Jobs are created by POST /api/runs {mode: "fill"} (web.py)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Response

from . import db, fill

router = APIRouter(prefix="/api")


def _fill_job(jid: int):
    r = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    if r is None:
        raise HTTPException(404, "unknown job")
    if r["mode"] != "fill":
        raise HTTPException(409, "not a fill missing job")
    return r


@router.get("/jobs/{jid}/missing")
def job_missing(jid: int, kind: str | None = None, status: str | None = None, offset: int = 0, limit: int = 200):
    """The items the job found missing on the target: {total, items: [{kind, folder, target, item_key, date, sender,
    subject, status, error}]}. status: missing (dry run), written, error, pending, inflight, skipped (apply)."""
    _fill_job(jid)
    return fill.missing(jid, kind, status, offset, limit)


@router.get("/jobs/{jid}/missing.csv")
def job_missing_csv(jid: int):
    _fill_job(jid)
    return Response(fill.missing_csv(jid).encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="missing-items-job-{jid}.csv"'})


@router.post("/jobs/{jid}/fill-apply")
def job_fill_apply(jid: int):
    """Writes the missing items: a new fill job with the options of this one (a dry run, typically), which compares
    again first (the target may have changed since)."""
    r = _fill_job(jid)
    try:
        return fill.apply_from(r)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    except LookupError as e:
        raise HTTPException(409, str(e)) from e
