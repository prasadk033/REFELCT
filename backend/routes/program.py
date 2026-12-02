"""
Program API routes.

GET    /api/projects/{project_id}/program              — Get working program summary + status
GET    /api/projects/{project_id}/program/items        — List working program items
POST   /api/projects/{project_id}/program/generate     — Generate program from published brief
POST   /api/projects/{project_id}/program/items        — Add manual program item
PATCH  /api/program/items/{item_id}                    — Update working program item
DELETE /api/program/items/{item_id}                    — Delete working program item
GET    /api/projects/{project_id}/program/questions    — List AI questions
PATCH  /api/program/questions/{question_id}            — Update AI question (answer/dismiss)
GET    /api/program/items/{item_id}/brief-sources      — Get source brief cards for an item

Version Management:
GET    /api/projects/{project_id}/brief/published      — List published brief versions (latest 5)
POST   /api/projects/{project_id}/brief/publish        — Publish current working brief
GET    /api/projects/{project_id}/brief/published/{version_id} — Get specific published brief version

GET    /api/projects/{project_id}/program/published    — List published program versions (latest 5)
POST   /api/projects/{project_id}/program/publish      — Publish current working program
GET    /api/projects/{project_id}/program/published/{version_id} — Get specific published program version
"""
import uuid
import logging
import time
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
from sqlalchemy.orm import Session
from sqlalchemy import func, text, or_

from db import (
    get_db, Project, Card, Brief, User, Source,
    ProgramItem, ProgramQuestion,
    BriefPublishedVersion, BriefVersionCard,
    ProgramPublishedVersion, ProgramVersionItem,
    log_activity, utc_now
)
from auth.dependencies import get_current_user
from routes.cards import cleanup_rejected_cards

logger = logging.getLogger(__name__)

# Generation lock & status tracking
SERVER_BOOT_TIME = time.time()
PROGRAM_MAX_RUNTIME_SECONDS = 1200
PROGRAM_STALL_TIMEOUT_SECONDS = 300
ACTIVE_PROGRAM_STATES = {"queued", "generating", "cancelling"}
TERMINAL_PROGRAM_STATES = {"completed", "cancelled", "timed_out", "interrupted", "failed"}

_generation_status: Dict[str, Dict[str, Any]] = {}
_active_locks: Dict[str, tuple] = {}
_cancelled_program_runs: set = set()
_redis_client_pool = None


def _get_redis_client():
    """Get direct redis client with short timeout, avoiding dependency on rq."""
    global _redis_client_pool
    try:
        import redis
        from config import config
        if _redis_client_pool is None:
            _redis_client_pool = redis.ConnectionPool.from_url(
                config.REDIS_URL,
                socket_connect_timeout=1,
                socket_timeout=2
            )
        return redis.Redis(connection_pool=_redis_client_pool)
    except Exception:
        return None


def _acquire_generation_lock(
    project_id: str,
    run_id: str,
    ttl_seconds: int = PROGRAM_MAX_RUNTIME_SECONDS,
    force: bool = False,
) -> bool:
    """
    Acquire distributed lock for program generation via Redis (storing run_id ownership),
    falling back to in-memory active_locks tracking if Redis is unreachable.
    When force=True (e.g. taking over from a run already in 'cancelling' state), overwrites the lock.
    Returns True if acquired, False if already locked by another active run.
    """
    r = _get_redis_client()
    if r:
        try:
            lock_key = f"lock:program_gen:{project_id}"
            acquired = r.set(lock_key, run_id, nx=not force, ex=ttl_seconds)
            if acquired:
                _active_locks[project_id] = (run_id, time.time() + ttl_seconds)
                return True
            return False
        except Exception as e:
            logger.debug(f"Redis lock check bypassed ({e}); using local active_locks tracking.")

    # Local active_locks fallback
    now = time.time()
    existing = _active_locks.get(project_id)
    if not force and existing and now < existing[1]:
        return False
    _active_locks[project_id] = (run_id, now + ttl_seconds)
    return True


def _release_generation_lock(project_id: str, run_id: Optional[str] = None):
    """Release distributed generation lock only if owned by run_id (or unconditionally when run_id is None)."""
    existing = _active_locks.get(project_id)
    if run_id is None or (existing and existing[0] == run_id):
        _active_locks.pop(project_id, None)
    r = _get_redis_client()
    if r:
        try:
            lock_key = f"lock:program_gen:{project_id}"
            if run_id is None:
                r.delete(lock_key)
            else:
                current = r.get(lock_key)
                if current is not None:
                    if isinstance(current, bytes):
                        current = current.decode("utf-8")
                    if current == run_id:
                        r.delete(lock_key)
        except Exception as e:
            logger.debug(f"Redis lock release error: {e}")


def _mark_program_cancelled(project_id: str, run_id: Optional[str] = None):
    """Record run-scoped (and project-scoped fallback) cancellation flags."""
    if run_id:
        _cancelled_program_runs.add(run_id)
    r = _get_redis_client()
    if r:
        try:
            if run_id:
                r.set(f"reflect:cancelled:program:{project_id}:{run_id}", "1", ex=3600)
            r.set(f"reflect:cancelled:program:{project_id}", "1", ex=300)
        except Exception:
            pass


def _is_program_cancelled(project_id: str, run_id: Optional[str] = None) -> bool:
    """Check if program generation run was cancelled, timed out, or superseded."""
    if run_id and run_id in _cancelled_program_runs:
        return True
    st = _read_raw_generation_status(project_id)
    if run_id and st.get("run_id") and st.get("run_id") != run_id:
        return True
    if st.get("status") in ("idle", "cancelling", "cancelled", "timed_out", "interrupted"):
        return True
    r = _get_redis_client()
    if r:
        try:
            if run_id and r.exists(f"reflect:cancelled:program:{project_id}:{run_id}"):
                return True
            if not run_id and r.exists(f"reflect:cancelled:program:{project_id}"):
                return True
        except Exception:
            pass
    return False


def _sanitize_program_error(err: Exception) -> str:
    """Format technical exceptions into clear, professional, user-friendly messages."""
    err_str = str(err)
    lower = err_str.lower()
    if any(k in lower for k in ["psycopg2", "uniqueviolation", "sql:", "constraint", "transaction has been rolled back", "flush", "traceback", "relation", "foreignkey"]):
        return "A server processing error occurred while saving Program items. Please try generating again."
    if "ContextWindowExceededError" in err_str or "maximum context length" in err_str:
        return "The project has extensive source documents and Brief cards that exceeded single-pass capacity. The system has adjusted processing limits—please try generating again."
    if "timeout" in lower or "timed out" in lower:
        return "AI synthesis timed out while processing documents. Please try generating again."
    if "rate limit" in lower or "overloaded" in lower:
        return "The AI service is temporarily busy. Please wait a moment and try again."
    for marker in ["litellm.", "OpenAIException", "BadRequestError", "Traceback", "parameter="]:
        if marker in err_str:
            return "An unexpected error occurred during AI Program synthesis. Please try generating again."
    if err_str.startswith("RuntimeError: "):
        err_str = err_str[len("RuntimeError: "):]
    return err_str[:250]


def _save_program_v4_metadata(db: Session, project_id: str, user_id: str, v4_meta: Dict[str, Any]):
    """Persist Program v4 non-space classifications (requirements, exclusions, discrepancies, suggested_updates) durably."""
    import json
    from db import ActivityLog
    payload = v4_meta or {}
    r = _get_redis_client()
    if r:
        try:
            r.set(f"reflect:program_v4:{project_id}", json.dumps(payload), ex=86400 * 30)
        except Exception as exc:
            logger.debug(f"Redis program_v4 write error: {exc}")
    existing = (
        db.query(ActivityLog)
        .filter(ActivityLog.project_id == project_id, ActivityLog.event_type == "program_v4_metadata")
        .order_by(ActivityLog.created_at.desc())
        .first()
    )
    serialized = json.dumps(payload, default=str)
    if existing:
        existing.description = serialized
        existing.created_at = utc_now()
    else:
        db.add(
            ActivityLog(
                id=str(uuid.uuid4()),
                user_id=user_id,
                project_id=project_id,
                event_type="program_v4_metadata",
                title="Program v4 Classifications",
                description=serialized,
            )
        )


def _load_program_v4_metadata(db: Session, project_id: str) -> Dict[str, Any]:
    """Load persisted Program v4 non-space classifications from Redis or PostgreSQL ActivityLog."""
    import json
    from db import ActivityLog
    empty = {
        "requirements": [],
        "exclusions": [],
        "discrepancies": [],
        "suggested_updates": [],
        "pending_needs": [],
        "ambiguous": [],
        "spatial_clarifications": [],
        "conflicts": [],
        "context": [],
    }
    r = _get_redis_client()
    if r:
        try:
            raw = r.get(f"reflect:program_v4:{project_id}")
            if raw:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {**empty, **parsed}
        except Exception:
            pass
    row = (
        db.query(ActivityLog)
        .filter(ActivityLog.project_id == project_id, ActivityLog.event_type == "program_v4_metadata")
        .order_by(ActivityLog.created_at.desc())
        .first()
    )
    if row and row.description:
        try:
            parsed = json.loads(row.description)
            if isinstance(parsed, dict):
                return {**empty, **parsed}
        except Exception:
            pass
    return empty


def _read_raw_generation_status(project_id: str) -> Dict[str, Any]:
    """Read raw generation status from Redis or in-memory fallback without side effects."""
    r = _get_redis_client()
    if r:
        try:
            import json
            status_key = f"status:program_gen:{project_id}"
            raw = r.get(status_key)
            if raw:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
        except Exception:
            pass
    return dict(_generation_status.get(project_id, {"status": "idle"}))


def _set_generation_status(
    project_id: str,
    status_data: Dict[str, Any],
    expected_run_id: Optional[str] = None,
) -> bool:
    """
    Atomically-guarded generation status update across processes via Redis with in-memory fallback.
    Enforces run_id ownership and terminal-state immutability so stale callbacks cannot overwrite
    terminal states (COMPLETED/CANCELLED/TIMED_OUT/INTERRUPTED/FAILED) or newer runs.
    """
    new_status = status_data.get("status")
    current = _read_raw_generation_status(project_id)
    cur_run_id = current.get("run_id")
    cur_status = current.get("status", "idle")

    if expected_run_id is not None:
        if cur_run_id and cur_run_id != expected_run_id:
            return False
        if cur_run_id == expected_run_id:
            if cur_status in TERMINAL_PROGRAM_STATES:
                return False
            if cur_status == "cancelling" and new_status in ("queued", "generating"):
                return False

    payload = dict(status_data)
    if expected_run_id and not payload.get("run_id"):
        payload["run_id"] = expected_run_id
    if new_status in ("queued", "generating"):
        payload.setdefault("last_heartbeat_at", time.time())

    _generation_status[project_id] = payload
    r = _get_redis_client()
    if r:
        try:
            import json
            status_key = f"status:program_gen:{project_id}"
            r.set(status_key, json.dumps(payload), ex=3600)
        except Exception as e:
            logger.debug(f"Redis status persistence error: {e}")
    return True


def _get_generation_status(project_id: str) -> Dict[str, Any]:
    """
    Get generation status across processes via Redis with in-memory fallback.
    Detects container restarts (INTERRUPTED), hard deadlines / stalls (TIMED_OUT),
    and orphaned cancelling states without ever restarting a terminal job.
    """
    status_data = _read_raw_generation_status(project_id)
    cur_status = status_data.get("status", "idle")
    run_id = status_data.get("run_id")

    if cur_status in ACTIVE_PROGRAM_STATES:
        started_at = status_data.get("started_at", 0)
        last_hb = status_data.get("last_heartbeat_at") or started_at
        now = time.time()
        elapsed = now - started_at if started_at else 0

        next_terminal = None
        reason = ""

        # 1. Container restart detection: background thread died when backend restarted
        if started_at and started_at < (SERVER_BOOT_TIME - 5.0):
            next_terminal = "interrupted"
            reason = "Previous generation was interrupted when the backend container restarted. Please click Generate Program to start fresh."

        # 2. Hard maximum runtime deadline (20 minutes)
        elif cur_status in ("queued", "generating") and elapsed > PROGRAM_MAX_RUNTIME_SECONDS:
            next_terminal = "timed_out"
            reason = "Generation timed out after 20 minutes. Please click Generate Program to start fresh."

        # 3. Stall / heartbeat timeout (no progress for 5 minutes)
        elif cur_status in ("queued", "generating") and last_hb and (now - last_hb) > PROGRAM_STALL_TIMEOUT_SECONDS:
            next_terminal = "timed_out"
            reason = "Generation stalled with no progress for 5 minutes. Please click Generate Program to start fresh."

        # 4. Graceful finalize if cancelling worker never reported back within 45s
        elif cur_status == "cancelling":
            cancelling_at = status_data.get("cancelling_at") or now
            if (now - cancelling_at) > 45:
                next_terminal = "cancelled"
                reason = "Program generation cancelled by user."

        if next_terminal:
            logger.warning(
                f"Program generation for project {project_id} (run={run_id}) -> {next_terminal} "
                f"({int(elapsed)}s elapsed). Reason: {reason}"
            )
            _mark_program_cancelled(project_id, run_id)
            terminal_payload = {
                "status": next_terminal,
                "run_id": run_id,
                "error": reason if next_terminal in ("timed_out", "interrupted", "failed") else None,
                "ended_at": now,
            }
            _set_generation_status(project_id, terminal_payload, expected_run_id=run_id)
            _release_generation_lock(project_id, run_id=run_id)
            return _read_raw_generation_status(project_id)

    return status_data


router = APIRouter(tags=["program"])


# ── Helpers ──────────────────────────────────────────────────────────────────

def _get_user_project(db: Session, project_id: str, user_id: str) -> Project:
    project = db.query(Project).filter(
        Project.id == project_id,
        Project.user_id == user_id,
    ).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def _get_working_item(db: Session, item_id: str, user_id: str) -> ProgramItem:
    """Get a working (unversioned) program item ensuring user owns the project."""
    item = db.query(ProgramItem).filter(ProgramItem.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Program item not found")
    _get_user_project(db, item.project_id, user_id)
    return item


def _program_item_to_dict(item: ProgramItem) -> dict:
    return {
        "id": item.id,
        "project_id": item.project_id,
        "program_item_code": item.program_item_code,
        "name": item.name,
        "type": item.type,
        "requirement": item.requirement,
        "function": item.function,
        "quantity": item.quantity,
        "capacity": item.capacity,
        "area": item.area,
        "unit": item.unit,
        "key_considerations": item.key_considerations or [],
        "notes": item.notes,
        "status": item.status,
        "source_brief_card_ids": item.source_brief_card_ids or [],
        "source_brief_version_id": item.source_brief_version_id,
        "created_by": item.created_by,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def _question_to_dict(q: ProgramQuestion) -> dict:
    return {
        "id": q.id,
        "project_id": q.project_id,
        "program_item_id": q.program_item_id,
        "question": q.question,
        "reason": q.reason,
        "source_brief_card_ids": q.source_brief_card_ids or [],
        "status": q.status,
        "answer": q.answer,
        "created_at": q.created_at.isoformat() if q.created_at else None,
        "updated_at": q.updated_at.isoformat() if q.updated_at else None,
    }


def _assign_program_codes(db: Session, project_id: str):
    """Assign sequential PRG-XXX codes to program items that don't have one."""
    items = db.query(ProgramItem).filter(
        ProgramItem.project_id == project_id,
        ProgramItem.program_item_code.is_(None)
    ).order_by(ProgramItem.created_at).all()

    # Find highest existing code number
    existing = db.query(ProgramItem).filter(
        ProgramItem.project_id == project_id,
        ProgramItem.program_item_code.isnot(None)
    ).all()
    max_num = 0
    for ex in existing:
        code = ex.program_item_code or ""
        if code.startswith("PRG-"):
            try:
                num = int(code[4:])
                if num > max_num:
                    max_num = num
            except ValueError:
                pass

    for item in items:
        max_num += 1
        item.program_item_code = f"PRG-{max_num:03d}"
    db.commit()


def _check_brief_unpublished_changes(db: Session, project_id: str):
    """
    Check if working accepted Brief cards differ from the latest published Brief version.
    Returns (has_changes: bool, accepted_count: int, latest_version: Optional[BriefPublishedVersion])
    """
    accepted_cards = db.query(Card).filter(
        Card.project_id == project_id,
        Card.status == "accepted",
    ).all()
    accepted_count = len(accepted_cards)
    if accepted_count == 0:
        return False, 0, None

    latest = db.query(BriefPublishedVersion).filter(
        BriefPublishedVersion.project_id == project_id
    ).order_by(BriefPublishedVersion.version_number.desc()).first()

    if not latest:
        return True, accepted_count, None

    if latest.card_count != accepted_count:
        return True, accepted_count, latest

    snapshot_map = {sc.card_id: (sc.snapshot_data or {}) for sc in latest.snapshot_cards if sc.card_id}
    accepted_ids = {c.id for c in accepted_cards}
    if set(snapshot_map.keys()) != accepted_ids:
        return True, accepted_count, latest

    for c in accepted_cards:
        snap = snapshot_map.get(c.id, {})
        if (
            snap.get("title") != c.title or
            snap.get("content") != c.content or
            snap.get("status") != c.status or
            snap.get("card_type") != c.card_type
        ):
            return True, accepted_count, latest

    return False, accepted_count, latest


def _check_program_unpublished_changes(db: Session, project_id: str):
    """
    Check if working program items differ from the latest published Program version.
    Returns (has_changes: bool, working_count: int, latest_version: Optional[ProgramPublishedVersion])
    """
    working_items = db.query(ProgramItem).filter(
        ProgramItem.project_id == project_id
    ).all()
    working_count = len(working_items)
    if working_count == 0:
        return False, 0, None

    latest = db.query(ProgramPublishedVersion).filter(
        ProgramPublishedVersion.project_id == project_id
    ).order_by(ProgramPublishedVersion.version_number.desc()).first()

    if not latest:
        return True, working_count, None

    if latest.item_count != working_count:
        return True, working_count, latest

    snapshot_map = {si.program_item_id: (si.snapshot_data or {}) for si in latest.snapshot_items if si.program_item_id}
    working_ids = {it.id for it in working_items}
    if set(snapshot_map.keys()) != working_ids:
        return True, working_count, latest

    for it in working_items:
        snap = snapshot_map.get(it.id, {})
        if (
            snap.get("name") != it.name or
            snap.get("type") != it.type or
            snap.get("requirement") != it.requirement or
            snap.get("function") != it.function or
            snap.get("quantity") != it.quantity or
            snap.get("capacity") != it.capacity or
            snap.get("area") != it.area or
            snap.get("unit") != it.unit or
            snap.get("status") != it.status or
            snap.get("notes") != it.notes or
            snap.get("key_considerations") != (it.key_considerations or [])
        ):
            return True, working_count, latest

    return False, working_count, latest


# ── Working Program Summary ───────────────────────────────────────────────────

@router.get("/api/projects/{project_id}/program")
def get_program_summary(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get the working program summary and status for a project."""
    _get_user_project(db, project_id, user.id)

    items = db.query(ProgramItem).filter(ProgramItem.project_id == project_id).all()
    questions = db.query(ProgramQuestion).filter(ProgramQuestion.project_id == project_id).all()

    total = len(items)
    spaces = sum(1 for it in items if it.type == "SPACE")
    groups = sum(1 for it in items if it.type == "GROUP")
    requirements = sum(1 for it in items if it.type == "REQUIREMENT")
    functions = sum(1 for it in items if it.type == "FUNCTION")
    under_review = sum(1 for it in items if it.status == "UNDER_REVIEW")
    open_questions = sum(1 for q in questions if q.status == "OPEN")
    v4_meta = _load_program_v4_metadata(db, project_id)

    # Get latest published brief version for this project
    latest_brief_version = db.query(BriefPublishedVersion).filter(
        BriefPublishedVersion.project_id == project_id
    ).order_by(BriefPublishedVersion.version_number.desc()).first()

    # Get latest published program version
    latest_prog_version = db.query(ProgramPublishedVersion).filter(
        ProgramPublishedVersion.project_id == project_id
    ).order_by(ProgramPublishedVersion.version_number.desc()).first()

    # Unpublished changes detection
    has_changes, working_count, _ = _check_program_unpublished_changes(db, project_id)

    # Determine source brief context
    source_brief_info = None
    if latest_brief_version:
        source_brief_info = {
            "id": latest_brief_version.id,
            "version_number": latest_brief_version.version_number,
            "card_count": latest_brief_version.card_count,
            "published_at": latest_brief_version.published_at.isoformat() if latest_brief_version.published_at else None,
        }

    # Previous program info for update context display
    prev_program_info = None
    if latest_prog_version:
        prev_program_info = {
            "id": latest_prog_version.id,
            "version_number": latest_prog_version.version_number,
            "item_count": latest_prog_version.item_count,
            "published_at": latest_prog_version.published_at.isoformat() if latest_prog_version.published_at else None,
        }

    has_working_program = total > 0

    active_cards_count = db.query(Card).filter(
        Card.project_id == project_id,
        Card.status != "rejected"
    ).count()

    sources_count = db.query(Source).filter(
        Source.project_id == project_id
    ).count()

    can_generate = active_cards_count > 0 or sources_count > 0

    return {
        "mode": "working",
        "version": None,
        "status": "unpublished",
        "editable": True,
        "has_unpublished_changes": has_changes,
        "has_working_program": has_working_program,
        "can_generate": can_generate,
        "active_cards_count": active_cards_count,
        "sources_count": sources_count,
        "total_items": total,
        "spaces": spaces,
        "groups": groups,
        "requirements": requirements,
        "functions": functions,
        "under_review": under_review,
        "open_questions": open_questions,
        "v4_metadata": v4_meta,
        "source_brief_version": source_brief_info,
        "previous_program_version": prev_program_info,
        "latest_published_version": {
            "id": latest_prog_version.id,
            "version_number": latest_prog_version.version_number,
            "item_count": latest_prog_version.item_count,
        } if latest_prog_version else None,
        "generation_status": _get_generation_status(project_id),
        "coverage_audit": _get_generation_status(project_id).get("coverage_audit"),
    }


@router.post("/api/projects/{project_id}/program/v4/dismiss")
def dismiss_program_v4_review_item(
    project_id: str,
    body: Dict[str, Any],
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Dismiss a suggested_update, discrepancy, or conflict from Program v4 Review & Changes."""
    _get_user_project(db, project_id, user.id)
    category = str(body.get("category") or "").strip()
    idx = body.get("index")
    if category not in {"suggested_updates", "discrepancies", "conflicts"} or not isinstance(idx, int):
        raise HTTPException(status_code=400, detail="Valid category and integer index required.")
    v4_meta = _load_program_v4_metadata(db, project_id)
    items = list(v4_meta.get(category) or [])
    if 0 <= idx < len(items):
        items.pop(idx)
        v4_meta[category] = items
        _save_program_v4_metadata(db, project_id, user.id, v4_meta)
        db.commit()
    return {"status": "dismissed", "v4_metadata": v4_meta}


# ── Working Program Items ─────────────────────────────────────────────────────

@router.get("/api/projects/{project_id}/program/items")
def list_program_items(
    project_id: str,
    type_filter: Optional[str] = Query(None, alias="type"),
    status_filter: Optional[str] = Query(None, alias="status"),
    search: Optional[str] = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all working program items for a project."""
    _get_user_project(db, project_id, user.id)

    query = db.query(ProgramItem).filter(ProgramItem.project_id == project_id)

    if type_filter:
        query = query.filter(ProgramItem.type == type_filter.upper())
    if status_filter:
        query = query.filter(ProgramItem.status == status_filter.upper())

    items = query.order_by(ProgramItem.program_item_code, ProgramItem.created_at).all()

    # Apply search filter in Python (simpler for JSON fields)
    if search:
        s = search.lower()
        items = [
            it for it in items if (
                s in (it.name or "").lower() or
                s in (it.requirement or "").lower() or
                s in (it.function or "").lower() or
                s in (it.notes or "").lower() or
                s in (it.program_item_code or "").lower() or
                any(s in cid.lower() for cid in (it.source_brief_card_ids or []))
            )
        ]

    return [_program_item_to_dict(it) for it in items]


@router.post("/api/projects/{project_id}/program/items")
def create_program_item(
    project_id: str,
    body: dict,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Manually add a Program Item to the working dataset."""
    _get_user_project(db, project_id, user.id)

    if not body.get("name"):
        raise HTTPException(status_code=400, detail="Program item name is required.")

    item_type = (body.get("type") or "SPACE").upper()
    if item_type not in {"SPACE", "REQUIREMENT", "FUNCTION"}:
        item_type = "SPACE"

    status = (body.get("status") or "PROVISIONAL").upper()
    if status not in {"CONFIRMED", "PROVISIONAL", "UNDER_REVIEW", "QUESTION"}:
        status = "PROVISIONAL"

    item = ProgramItem(
        id=str(uuid.uuid4()),
        project_id=project_id,
        name=body.get("name", "").strip(),
        type=item_type,
        requirement=body.get("requirement") or None,
        function=body.get("function") or None,
        quantity=body.get("quantity"),
        capacity=body.get("capacity") or None,
        area=body.get("area"),
        unit=body.get("unit") or None,
        key_considerations=body.get("key_considerations") or [],
        notes=body.get("notes") or None,
        status=status,
        source_brief_card_ids=body.get("source_brief_card_ids") or [],
        created_by="ARCHITECT",
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    # Assign code
    _assign_program_codes(db, project_id)
    db.refresh(item)

    log_activity(
        db=db,
        user_id=user.id,
        event_type="program_item_created",
        title="Program item added",
        description=f"Added '{item.name}' ({item.type})",
        project_id=project_id,
    )

    return _program_item_to_dict(item)


@router.patch("/api/program/items/{item_id}")
def update_program_item(
    item_id: str,
    body: dict,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update a working Program Item. Refuses to edit published snapshots (enforced in schema)."""
    item = _get_working_item(db, item_id, user.id)

    updatable = [
        "name", "type", "requirement", "function", "quantity",
        "capacity", "area", "unit", "key_considerations", "notes",
        "status", "source_brief_card_ids",
    ]
    for field in updatable:
        if field in body:
            value = body[field]
            if field == "type" and value:
                value = value.upper()
                if value not in {"SPACE", "GROUP", "REQUIREMENT", "FUNCTION"}:
                    value = "SPACE"
            if field == "status" and value:
                value = value.upper()
                if value not in {"CONFIRMED", "PROVISIONAL", "UNDER_REVIEW", "QUESTION"}:
                    value = "PROVISIONAL"
            setattr(item, field, value)

    # Protect architect-modified AI rows from being overwritten on future re-runs
    item.created_by = "ARCHITECT"
    item.updated_at = utc_now()
    db.commit()
    db.refresh(item)

    log_activity(
        db=db,
        user_id=user.id,
        event_type="program_item_updated",
        title="Program item updated",
        description=f"Updated '{item.name}'",
        project_id=item.project_id,
    )

    return _program_item_to_dict(item)


@router.delete("/api/program/items/{item_id}")
def delete_program_item(
    item_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a working Program Item. Does not delete related Brief Cards."""
    item = _get_working_item(db, item_id, user.id)
    project_id = item.project_id
    name = item.name

    db.delete(item)
    db.commit()

    log_activity(
        db=db,
        user_id=user.id,
        event_type="program_item_deleted",
        title="Program item deleted",
        description=f"Deleted '{name}'",
        project_id=project_id,
    )

    return {"detail": "Program item deleted"}


# ── AI Questions ──────────────────────────────────────────────────────────────

def _build_contextual_question(
    name: str,
    item_type: str = "SPACE",
    requirement: Optional[str] = None,
    missing_area: bool = False,
    missing_capacity: bool = False,
    status: str = "PROPOSED"
) -> tuple[str, str]:
    """Generate a context-aware, non-boilerplate architectural question based on item details."""
    itype = (item_type or "SPACE").upper()
    req_snippet = (requirement or "").strip()
    name_lower = (name or "").lower()

    if itype == "SPACE":
        if "bedroom" in name_lower:
            q_text = f"What is the required allocation of family vs guest rooms, and are ensuite bathrooms required for {name}?"
            reason = f"Clarify accommodation breakdown and sanitary adjacencies for {name}."
        elif "kitchen" in name_lower or "dining" in name_lower or "living" in name_lower:
            q_text = f"Should {name} be configured as an integrated open-plan environment or acoustically partitioned?"
            reason = f"Clarify functional spatial relationship and enclosure criteria for {name}."
        elif missing_area and missing_capacity:
            q_text = f"What are the target floor area, occupancy capacity, and specific spatial boundaries for {name}?"
            reason = f"Dimensional envelope and occupancy criteria for {name} are unstated in the Brief."
        elif missing_area:
            q_text = f"What is the intended net square footage or spatial allocation for {name}?"
            reason = f"Target floor area for {name} is unconfirmed."
        else:
            q_text = f"What are the primary functional adjacencies and access requirements for {name}?"
            reason = f"Spatial orientation and adjacency relationships for {name} require confirmation."
    elif itype == "FUNCTION":
        if any(w in name_lower for w in ("additional", "secondary", "amenit", "recreat")):
            q_text = f"Which specific secondary or optional functions (e.g. gym, workshop, wine cellar) should be formally programmed for {name}?"
            reason = f"Scope and inclusion of optional secondary facilities under {name} requires confirmation."
        else:
            q_text = f"What spatial provisions, equipment, and environmental criteria are required to support {name}?"
            reason = f"Operational requirements and physical accommodations for {name} require architectural clarification."
    elif itype == "REQUIREMENT":
        if any(w in name_lower for w in ("opening", "window", "skylight", "facade", "exterior", "appearance")):
            q_text = f"What specific structural, conservation, or aesthetic constraints apply to {name}?"
            reason = f"Clarify heritage, building envelope, and regulatory specifications for {name}."
        elif any(w in name_lower for w in ("interior", "material", "finish", "identity", "quality")):
            q_text = f"What specific architectural materials, finishes, or acoustic standards must be established for {name}?"
            reason = f"Material specifications and identity standards for {name} require definition."
        else:
            q_text = f"How should the project requirement for '{name}' be resolved and integrated into the spatial program?"
            reason = f"Implementation criteria and spatial implications for {name} require confirmation."
    else:
        q_text = f"What specific programmatic criteria and client expectations must be met for {name}?"
        reason = f"Project criteria for {name} require clarification."

    if req_snippet:
        reason += f" Synthesized from {name} ({status}): {req_snippet[:140]}"

    return q_text, reason


@router.get("/api/projects/{project_id}/program/questions")
def list_program_questions(
    project_id: str,
    status_filter: Optional[str] = Query(None, alias="status"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List AI Questions for this project's program. Synthesizes initial questions if none exist yet."""
    _get_user_project(db, project_id, user.id)

    query = db.query(ProgramQuestion).filter(ProgramQuestion.project_id == project_id)
    if status_filter:
        query = query.filter(ProgramQuestion.status == status_filter.upper())

    questions = query.order_by(ProgramQuestion.created_at).all()

    # If no questions exist yet and no filter applied, synthesize questions from existing items
    if not questions and not status_filter:
        items = db.query(ProgramItem).filter(ProgramItem.project_id == project_id).all()
        if items:
            synth_qs = []
            for item in items:
                st = (item.status or "").upper()
                has_missing = not item.area or not item.capacity
                if st in ("UNDER_REVIEW", "QUESTION") or (has_missing and len(synth_qs) < 4):
                    q_text, q_reason = _build_contextual_question(
                        name=item.name,
                        item_type=item.type or "SPACE",
                        requirement=item.requirement,
                        missing_area=not item.area,
                        missing_capacity=not item.capacity,
                        status=st
                    )
                    q = ProgramQuestion(
                        id=str(uuid.uuid4()),
                        project_id=project_id,
                        program_item_id=item.id,
                        question=q_text,
                        reason=q_reason,
                        source_brief_card_ids=item.source_brief_card_ids or [],
                        status="OPEN",
                    )
                    db.add(q)
                    synth_qs.append(q)
                    if len(synth_qs) >= 5:
                        break
            if synth_qs:
                db.commit()
                for sq in synth_qs:
                    db.refresh(sq)
                questions = synth_qs

    return [_question_to_dict(q) for q in questions]


@router.post("/api/projects/{project_id}/program/questions", status_code=201)
def create_program_question(
    project_id: str,
    body: dict,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new manual clarification question."""
    _get_user_project(db, project_id, user.id)
    question_text = (body.get("question") or "").strip()
    if not question_text:
        raise HTTPException(status_code=400, detail="Question text is required")

    q = ProgramQuestion(
        id=str(uuid.uuid4()),
        project_id=project_id,
        program_item_id=body.get("program_item_id") or None,
        question=question_text,
        reason=(body.get("reason") or "").strip() or "Architect clarification inquiry",
        source_brief_card_ids=body.get("source_brief_card_ids") or [],
        status="OPEN",
    )
    db.add(q)
    db.commit()
    db.refresh(q)
    return _question_to_dict(q)


@router.delete("/api/program/questions/{question_id}")
def delete_program_question(
    question_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a clarification question."""
    q = db.query(ProgramQuestion).filter(ProgramQuestion.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    _get_user_project(db, q.project_id, user.id)
    db.delete(q)
    db.commit()
    return {"status": "deleted", "id": question_id}


@router.patch("/api/program/questions/{question_id}")
def update_program_question(
    question_id: str,
    body: dict,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Answer or dismiss an AI Question."""
    q = db.query(ProgramQuestion).filter(ProgramQuestion.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    _get_user_project(db, q.project_id, user.id)

    allowed_statuses = {"OPEN", "ANSWERED", "DISMISSED"}
    if "status" in body:
        s = (body["status"] or "").upper()
        if s in allowed_statuses:
            q.status = s
    if "answer" in body:
        q.answer = body["answer"]

    q.updated_at = utc_now()
    db.commit()
    db.refresh(q)

    return _question_to_dict(q)


# ── Brief Source Traceability ─────────────────────────────────────────────────

@router.get("/api/program/items/{item_id}/brief-sources")
def get_brief_sources_for_item(
    item_id: str,
    program_version_id: Optional[str] = Query(None, description="Optional published program version ID for historical reconstruction"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get the Brief Cards that a Program Item was derived from.
    Historical Program versions resolve source cards from the immutable
    BriefVersionCard snapshot associated with the Program's source Brief version.
    """
    source_card_ids = []
    source_brief_version_id = None

    # 1. Try finding in working ProgramItem
    working_item = db.query(ProgramItem).filter(ProgramItem.id == item_id).first()
    if working_item:
        _get_user_project(db, working_item.project_id, user.id)
        source_card_ids = working_item.source_brief_card_ids or []
        if not source_card_ids:
            return []
        cards = db.query(Card).filter(Card.id.in_(source_card_ids)).all()
        return [
            {
                "id": card.id,
                "card_type": card.card_type,
                "title": card.title,
                "content": card.content,
                "evidence": card.evidence,
                "source_document": card.source_document,
                "section": card.section,
                "status": card.status,
                "is_snapshot": False,
            }
            for card in cards
        ]
    else:
        # 2. Try finding in published snapshot (ProgramVersionItem)
        vitem = db.query(ProgramVersionItem).filter(
            (ProgramVersionItem.id == item_id) |
            (ProgramVersionItem.program_item_id == item_id)
        ).first()
        if vitem:
            prog_ver = db.query(ProgramPublishedVersion).filter(
                ProgramPublishedVersion.id == vitem.program_version_id
            ).first()
            if prog_ver:
                _get_user_project(db, prog_ver.project_id, user.id)
                source_brief_version_id = prog_ver.source_brief_version_id
            sdata = vitem.snapshot_data or {}
            source_card_ids = sdata.get("source_brief_card_ids") or []
        else:
            # 3. Check inside snapshot_data of program_version_id if supplied
            if program_version_id:
                prog_ver = db.query(ProgramPublishedVersion).filter(
                    ProgramPublishedVersion.id == program_version_id
                ).first()
                if prog_ver:
                    _get_user_project(db, prog_ver.project_id, user.id)
                    source_brief_version_id = prog_ver.source_brief_version_id
                    for s_item in prog_ver.snapshot_items:
                        s_dict = s_item.snapshot_data or {}
                        if s_dict.get("id") == item_id or s_item.id == item_id or s_item.program_item_id == item_id:
                            source_card_ids = s_dict.get("source_brief_card_ids") or []
                            break
            if not source_card_ids and not working_item:
                raise HTTPException(status_code=404, detail="Program item not found")

    # If program_version_id was explicitly passed as query param, override source_brief_version_id from that version
    if program_version_id:
        pv = db.query(ProgramPublishedVersion).filter(ProgramPublishedVersion.id == program_version_id).first()
        if pv:
            _get_user_project(db, pv.project_id, user.id)
            if pv.source_brief_version_id:
                source_brief_version_id = pv.source_brief_version_id

    if not source_card_ids:
        return []

    results = []
    found_card_ids = set()

    # 3. If associated with a published Brief version, resolve directly and strictly from immutable BriefVersionCard snapshot
    if source_brief_version_id:
        snapshot_records = db.query(BriefVersionCard).filter(
            BriefVersionCard.brief_version_id == source_brief_version_id
        ).order_by(BriefVersionCard.id.asc()).all()

        for rec in snapshot_records:
            sc_data = rec.snapshot_data or {}
            sc_id = rec.card_id or sc_data.get("id")
            if sc_id in source_card_ids or sc_data.get("id") in source_card_ids:
                results.append({
                    "id": sc_id,
                    "card_type": sc_data.get("card_type") or sc_data.get("type"),
                    "title": sc_data.get("title") or sc_data.get("name"),
                    "content": sc_data.get("content") or sc_data.get("key_information") or sc_data.get("description"),
                    "evidence": sc_data.get("evidence"),
                    "source_document": sc_data.get("source_document"),
                    "section": sc_data.get("section"),
                    "status": sc_data.get("status", "accepted"),
                    "is_snapshot": True,
                })

        # Strict requirement: Never fall back to mutable live cards table when source_brief_version_id is available
        return results

    # 4. Fallback to live Card table ONLY when no published Brief version exists (e.g. unversioned draft)
    cards = db.query(Card).filter(Card.id.in_(source_card_ids)).all()
    for card in cards:
        results.append({
            "id": card.id,
            "card_type": card.card_type,
            "title": card.title,
            "content": card.content,
            "evidence": card.evidence,
            "source_document": card.source_document,
            "section": card.section,
            "status": card.status,
            "is_snapshot": False,
        })

    return results


# ── Program Publishing Core Logic ─────────────────────────────────────────────

def _execute_publish_program(db: Session, project_id: str, user_id: str) -> ProgramPublishedVersion:
    """
    Publish the current working Program as an immutable snapshot.
    Validates the draft, assigns the next version atomically, and snapshots all items and questions.
    """
    has_changes, working_count, latest_prog_version = _check_program_unpublished_changes(db, project_id)
    if working_count == 0:
        raise HTTPException(
            status_code=400,
            detail="No Program Items to publish. Generate a Program first."
        )

    if not has_changes and latest_prog_version:
        raise HTTPException(
            status_code=409,
            detail=f"The current working Program is identical to published V{latest_prog_version.version_number}. No new changes to publish."
        )

    working_items = db.query(ProgramItem).filter(
        ProgramItem.project_id == project_id
    ).order_by(ProgramItem.program_item_code, ProgramItem.created_at).all()

    working_questions = db.query(ProgramQuestion).filter(
        ProgramQuestion.project_id == project_id
    ).order_by(ProgramQuestion.created_at).all()
    snapshot_questions = [_question_to_dict(q) for q in working_questions]

    # Determine next version atomically
    latest_locked = db.query(ProgramPublishedVersion).filter(
        ProgramPublishedVersion.project_id == project_id
    ).with_for_update().order_by(ProgramPublishedVersion.version_number.desc()).first()

    next_version_number = (latest_locked.version_number + 1) if latest_locked else 1

    latest_brief_version = db.query(BriefPublishedVersion).filter(
        BriefPublishedVersion.project_id == project_id
    ).order_by(BriefPublishedVersion.version_number.desc()).first()

    prog_pub_version = ProgramPublishedVersion(
        id=str(uuid.uuid4()),
        project_id=project_id,
        version_number=next_version_number,
        source_brief_version_id=latest_brief_version.id if latest_brief_version else None,
        previous_program_version_id=latest_locked.id if latest_locked else None,
        item_count=len(working_items),
        snapshot_questions=snapshot_questions,
        published_at=utc_now(),
        published_by=user_id,
    )
    db.add(prog_pub_version)
    db.flush()

    for item in working_items:
        snapshot = _program_item_to_dict(item)
        vi = ProgramVersionItem(
            id=str(uuid.uuid4()),
            program_version_id=prog_pub_version.id,
            program_item_id=item.id,
            snapshot_data=snapshot,
        )
        db.add(vi)

    db.commit()

    log_activity(
        db=db,
        user_id=user_id,
        event_type="program_published",
        title=f"Program V{next_version_number} published",
        description=f"Published {len(working_items)} Program Items as V{next_version_number}",
        project_id=project_id,
    )

    logger.info(
        f"Published Program V{next_version_number} for project {project_id} "
        f"({len(working_items)} items)"
    )

    return prog_pub_version


# ── Program Generation ────────────────────────────────────────────────────────

def _run_program_generation(
    project_id: str,
    user_id: str,
    previous_program_version_id: Optional[str] = None,
    run_id: Optional[str] = None,
):
    """Background task: generate program items from current project data."""
    from db import (
        SessionLocal, Project,
        ProgramPublishedVersion, ProgramItem, ProgramQuestion, Card, Source
    )
    from agents.program_agent import ProgramAgent
    from agents.brief_agent import format_project_context

    run_id = run_id or str(uuid.uuid4())
    gen_started_at = time.time()
    deadline_ts = gen_started_at + float(PROGRAM_MAX_RUNTIME_SECONDS)
    _set_generation_status(project_id, {
        "status": "generating",
        "run_id": run_id,
        "error": None,
        "step": "Synthesizing spatial and functional criteria from active workspace cards and sources...",
        "started_at": gen_started_at,
        "last_heartbeat_at": gen_started_at,
    }, expected_run_id=run_id)

    db = SessionLocal()
    try:
        project = db.query(Project).filter(Project.id == project_id).first()
        if not project:
            logger.error(f"Program generation: project {project_id} not found")
            _set_generation_status(project_id, {
                "status": "failed",
                "run_id": run_id,
                "error": "Project not found",
                "ended_at": time.time(),
            }, expected_run_id=run_id)
            return

        # 1. Fetch active Brief Cards (accepted and pending)
        active_cards_models = db.query(Card).filter(
            Card.project_id == project_id,
            Card.status != "rejected"
        ).order_by(Card.created_at.asc()).all()

        brief_cards = []
        for c in active_cards_models:
            brief_cards.append({
                "id": c.id,
                "card_type": c.card_type,
                "title": c.title,
                "content": c.content,
                "evidence": c.evidence,
                "section": c.section,
                "status": c.status,
                "source_document": c.source_document,
            })

        # 2. Fetch uploaded source documents & full extracted content (zero truncation; ProgramAgent chunks safely)
        source_models = db.query(Source).filter(Source.project_id == project_id).all()
        source_docs = []
        for s in source_models:
            raw_text = (s.extracted_text or s.ocr_text or "").strip()
            source_docs.append({
                "id": s.id,
                "file_name": s.file_name,
                "file_type": s.file_type,
                "description": s.description or "",
                "content_snippet": raw_text,
                "status": s.approval_status or s.processing_status,
            })

        if not brief_cards and not source_docs:
            logger.error(f"Program generation: no active cards or documents available for project {project_id}")
            _set_generation_status(project_id, {
                "status": "failed",
                "error": "No project documents or Brief cards available.",
                "failed_at": time.time(),
            })
            return

        # 3. Get previous program items for context (if updating)
        previous_items = None
        previous_version_num = None
        if previous_program_version_id:
            prev_prog_version = db.query(ProgramPublishedVersion).filter(
                ProgramPublishedVersion.id == previous_program_version_id
            ).first()
            if prev_prog_version:
                prev_snapshot_items = prev_prog_version.snapshot_items
                previous_items = [si.snapshot_data for si in prev_snapshot_items if si.snapshot_data]
                previous_version_num = prev_prog_version.version_number

        # If no published version snapshot found, check for existing working program items
        if not previous_items:
            existing_working = db.query(ProgramItem).filter(
                ProgramItem.project_id == project_id
            ).order_by(ProgramItem.created_at.asc()).all()
            if existing_working:
                previous_items = [
                    {
                        "program_item_code": it.program_item_code,
                        "name": it.name,
                        "type": it.type,
                        "requirement": it.requirement,
                        "function": it.function,
                        "quantity": it.quantity,
                        "capacity": it.capacity,
                        "area": it.area,
                        "unit": it.unit,
                        "key_considerations": it.key_considerations or [],
                        "notes": it.notes,
                        "status": it.status,
                        "source_brief_card_ids": it.source_brief_card_ids or [],
                    }
                    for it in existing_working
                ]
                previous_version_num = "Draft"

        prev_brief_map: Dict[str, List[str]] = {}
        for pit in (previous_items or []):
            p_name = (pit.get("name") or "").strip().lower()
            p_ids = pit.get("source_brief_card_ids") or []
            if p_name and p_ids:
                prev_brief_map[p_name] = list(p_ids)

        project_context = format_project_context(
            project_name=project.name,
            project_type=project.project_type,
            location=project.location,
            client=project.client,
            description=project.description,
        )

        accepted_cards_count = sum(1 for c in active_cards_models if c.status == "accepted")
        pending_cards_count = sum(1 for c in active_cards_models if c.status != "accepted")
        total_cards_count = len(brief_cards)
        total_sources = len(source_docs)
        total_raw_chars = sum(len(s["content_snippet"]) for s in source_docs)
        sources_summary = [f"{s['file_name']} ({len(s['content_snippet'])} chars)" for s in source_docs]

        prev_items_count = len(previous_items) if previous_items else 0
        prev_desc = f"Program V{previous_version_num}" if isinstance(previous_version_num, int) else (f"Existing Program {previous_version_num}" if previous_version_num else "None")

        banner = (
            f"\n[REFLECT] ======================================================================\n"
            f"[REFLECT] 🚀 PROGRAM GENERATION INITIATED\n"
            f"[REFLECT] Project: '{project.name}' (ID: {project_id})\n"
            f"[REFLECT] • Brief Cards Input: {total_cards_count} total ({accepted_cards_count} accepted, {pending_cards_count} pending/unaccepted)\n"
            f"[REFLECT] • Raw Source Documents: {total_sources} document(s) ({total_raw_chars} total characters)\n"
            f"[REFLECT]   Files: {', '.join(sources_summary) if sources_summary else 'None'}\n"
            f"[REFLECT] • Preserved Prior Context: {prev_items_count} items from {prev_desc}\n"
            f"[REFLECT] ======================================================================"
        )
        print(banner)
        logger.info(banner)

        if _is_program_cancelled(project_id, run_id):
            print(f"\n[REFLECT] ⏹ Program generation halted before agent call for project {project_id} (run={run_id}).\n")
            logger.info(f"Program generation halted before agent call for project {project_id} (run={run_id})")
            _set_generation_status(project_id, {
                "status": "cancelled",
                "run_id": run_id,
                "error": None,
                "ended_at": time.time(),
            }, expected_run_id=run_id)
            db.rollback()
            return

        def _prog_cb(step_msg: str):
            if _is_program_cancelled(project_id, run_id):
                raise RuntimeError("Program generation cancelled by user.")
            if time.time() > deadline_ts:
                raise TimeoutError("Generation timed out after 20 minutes. Please click Generate Program to start fresh.")
            _set_generation_status(project_id, {
                "status": "generating",
                "run_id": run_id,
                "error": None,
                "step": step_msg,
                "started_at": gen_started_at,
                "last_heartbeat_at": time.time(),
                "active_cards_count": len(brief_cards),
                "sources_count": len(source_docs),
            }, expected_run_id=run_id)

        agent = ProgramAgent()
        result = agent.generate_program(
            project_context=project_context,
            brief_cards=brief_cards,
            previous_program_items=previous_items,
            previous_program_version=previous_version_num,
            source_documents=source_docs,
            progress_cb=_prog_cb,
            cancel_check=lambda: _is_program_cancelled(project_id, run_id),
            deadline_ts=deadline_ts,
        )

        # Ownership & terminal-state guard before ANY database mutation
        cur_state = _read_raw_generation_status(project_id)
        if _is_program_cancelled(project_id, run_id) or (
            cur_state.get("run_id") and cur_state.get("run_id") != run_id
        ) or cur_state.get("status") in TERMINAL_PROGRAM_STATES:
            print(f"\n[REFLECT] ⏹ Program generation halted before saving items for project {project_id} (run={run_id}).\n")
            logger.info(f"Program generation halted before DB write for project {project_id} (run={run_id})")
            _set_generation_status(project_id, {
                "status": "cancelled",
                "run_id": run_id,
                "error": None,
                "ended_at": time.time(),
            }, expected_run_id=run_id)
            db.rollback()
            return

        if time.time() > deadline_ts:
            logger.warning(f"Program generation exceeded {PROGRAM_MAX_RUNTIME_SECONDS}s hard deadline for project {project_id} (run={run_id}); discarding late output.")
            _mark_program_cancelled(project_id, run_id)
            _set_generation_status(project_id, {
                "status": "timed_out",
                "run_id": run_id,
                "error": "Generation timed out after 20 minutes. Please click Generate Program to start fresh.",
                "ended_at": time.time(),
            }, expected_run_id=run_id)
            db.rollback()
            return

        # R19: Preserve architect-created rows & answered/dismissed/Cultural Context questions; only replace AI-generated working rows
        preserved_architect_items = (
            db.query(ProgramItem)
            .filter(ProgramItem.project_id == project_id, ProgramItem.created_by == "ARCHITECT")
            .all()
        )
        preserved_names = {(it.name or "").strip().lower() for it in preserved_architect_items}

        db.query(ProgramQuestion).filter(
            ProgramQuestion.project_id == project_id,
            ProgramQuestion.status == "OPEN",
            ~ProgramQuestion.question.like("[Cultural Context%"),
        ).delete(synchronize_session=False)
        db.query(ProgramItem).filter(
            ProgramItem.project_id == project_id,
            ProgramItem.created_by != "ARCHITECT",
        ).delete(synchronize_session=False)

        # Insert new AI-identified items (skipping duplicates of architect-preserved rows)
        item_name_to_id = {it.name: it.id for it in preserved_architect_items}
        code_idx = len(preserved_architect_items)
        for item_data in result["program_items"]:
            if (item_data["name"] or "").strip().lower() in preserved_names:
                continue
            code_idx += 1
            norm_item_name = (item_data["name"] or "").strip().lower()
            resolved_card_ids = item_data.get("source_brief_card_ids") or prev_brief_map.get(norm_item_name, [])
            item = ProgramItem(
                id=str(uuid.uuid4()),
                project_id=project_id,
                program_item_code=f"PRG-{code_idx:03d}",
                name=item_data["name"],
                type=item_data["type"],
                requirement=item_data.get("requirement"),
                function=item_data.get("function"),
                quantity=item_data.get("quantity"),
                capacity=item_data.get("capacity"),
                area=item_data.get("area"),
                unit=item_data.get("unit"),
                key_considerations=item_data.get("key_considerations") or [],
                notes=item_data.get("notes"),
                status=item_data["status"],
                source_brief_card_ids=resolved_card_ids,
                source_brief_version_id=None,
                created_by="AI",
            )
            db.add(item)
            item_name_to_id[item_data["name"]] = item.id

        db.flush()

        # Reconcile against existing open/answered/dismissed questions before inserting
        existing_q_texts = {
            (eq.question or "").strip().lower()
            for eq in db.query(ProgramQuestion).filter(ProgramQuestion.project_id == project_id).all()
        }
        ai_questions_list = list(result.get("ai_questions") or [])

        # Insert material Spatial Clarification / Ambiguous / Conflict / Pending Need questions
        for q_data in ai_questions_list:
            q_text = (q_data.get("question") or "").strip()
            if not q_text or q_text.lower() in existing_q_texts:
                continue
            existing_q_texts.add(q_text.lower())
            item_ref_name = q_data.get("program_item_reference")
            matched_item_id = None
            if item_ref_name:
                for name, iid in item_name_to_id.items():
                    if item_ref_name.lower() in name.lower() or name.lower() in item_ref_name.lower():
                        matched_item_id = iid
                        break

            q = ProgramQuestion(
                id=str(uuid.uuid4()),
                project_id=project_id,
                program_item_id=matched_item_id,
                question=q_text,
                reason=q_data.get("reason"),
                source_brief_card_ids=q_data.get("source_brief_card_ids") or [],
                status="OPEN",
            )
            db.add(q)

        _save_program_v4_metadata(db, project_id, user_id, result.get("v4_metadata") or {})
        db.commit()

        source_info_str = f"{len(brief_cards)} cards, {len(source_docs)} source docs"
        log_activity(
            db=db,
            user_id=user_id,
            event_type="program_generated",
            title="Program generated",
            description=f"Generated {len(result['program_items'])} program items from active project data ({source_info_str})",
            project_id=project_id,
        )

        coverage_audit = result.get("coverage_audit", {})
        _set_generation_status(project_id, {
            "status": "completed",
            "run_id": run_id,
            "error": None,
            "item_count": len(result["program_items"]),
            "question_count": len(result["ai_questions"]),
            "active_cards_count": len(brief_cards),
            "sources_count": len(source_docs),
            "coverage_audit": coverage_audit,
            "completed_at": time.time(),
            "ended_at": time.time(),
        }, expected_run_id=run_id)

        logger.info(
            f"Program generation complete for project {project_id} (run={run_id}): "
            f"{len(result['program_items'])} items, {len(result['ai_questions'])} questions."
        )

    except TimeoutError as te:
        logger.warning(f"Program generation timed out for project {project_id} (run={run_id}): {te}")
        _mark_program_cancelled(project_id, run_id)
        _set_generation_status(project_id, {
            "status": "timed_out",
            "run_id": run_id,
            "error": str(te) or "Generation timed out after 20 minutes. Please click Generate Program to start fresh.",
            "ended_at": time.time(),
        }, expected_run_id=run_id)
        db.rollback()
    except Exception as e:
        if _is_program_cancelled(project_id, run_id) or "cancelled by user" in str(e).lower():
            logger.info(f"Program generation cancelled cleanly for project {project_id} (run={run_id})")
            _set_generation_status(project_id, {
                "status": "cancelled",
                "run_id": run_id,
                "error": None,
                "ended_at": time.time(),
            }, expected_run_id=run_id)
            db.rollback()
        else:
            logger.error(f"Program generation failed for project {project_id} (run={run_id}): {e}", exc_info=True)
            _set_generation_status(project_id, {
                "status": "failed",
                "run_id": run_id,
                "error": _sanitize_program_error(e),
                "failed_at": time.time(),
                "ended_at": time.time(),
            }, expected_run_id=run_id)
            db.rollback()
    finally:
        _release_generation_lock(project_id, run_id=run_id)
        db.close()


@router.post("/api/projects/{project_id}/program/generate")
def generate_program(
    project_id: str,
    background_tasks: BackgroundTasks,
    body: dict = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Generate Program from current active project knowledge:
    - All remaining active Brief Cards (accepted and pending)
    - All uploaded source documents and raw extractions
    - Current project metadata
    Historical published Brief versions are never merged or independently loaded.
    If publish_existing=True is requested, current Program draft is published first.
    """
    _get_user_project(db, project_id, user.id)

    # 1. Clean up rejected cards permanently from active workspace
    cleaned_rejected_count = cleanup_rejected_cards(db, project_id, user.id)
    db.commit()

    # 2. Check for unpublished program draft if publish_existing requested
    publish_existing = bool((body or {}).get("publish_existing", False))
    published_prev_version_number = None
    if publish_existing:
        try:
            pub_res = _execute_publish_program(db, project_id, user.id)
            published_prev_version_number = pub_res.version_number
        except HTTPException:
            db.rollback()
            raise
        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"Failed to publish existing Program draft: {str(e)}")

    # Guard against concurrent duplicate generation runs with run_id ownership.
    # If the previous run is already cancelling or terminal, allow the new run to take over cleanly.
    run_id = str(uuid.uuid4())
    if not _acquire_generation_lock(project_id, run_id=run_id, ttl_seconds=PROGRAM_MAX_RUNTIME_SECONDS):
        cur_state = _read_raw_generation_status(project_id)
        cur_status = cur_state.get("status", "idle")
        if cur_status in ("cancelling", "idle") or cur_status in TERMINAL_PROGRAM_STATES:
            old_run_id = cur_state.get("run_id")
            if old_run_id:
                _mark_program_cancelled(project_id, old_run_id)
            _acquire_generation_lock(
                project_id,
                run_id=run_id,
                ttl_seconds=PROGRAM_MAX_RUNTIME_SECONDS,
                force=True,
            )
            logger.info(
                f"Program generation takeover for project {project_id}: "
                f"old_run={old_run_id} ({cur_status}) -> new_run={run_id}"
            )
        else:
            raise HTTPException(
                status_code=409,
                detail="Program generation is already in progress for this project. Please wait for the current run to finish."
            )

    # Clear legacy project-level cancellation flags before starting this new run_id
    r = _get_redis_client()
    if r:
        try:
            r.delete(f"reflect:cancelled:program:{project_id}")
            r.delete(f"reflect:cancelled:{project_id}")
        except Exception:
            pass

    # Check AI health
    from llm.qwen_health import check_qwen_health
    health = check_qwen_health()
    if not health.get("healthy"):
        _release_generation_lock(project_id, run_id=run_id)
        raise HTTPException(
            status_code=503,
            detail="AI services are temporarily unavailable. Please try again later."
        )

    # 3. Check available inputs (current active cards or sources)
    active_cards = db.query(Card).filter(
        Card.project_id == project_id,
        Card.status != "rejected"
    ).all()

    sources = db.query(Source).filter(Source.project_id == project_id).all()

    if not active_cards and not sources:
        _release_generation_lock(project_id, run_id=run_id)
        raise HTTPException(
            status_code=400,
            detail="No project information available for Program generation. Please upload documents or add Brief cards first."
        )

    # Get the latest published program version for iterative update context
    prev_prog_version = db.query(ProgramPublishedVersion).filter(
        ProgramPublishedVersion.project_id == project_id
    ).order_by(ProgramPublishedVersion.version_number.desc()).first()

    prev_prog_version_id = prev_prog_version.id if prev_prog_version else None

    logger.info(
        f"Starting program generation for project {project_id} (run={run_id}): "
        f"{len(active_cards)} active cards, {len(sources)} sources, "
        f"prev program: {'V' + str(prev_prog_version.version_number) if prev_prog_version else 'None'}"
    )

    now_ts = time.time()
    _set_generation_status(project_id, {
        "status": "queued",
        "run_id": run_id,
        "error": None,
        "active_cards_count": len(active_cards),
        "sources_count": len(sources),
        "step": f"Queued analysis for {len(active_cards)} active Brief cards and {len(sources)} source documents...",
        "started_at": now_ts,
        "last_heartbeat_at": now_ts,
    })

    background_tasks.add_task(
        _run_program_generation,
        project_id,
        user.id,
        prev_prog_version_id,
        run_id,
    )

    return {
        "status": "queued",
        "run_id": run_id,
        "message": f"Program generation started from {len(active_cards)} active Brief cards and {len(sources)} source documents.",
        "cleaned_rejected_cards": cleaned_rejected_count,
        "active_cards_count": len(active_cards),
        "sources_count": len(sources),
        "published_existing_version": published_prev_version_number,
        "previous_program_version": prev_prog_version.version_number if prev_prog_version else None,
    }


@router.post("/api/projects/{project_id}/program/status/reset")
def reset_program_generation_status(
    project_id: str,
    body: dict = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Cancel an active Program generation run (transitioning QUEUED -> CANCELLED or
    GENERATING -> CANCELLING) or dismiss a terminal status when dismiss=True.
    """
    _get_user_project(db, project_id, user.id)
    cur = _read_raw_generation_status(project_id)
    cur_status = cur.get("status", "idle")
    cur_run_id = cur.get("run_id")
    dismiss = bool((body or {}).get("dismiss", False))

    if cur_status in ACTIVE_PROGRAM_STATES:
        _mark_program_cancelled(project_id, cur_run_id)
        if cur_status == "queued":
            _set_generation_status(project_id, {
                "status": "cancelled",
                "run_id": cur_run_id,
                "error": None,
                "ended_at": time.time(),
            }, expected_run_id=cur_run_id)
            _release_generation_lock(project_id, run_id=cur_run_id)
            print(f"\n[REFLECT] ⏹ Cancelled queued Program Generation for project {project_id} (run={cur_run_id})\n")
            return {"status": "cancelled", "run_id": cur_run_id, "message": "Program generation cancelled."}

        _set_generation_status(project_id, {
            "status": "cancelling",
            "run_id": cur_run_id,
            "error": None,
            "step": "Stopping program generation...",
            "started_at": cur.get("started_at", time.time()),
            "last_heartbeat_at": cur.get("last_heartbeat_at", time.time()),
            "cancelling_at": cur.get("cancelling_at") or time.time(),
            "active_cards_count": cur.get("active_cards_count", 0),
            "sources_count": cur.get("sources_count", 0),
        }, expected_run_id=cur_run_id)
        print(f"\n[REFLECT] ⏹ Stop/Cancel Program Generation requested for project {project_id} (run={cur_run_id})\n")
        return {"status": "cancelling", "run_id": cur_run_id, "message": "Stopping program generation..."}

    if cur_status in TERMINAL_PROGRAM_STATES and not dismiss:
        return {
            "status": cur_status,
            "run_id": cur_run_id,
            "message": f"Generation is already in terminal state '{cur_status}'.",
        }

    _release_generation_lock(project_id)
    _set_generation_status(project_id, {"status": "idle"})
    return {"status": "idle", "message": "Program generation status reset successfully."}


# ── Brief Version Management ──────────────────────────────────────────────────

@router.get("/api/projects/{project_id}/brief/version-status")
def get_brief_version_status(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get the versioning status of the Brief workspace for a project.
    Indicates whether there are unpublished changes, current working card count,
    and latest published version info.
    """
    _get_user_project(db, project_id, user.id)
    has_changes, accepted_count, latest = _check_brief_unpublished_changes(db, project_id)
    total_active = db.query(Card).filter(
        Card.project_id == project_id,
        Card.status != "rejected"
    ).count()

    return {
        "mode": "working",
        "version": None,
        "status": "unpublished",
        "editable": True,
        "has_unpublished_changes": has_changes,
        "working_card_count": total_active,
        "accepted_card_count": accepted_count,
        "latest_published_version": latest.version_number if latest else None,
        "latest_published_version_id": latest.id if latest else None,
        "latest_published_card_count": latest.card_count if latest else None,
    }


@router.get("/api/projects/{project_id}/brief/published")
def list_published_brief_versions(
    project_id: str,
    limit: int = Query(5, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List published Brief versions (most recent first, default latest 5)."""
    _get_user_project(db, project_id, user.id)

    versions = db.query(BriefPublishedVersion).filter(
        BriefPublishedVersion.project_id == project_id
    ).order_by(BriefPublishedVersion.version_number.desc()).limit(limit).all()

    return [
        {
            "id": v.id,
            "project_id": v.project_id,
            "version_number": v.version_number,
            "card_count": v.card_count,
            "published_at": v.published_at.isoformat() if v.published_at else None,
        }
        for v in versions
    ]


@router.get("/api/projects/{project_id}/brief/published/{version_id}")
def get_published_brief_version(
    project_id: str,
    version_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get a specific published Brief version with its snapshot cards."""
    _get_user_project(db, project_id, user.id)

    v = db.query(BriefPublishedVersion).filter(
        BriefPublishedVersion.id == version_id,
        BriefPublishedVersion.project_id == project_id,
    ).first()
    if not v:
        raise HTTPException(status_code=404, detail="Published Brief version not found")

    cards = [sc.snapshot_data for sc in v.snapshot_cards if sc.snapshot_data]

    return {
        "id": v.id,
        "project_id": v.project_id,
        "mode": "published",
        "version": v.version_number,
        "version_number": v.version_number,
        "status": "published",
        "editable": False,
        "card_count": v.card_count,
        "published_at": v.published_at.isoformat() if v.published_at else None,
        "cards": cards,
    }


@router.post("/api/projects/{project_id}/brief/publish")
def publish_brief(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Publish the current working Brief as an immutable snapshot.

    Rules:
    - Backend determines the version number (no frontend input accepted).
    - Transaction-safe: uses SELECT FOR UPDATE to prevent duplicate versions.
    - Permanently cleans up all rejected cards from the active workspace.
    - Snapshots ONLY accepted cards at publish time.
    - Retains all remaining active cards (accepted and pending) in the active workspace.
    - Returns 409 if there are no changes since the last published version.
    """
    _get_user_project(db, project_id, user.id)

    # 1. Clean up rejected cards permanently from active workspace
    cleaned_rejected_count = cleanup_rejected_cards(db, project_id, user.id)

    # 2. Get all accepted cards (ONLY accepted cards go into the published snapshot)
    accepted_cards = db.query(Card).filter(
        Card.project_id == project_id,
        Card.status == "accepted",
    ).all()

    if len(accepted_cards) == 0:
        db.commit()  # Commit the cleanup of rejected cards if any occurred
        raise HTTPException(
            status_code=400,
            detail="No accepted Brief Cards to publish. Please accept at least one card in the Brief workspace first."
        )

    # 3. Check for unpublished changes against latest published version
    has_changes, accepted_count, latest_version = _check_brief_unpublished_changes(db, project_id)
    if not has_changes and latest_version:
        db.commit()
        raise HTTPException(
            status_code=409,
            detail=f"The current accepted Brief Cards are identical to published V{latest_version.version_number}. No new changes to publish."
        )

    # Ensure all accepted cards are marked is_unified
    for card in accepted_cards:
        if not card.is_unified:
            card.is_unified = True

    # 4. Determine next version number atomically
    latest_locked = db.query(BriefPublishedVersion).filter(
        BriefPublishedVersion.project_id == project_id
    ).with_for_update().order_by(BriefPublishedVersion.version_number.desc()).first()

    next_version_number = (latest_locked.version_number + 1) if latest_locked else 1

    # 5. Create the published version snapshot (transactional)
    try:
        brief_pub_version = BriefPublishedVersion(
            id=str(uuid.uuid4()),
            project_id=project_id,
            version_number=next_version_number,
            card_count=len(accepted_cards),
            published_at=utc_now(),
            published_by=user.id,
        )
        db.add(brief_pub_version)
        db.flush()

        # Snapshot ONLY accepted cards
        for card in accepted_cards:
            snapshot = {
                "id": card.id,
                "card_type": card.card_type,
                "title": card.title,
                "content": card.content,
                "evidence": card.evidence,
                "ai_suggestion": card.ai_suggestion,
                "section": card.section,
                "source_document": card.source_document,
                "source_id": card.source_id,
                "version": card.version,
                "status": card.status,
                "is_unified": card.is_unified,
                "created_by": card.created_by,
                "review_status": card.review_status,
                "created_at": card.created_at.isoformat() if card.created_at else None,
                "updated_at": card.updated_at.isoformat() if card.updated_at else None,
            }
            vc = BriefVersionCard(
                id=str(uuid.uuid4()),
                brief_version_id=brief_pub_version.id,
                card_id=card.id,
                snapshot_data=snapshot,
            )
            db.add(vc)

        db.commit()

        remaining_active_count = db.query(Card).filter(
            Card.project_id == project_id
        ).count()

        log_activity(
            db=db,
            user_id=user.id,
            event_type="brief_published",
            title=f"Brief V{next_version_number} published",
            description=f"Published {len(accepted_cards)} accepted Brief Cards as V{next_version_number} (retained {remaining_active_count} active cards)",
            project_id=project_id,
        )

        logger.info(
            f"Published Brief V{next_version_number} for project {project_id} "
            f"({len(accepted_cards)} accepted cards snapshotted, "
            f"{remaining_active_count} cards remaining active, "
            f"{cleaned_rejected_count} rejected cards cleaned)"
        )

        return {
            "id": brief_pub_version.id,
            "version_number": next_version_number,
            "card_count": len(accepted_cards),
            "cleaned_rejected_count": cleaned_rejected_count,
            "remaining_active_count": remaining_active_count,
            "published_at": brief_pub_version.published_at.isoformat(),
            "message": f"Brief V{next_version_number} published successfully.",
        }

    except Exception as e:
        db.rollback()
        logger.error(f"Failed to publish brief for project {project_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to publish Brief: {str(e)}")

    except Exception as e:
        db.rollback()
        logger.error(f"Failed to publish brief for project {project_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to publish Brief: {str(e)}")


# ── Program Version Management ────────────────────────────────────────────────

@router.get("/api/projects/{project_id}/program/published")
def list_published_program_versions(
    project_id: str,
    limit: int = Query(5, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List published Program versions (most recent first, default latest 5)."""
    _get_user_project(db, project_id, user.id)

    versions = db.query(ProgramPublishedVersion).filter(
        ProgramPublishedVersion.project_id == project_id
    ).order_by(ProgramPublishedVersion.version_number.desc()).limit(limit).all()

    return [
        {
            "id": v.id,
            "project_id": v.project_id,
            "version_number": v.version_number,
            "item_count": v.item_count,
            "source_brief_version_id": v.source_brief_version_id,
            "source_brief_version_number": v.source_brief_version.version_number if v.source_brief_version else None,
            "previous_program_version_id": v.previous_program_version_id,
            "published_at": v.published_at.isoformat() if v.published_at else None,
        }
        for v in versions
    ]


@router.get("/api/projects/{project_id}/program/published/{version_id}")
def get_published_program_version(
    project_id: str,
    version_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get a specific published Program version with its snapshot items."""
    _get_user_project(db, project_id, user.id)

    v = db.query(ProgramPublishedVersion).filter(
        ProgramPublishedVersion.id == version_id,
        ProgramPublishedVersion.project_id == project_id,
    ).first()
    if not v:
        raise HTTPException(status_code=404, detail="Published Program version not found")

    items = [si.snapshot_data for si in v.snapshot_items if si.snapshot_data]

    return {
        "id": v.id,
        "project_id": v.project_id,
        "mode": "published",
        "version": v.version_number,
        "version_number": v.version_number,
        "status": "published",
        "editable": False,
        "item_count": v.item_count,
        "source_brief_version_id": v.source_brief_version_id,
        "source_brief_version_number": v.source_brief_version.version_number if v.source_brief_version else None,
        "previous_program_version_id": v.previous_program_version_id,
        "published_at": v.published_at.isoformat() if v.published_at else None,
        "items": items,
        "questions": v.snapshot_questions or [],
    }


@router.post("/api/projects/{project_id}/program/publish")
def publish_program(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Publish the current working Program as an immutable snapshot.

    Rules:
    - Backend determines version number.
    - Snapshots all current working program items and questions.
    - Transaction-safe.
    """
    _get_user_project(db, project_id, user.id)
    try:
        prog_pub_version = _execute_publish_program(db, project_id, user.id)
        latest_brief = prog_pub_version.source_brief_version
        return {
            "id": prog_pub_version.id,
            "version_number": prog_pub_version.version_number,
            "item_count": prog_pub_version.item_count,
            "source_brief_version_number": latest_brief.version_number if latest_brief else None,
            "published_at": prog_pub_version.published_at.isoformat(),
            "message": f"Program V{prog_pub_version.version_number} published successfully.",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to publish program for project {project_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to publish Program: {str(e)}")


# ── Explicit Immutability Guards ──────────────────────────────────────────────

@router.api_route(
    "/api/projects/{project_id}/brief/published/{version_id}",
    methods=["PUT", "PATCH", "DELETE"],
)
@router.api_route(
    "/api/projects/{project_id}/brief/published/{version_id}/{path:path}",
    methods=["PUT", "PATCH", "DELETE", "POST"],
)
def reject_brief_published_mutation(
    project_id: str,
    version_id: str,
    path: str = "",
    user: User = Depends(get_current_user),
):
    """Explicitly reject any mutation attempts against published Brief versions with HTTP 409 Conflict."""
    raise HTTPException(
        status_code=409,
        detail="Published Brief versions are immutable."
    )


@router.api_route(
    "/api/projects/{project_id}/program/published/{version_id}",
    methods=["PUT", "PATCH", "DELETE"],
)
@router.api_route(
    "/api/projects/{project_id}/program/published/{version_id}/{path:path}",
    methods=["PUT", "PATCH", "DELETE", "POST"],
)
def reject_program_published_mutation(
    project_id: str,
    version_id: str,
    path: str = "",
    user: User = Depends(get_current_user),
):
    """Explicitly reject any mutation attempts against published Program versions with HTTP 409 Conflict."""
    raise HTTPException(
        status_code=409,
        detail="Published Program versions are immutable."
    )


