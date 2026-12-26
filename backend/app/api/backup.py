"""
Database Backup and Restore API Endpoints

Every route is admin-only (`require_admin`, driven by ADMIN_EMAILS) and writes
an audit row. Guests are refused twice over: by `require_admin` and, for the
mutating routes, by the guest middleware.

Restoring is two explicit steps, because replacing the database under a
running API is not something to do implicitly:

  1. POST /api/backup/restore                 restore into a NEW database and
                                              validate it; the live one is
                                              not touched
  2. POST /api/backup/restore/{id}/promote    make it the live database (the
                                              previous one is kept)
     POST /api/backup/restore/{id}/rollback   switch back
     DELETE /api/backup/restore/{id}          drop a restored or kept database
"""

from fastapi import APIRouter, Depends, BackgroundTasks, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from typing import Optional
import logging

from services.backup_service import (
    backup_service,
    BackupBusy,
    BackupRefused,
    InvalidBackupName,
    RestoreValidationError,
)
from core.dependencies import require_admin, get_db
from core.audit import log_audit_event
from core.errors import APIError, DatabaseError, NotFoundError, ValidationError
from database.models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backup", tags=["Backup & Restore"])

AUTO_CLEANUP_KEEP = 30

RESTORE_ID_PATTERN = r'^\d{8}_\d{6}$'


class BackupRequest(BaseModel):
    backup_name: Optional[str] = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,64}$')


class RestoreRequest(BaseModel):
    backup_file: str = Field(min_length=1, max_length=128)
    # Accept a backup without a manifest/checksum (made by an older version).
    allow_unverified: bool = False
    # Accept a dump taken with another TimescaleDB major version.
    allow_version_mismatch: bool = False
    # Accept a dump whose alembic revision this code base does not know.
    allow_unknown_revision: bool = False
    # Leave the new database in place when validation fails, for inspection.
    keep_failed: bool = False


class SwitchRequest(BaseModel):
    # The name of the live database, typed out: this replaces it.
    confirm: str = Field(min_length=1, max_length=63)
    # Switch even though the two databases are at different alembic revisions.
    allow_revision_mismatch: bool = False


class CleanupRequest(BaseModel):
    keep_last_n: int = Field(default=30, ge=1, le=10000)


class ScheduledBackupRequest(BaseModel):
    keep_daily: Optional[int] = Field(default=None, ge=1, le=3650)
    keep_weekly: Optional[int] = Field(default=None, ge=0, le=520)
    # Back up even if the newest scheduled backup is recent.
    force: bool = True


class BackupResponse(BaseModel):
    success: bool
    message: str
    data: dict


def _run(db: Session, admin: tuple, action: str, description: str, client_message: str, fn, *args,
         audit_user_id: bool = True, **kwargs):
    """Run one blocking backup operation with its audit row. The routes here are
    plain `def`, so this already runs on a worker thread, not the event loop.

    Tool output and exception text stay in the server log and the audit table;
    the client only ever gets `client_message`, a validation/not-found error,
    or the message of a refusal that was written to be shown.

    `audit_user_id=False` records the admin by name only: after a switch of the
    live database the id may not exist there, or may belong to someone else.
    """
    user_id, username = admin
    audit_id = user_id if audit_user_id else None
    who = f"'{username}'" if audit_user_id else f"'{username}' (user id {user_id} before the switch)"
    # pg_dump / pg_restore can run for minutes: the pooled connection (and the
    # transaction the admin lookup opened) is not held while they do.
    db.close()
    try:
        result = fn(*args, **kwargs)
    except InvalidBackupName as e:
        log_audit_event(db, user_id, action, f"{description} rejected for '{username}': invalid name",
                         entity_type="backup", success=False, error_message="invalid_name")
        raise ValidationError(str(e))
    except FileNotFoundError:
        log_audit_event(db, user_id, action, f"{description} failed for '{username}': not found",
                         entity_type="backup", success=False, error_message="file_not_found")
        raise NotFoundError("Backup file or restored database not found")
    except BackupBusy as e:
        log_audit_event(db, user_id, action, f"{description} refused for '{username}': busy",
                         entity_type="backup", success=False, error_message="busy")
        raise APIError(str(e), status_code=409, error_code="BACKUP_BUSY")
    except BackupRefused as e:
        log_audit_event(db, user_id, action, f"{description} refused for '{username}': {e.code}",
                         entity_type="backup", success=False, error_message=f"{e.code}: {e}")
        raise APIError(str(e), status_code=409, error_code=e.code)
    except RestoreValidationError as e:
        logger.error("%s failed validation for admin %s: %s", description, user_id, e.problems)
        log_audit_event(db, user_id, action, f"{description} failed validation for '{username}'",
                         entity_type="backup", success=False, error_message="; ".join(e.problems))
        raise APIError(str(e), status_code=422, error_code="RESTORE_VALIDATION_FAILED")
    except Exception as e:
        logger.exception("%s failed for admin %s", description, user_id)
        log_audit_event(db, user_id, action, f"{description} failed for '{username}'",
                         entity_type="backup", success=False, error_message=f"{type(e).__name__}: {e}")
        raise DatabaseError(client_message)

    log_audit_event(db, audit_id, action, f"{description} by {who}",
                     entity_type="backup", success=True)
    return result


@router.post("/create", response_model=BackupResponse)
def create_backup(
    request: BackupRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Create a new database backup

    - **backup_name**: Optional custom name for the backup (letters, numbers, `_`, `-`)

    Returns backup information including file name, size and checksum. A
    manifest (revision, versions, row counts, checksum) is written next to it.
    """
    result = _run(db, (current_user.id, current_user.username), "backup_create", "Backup creation", "Backup failed",
                        backup_service.create_backup, request.backup_name)

    # Schedule auto-cleanup in background
    background_tasks.add_task(backup_service.auto_cleanup, AUTO_CLEANUP_KEEP)

    return BackupResponse(
        success=True,
        message="Backup created successfully",
        data=result
    )


@router.get("/list", response_model=BackupResponse)
def list_backups(current_user: User = Depends(require_admin)):
    """
    List all available database backups

    Returns list of backups with metadata including filename, size, and creation date
    """
    try:
        backups = backup_service.list_backups()
    except Exception:
        logger.exception("Listing backups failed")
        raise DatabaseError("Failed to list backups")

    return BackupResponse(
        success=True,
        message=f"Found {len(backups)} backup(s)",
        data={"backups": backups, "count": len(backups)}
    )


@router.post("/verify/{backup_file}", response_model=BackupResponse)
def verify_backup(
    backup_file: str,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Recompute a backup's size and checksum and compare them with its manifest

    - **backup_file**: Name of the backup file to check
    """
    result = _run(db, (current_user.id, current_user.username), "backup_verify", "Backup verification",
                        "Verification failed", backup_service.verify_backup, backup_file)

    return BackupResponse(
        success=True,
        message="Backup is intact" if result["valid"] else f"Backup is NOT valid: {result.get('reason')}",
        data=result
    )


@router.post("/restore", response_model=BackupResponse)
def restore_backup(
    request: RestoreRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Restore a backup into a NEW database and validate it

    - **backup_file**: Name of the backup file to restore

    The live database is not changed. The dump is checked against its
    manifest's checksum, restored into `<database>_restored_<id>` following
    TimescaleDB's restore procedure, and compared with the manifest (alembic
    revision, row count of every table, hypertables, policies, continuous
    aggregates, schema). The response carries the `restore_id` and the next
    steps: promote it, switch to it by hand, or drop it.

    Refused with 409 when the checksum does not match, the backup has no
    manifest, it comes from another TimescaleDB major version or an unknown
    alembic revision (each has an explicit `allow_*` flag), or another restore
    is running.
    """
    result = _run(db, (current_user.id, current_user.username), "backup_restore", "Database restore",
                        "Restore failed", backup_service.restore_backup, request.backup_file,
                        allow_unverified=request.allow_unverified,
                        allow_version_mismatch=request.allow_version_mismatch,
                        allow_unknown_revision=request.allow_unknown_revision,
                        keep_failed=request.keep_failed)

    return BackupResponse(
        success=True,
        message=(
            f"Backup restored into '{result['restored_database']}' and validated. "
            "The live database was not changed."
        ),
        data=result
    )


@router.get("/restores", response_model=BackupResponse)
def list_restores(current_user: User = Depends(require_admin)):
    """
    List restored databases and the ones kept from before a switch
    """
    try:
        restores = backup_service.list_restores()
        live = backup_service.live_restore_state()
    except Exception:
        logger.exception("Listing restores failed")
        raise DatabaseError("Failed to list restores")

    return BackupResponse(
        success=True,
        message=f"Found {len(restores)} database(s)",
        data={"live": live, "restores": restores, "count": len(restores)}
    )


@router.post("/restore/{restore_id}/promote", response_model=BackupResponse)
def promote_restore(
    request: SwitchRequest,
    restore_id: str = Path(pattern=RESTORE_ID_PATTERN),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Make a restored database the live one

    - **confirm**: the name of the live database (it is about to be replaced)

    ⚠️ Everything written since the backup was taken is absent from the restored
    database. Nothing is deleted: in one transaction the live database is
    renamed to `<database>_before_restore_<id>` and the restored one takes its
    name. Every open connection is cut (requests in flight fail and can be
    retried), cached results are dropped and everyone is signed out.
    `.../rollback` switches back.
    """
    admin = (current_user.id, current_user.username)
    # Recorded in the database that is about to be set aside, too.
    log_audit_event(db, admin[0], "backup_promote", f"Database switch-over to restore {restore_id} started by '{admin[1]}'",
                     entity_type="backup", success=True)

    result = _run(db, admin, "backup_promote", f"Database switch-over to restore {restore_id}",
                        "Switch-over failed; the live database is unchanged",
                        backup_service.promote_restore, restore_id, request.confirm,
                        audit_user_id=False,
                        allow_revision_mismatch=request.allow_revision_mismatch)

    return BackupResponse(
        success=True,
        message="The restored database is now live. Sign in again.",
        data=result
    )


@router.post("/restore/{restore_id}/rollback", response_model=BackupResponse)
def rollback_restore(
    request: SwitchRequest,
    restore_id: str = Path(pattern=RESTORE_ID_PATTERN),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Undo a promote: the database from before it becomes live again

    - **confirm**: the name of the live database
    """
    admin = (current_user.id, current_user.username)
    log_audit_event(db, admin[0], "backup_rollback", f"Rollback of restore {restore_id} started by '{admin[1]}'",
                     entity_type="backup", success=True)

    result = _run(db, admin, "backup_rollback", f"Rollback of restore {restore_id}",
                        "Rollback failed; the live database is unchanged",
                        backup_service.rollback_restore, restore_id, request.confirm,
                        audit_user_id=False,
                        allow_revision_mismatch=request.allow_revision_mismatch)

    return BackupResponse(
        success=True,
        message="The previous database is live again. Sign in again.",
        data=result
    )


@router.delete("/restore/{restore_id}", response_model=BackupResponse)
def drop_restore(
    restore_id: str = Path(pattern=RESTORE_ID_PATTERN),
    target: str = Query(default="restored", pattern=r'^(restored|previous)$'),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Drop a restored database, or the one kept from before a promote

    - **target**: `restored` (`<database>_restored_<id>`, the default) or
      `previous` (`<database>_before_restore_<id>`)

    The live database can never be dropped through this route.
    """
    result = _run(db, (current_user.id, current_user.username), "backup_restore_drop",
                        f"Dropping the {target} database of restore {restore_id}", "Drop failed",
                        backup_service.drop_restore, restore_id, target)

    return BackupResponse(
        success=True,
        message=f"Database '{result['dropped_database']}' dropped",
        data=result
    )


@router.delete("/delete/{backup_file}", response_model=BackupResponse)
def delete_backup(
    backup_file: str,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Delete a specific backup file

    - **backup_file**: Name of the backup file to delete
    """
    result = _run(db, (current_user.id, current_user.username), "backup_delete", "Backup deletion", "Delete failed",
                        backup_service.delete_backup, backup_file)

    return BackupResponse(
        success=True,
        message="Backup deleted successfully",
        data=result
    )


@router.post("/cleanup", response_model=BackupResponse)
def cleanup_old_backups(
    request: CleanupRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Clean up old manual backups, keeping only the most recent N

    - **keep_last_n**: Number of recent backups to keep (default: 30, minimum 1)

    Scheduled backups follow their own daily/weekly retention. The newest valid
    backup is never deleted.
    """
    result = _run(db, (current_user.id, current_user.username), "backup_cleanup",
                        f"Backup cleanup (keep_last_n={request.keep_last_n})", "Cleanup failed",
                        backup_service.auto_cleanup, request.keep_last_n)

    return BackupResponse(
        success=True,
        message=result["message"],
        data=result
    )


@router.get("/info", response_model=BackupResponse)
def get_database_info(current_user: User = Depends(require_admin)):
    """
    Get information about the current database

    Returns database location, size, revision and the backup retention settings
    """
    try:
        info = backup_service.get_database_info()
    except Exception:
        logger.exception("Reading database info failed")
        raise DatabaseError("Failed to get database info")

    return BackupResponse(
        success=True,
        message="Database information retrieved",
        data=info
    )


@router.post("/auto-backup", response_model=BackupResponse)
def auto_backup(
    request: Optional[ScheduledBackupRequest] = None,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Run the scheduled backup now: one backup, then daily/weekly retention

    The same job the scheduler (or `python -m services.backup_service
    scheduled` from cron) runs. Called here it backs up even if the last
    scheduled backup is recent, unless `force` is false.
    """
    request = request or ScheduledBackupRequest()
    result = _run(db, (current_user.id, current_user.username), "backup_auto", "Scheduled backup",
                        "Scheduled backup failed", backup_service.run_scheduled_backup,
                        request.keep_daily, request.keep_weekly, force=request.force)

    if result.get("skipped"):
        message = f"No backup made: {result.get('reason')}"
    else:
        message = "Scheduled backup created successfully"
    return BackupResponse(success=True, message=message, data=result)
