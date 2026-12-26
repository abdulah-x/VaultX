"""
Database Backup and Restore API Endpoints
"""

from fastapi import APIRouter, Depends, BackgroundTasks
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from typing import Optional
from datetime import datetime
import logging

from services.backup_service import backup_service, InvalidBackupName
from core.dependencies import require_admin, get_db
from core.audit import log_audit_event
from core.errors import DatabaseError, NotFoundError, ValidationError
from database.models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backup", tags=["Backup & Restore"])

AUTO_CLEANUP_KEEP = 30


class BackupRequest(BaseModel):
    backup_name: Optional[str] = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,64}$')


class RestoreRequest(BaseModel):
    backup_file: str = Field(min_length=1, max_length=128)


class CleanupRequest(BaseModel):
    keep_last_n: int = Field(default=30, ge=1, le=10000)


class BackupResponse(BaseModel):
    success: bool
    message: str
    data: dict


def _run(db: Session, admin: tuple, action: str, description: str, client_message: str, fn, *args):
    """Run one blocking backup operation with its audit row. The routes here are
    plain `def`, so this already runs on a worker thread, not the event loop.

    Tool output and exception text stay in the server log and the audit table;
    the client only ever gets `client_message` or a validation/not-found error.
    """
    user_id, username = admin
    # pg_dump / pg_restore can run for minutes: the pooled connection (and the
    # transaction the admin lookup opened) is not held while they do.
    db.close()
    try:
        result = fn(*args)
    except InvalidBackupName as e:
        log_audit_event(db, user_id, action, f"{description} rejected for '{username}': invalid name",
                         entity_type="backup", success=False, error_message="invalid_name")
        raise ValidationError(str(e))
    except FileNotFoundError:
        log_audit_event(db, user_id, action, f"{description} failed for '{username}': file not found",
                         entity_type="backup", success=False, error_message="file_not_found")
        raise NotFoundError("Backup file not found")
    except Exception as e:
        logger.exception("%s failed for admin %s", description, user_id)
        log_audit_event(db, user_id, action, f"{description} failed for '{username}'",
                         entity_type="backup", success=False, error_message=f"{type(e).__name__}: {e}")
        raise DatabaseError(client_message)

    log_audit_event(db, user_id, action, f"{description} by '{username}'",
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

    Returns backup information including file name and size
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


@router.post("/restore", response_model=BackupResponse)
def restore_backup(
    request: RestoreRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Restore database from a backup file

    - **backup_file**: Name of the backup file to restore

    ⚠️ WARNING: This will replace the current database!
    A pre-restore backup is created first; the restore runs in a single
    transaction, so a failed restore leaves the database unchanged.
    """
    # pg_restore issues DDL (DROP CONSTRAINT, etc.) that needs an exclusive
    # lock on tables this same request's own auth session has already
    # queried (e.g. users, via require_admin). Commit here to release that
    # implicit transaction/lock before the blocking subprocess runs -
    # otherwise pg_restore deadlocks against this request's own connection.
    #
    # The admin's id and name are read before that commit: touching the ORM
    # object afterwards would reload it and reopen the very transaction.
    admin = (current_user.id, current_user.username)
    db.commit()

    result = _run(db, admin, "backup_restore", "Database restore", "Restore failed",
                        backup_service.restore_backup, request.backup_file)

    return BackupResponse(
        success=True,
        message="Database restored successfully. Please restart the application.",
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
    Clean up old backups, keeping only the most recent N backups

    - **keep_last_n**: Number of recent backups to keep (default: 30, minimum 1)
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
    
    Returns database type, location, size, and other relevant information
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
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Create an automatic daily backup

    This endpoint can be called by a scheduled task (cron job, Task Scheduler, etc.)
    to perform automatic daily backups
    """
    timestamp = datetime.now().strftime("%Y%m%d")
    result = _run(db, (current_user.id, current_user.username), "backup_auto", "Automatic backup", "Auto-backup failed",
                        backup_service.create_backup, f"daily_{timestamp}")

    # Clean up old backups (keep last 30)
    background_tasks.add_task(backup_service.auto_cleanup, AUTO_CLEANUP_KEEP)

    return BackupResponse(
        success=True,
        message="Automatic backup created successfully",
        data=result
    )
