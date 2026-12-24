"""
Shared helper for writing to the audit_logs table.

One place to construct an AuditLog row so call sites across auth, password
reset, email verification, OAuth, trade import, portfolio sync, and backup
routes stay a single line each instead of duplicating the construction.
"""
import logging
from typing import Optional

from sqlalchemy.orm import Session

from core.validators import normalize_ip, strip_control_chars
from database.models import AuditLog

logger = logging.getLogger(__name__)

_MAX_TEXT_LENGTH = 1000
_MAX_USER_AGENT_LENGTH = 500


def _clean(value: Optional[str], max_length: int) -> Optional[str]:
    """Make caller-influenced text storable: PostgreSQL rejects NUL in text, and
    an over-long header must not turn one request into an arbitrarily large row."""
    if value is None:
        return None
    return strip_control_chars(str(value))[:max_length]


def log_audit_event(
    db: Session,
    user_id: Optional[int],
    action_type: str,
    description: str,
    *,
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    success: bool = True,
    error_message: Optional[str] = None,
) -> None:
    """Write one audit log row. Never raises - a logging failure must not
    break the request it's observing."""
    try:
        entry = AuditLog(
            user_id=user_id,
            action_type=action_type,
            action_description=_clean(description, _MAX_TEXT_LENGTH),
            entity_type=entity_type,
            entity_id=entity_id,
            ip_address=normalize_ip(ip_address) if ip_address is not None else None,
            user_agent=_clean(user_agent, _MAX_USER_AGENT_LENGTH),
            success=success,
            error_message=_clean(error_message, _MAX_TEXT_LENGTH),
        )
        db.add(entry)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error("Failed to write audit log (%s): %s", action_type, type(e).__name__)
