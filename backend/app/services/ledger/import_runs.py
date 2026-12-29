"""Bookkeeping of import runs: when a user last imported, from where, and the result.

One `import_runs` row per trade or transfer import. Recording never raises: an
import that worked must not be reported as failed because its log row could not
be written.
"""
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from core.validators import strip_control_chars
from database.models import ImportRun

logger = logging.getLogger(__name__)

KIND_TRADES = "trades"
KIND_TRANSFERS = "transfers"
KIND_P2P = "p2p"  # P2P orders; apart from the transfers, because each history has its own import window

_MAX_ERROR_LENGTH = 500


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(moment: Optional[datetime]) -> Optional[str]:
    """Stored times are naive UTC; they leave as ISO-8601 with a trailing Z."""
    return moment.isoformat() + "Z" if moment is not None else None


def record_import_run(
    db: Session,
    user_id: int,
    kind: str,
    source: str,
    status: str,
    started_at: datetime,
    *,
    imported: int = 0,
    updated: int = 0,
    skipped: int = 0,
    error: Optional[str] = None,
) -> None:
    """Store one finished run and commit it. Blocking; never raises.

    Rolls back whatever the session still holds first, so call it after the
    import's own commit (or after its failure), never in the middle of one.
    """
    try:
        db.rollback()
        expire_on_commit = db.expire_on_commit
        db.expire_on_commit = False
        try:
            db.add(ImportRun(
                user_id=user_id,
                kind=kind,
                source=source,
                status=status,
                started_at=started_at,
                finished_at=_utcnow(),
                imported_count=int(imported or 0),
                updated_count=int(updated or 0),
                skipped_count=int(skipped or 0),
                error_message=strip_control_chars(str(error))[:_MAX_ERROR_LENGTH] if error else None,
            ))
            db.commit()
        finally:
            db.expire_on_commit = expire_on_commit
    except Exception as e:
        db.rollback()
        logger.error("Could not record %s import run for user %s: %s", kind, user_id, type(e).__name__)


def last_import_run(db: Session, user_id: int, kind: str,
                    statuses: Optional[tuple] = None, source: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The user's most recent run of `kind` (optionally only with one of
    `statuses`, or from `source`)."""
    query = db.query(ImportRun).filter(ImportRun.user_id == user_id, ImportRun.kind == kind)
    if statuses:
        query = query.filter(ImportRun.status.in_(statuses))
    if source:
        query = query.filter(ImportRun.source == source)
    run = query.order_by(ImportRun.finished_at.desc(), ImportRun.id.desc()).first()
    if run is None:
        return None
    return {
        "at": _iso(run.finished_at),
        "started_at": _iso(run.started_at),
        "status": run.status,
        "source": run.source,
        "imported_new": run.imported_count,
        "updated_existing": run.updated_count,
        "skipped_duplicates": run.skipped_count,
        "error": run.error_message,
    }
