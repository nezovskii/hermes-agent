"""Durable task actions for gateway-native Kanban controls.

Telegram callback payloads carry only a task id and action. The durable mapping
back to a canonical task is the existing ``kanban_notify_subs`` row: it binds
the task to the originating chat, thread, user, and board database. No callback
state lives in the adapter process, so buttons survive gateway restarts.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

PRIORITY_ACTIONS = {"p0": 3, "p1": 2, "p2": 1, "p3": 0}
VALID_ACTIONS = frozenset({"complete", "start", "defer", "cancel", *PRIORITY_ACTIONS})


@dataclass(frozen=True)
class KanbanTaskActionResult:
    ok: bool
    message: str
    task_id: str
    board: Optional[str] = None
    title: str = ""
    status: str = ""
    priority: int = 0


def _candidate_boards(kb) -> list[dict[str, Any]]:
    """Return every active board, falling back to the current/default board."""
    try:
        boards = list(kb.list_boards(include_archived=False))
    except Exception:
        logger.debug("Could not enumerate Kanban boards for Telegram action", exc_info=True)
        boards = []
    if not boards:
        boards = [kb.read_board_metadata(kb.get_current_board())]
    return boards


def _find_bound_task(
    kb,
    *,
    task_id: str,
    chat_id: str,
    thread_id: Optional[str],
    user_id: str,
) -> tuple[Optional[sqlite3.Connection], Optional[Any], Optional[str], Optional[str]]:
    """Resolve exactly one Telegram subscription-bound task across boards.

    A task id alone is not authority. A match requires the persisted Telegram
    subscription to bind the same chat, topic, and (when present) user. More
    than one match fails closed instead of guessing a board.
    """
    matches: list[tuple[sqlite3.Connection, Any, str]] = []
    seen_paths: set[str] = set()
    wanted_chat = str(chat_id)
    wanted_thread = str(thread_id or "")
    wanted_user = str(user_id)

    def close_matches() -> None:
        for matched_conn, _task, _board in matches:
            matched_conn.close()

    try:
        for meta in _candidate_boards(kb):
            board = str(meta.get("slug") or kb.DEFAULT_BOARD)
            raw_path = meta.get("db_path")
            try:
                db_path = str(
                    Path(raw_path).expanduser().resolve()
                    if raw_path
                    else kb.kanban_db_path(board).resolve()
                )
            except Exception:
                db_path = f"slug:{board}"
            if db_path in seen_paths:
                continue
            seen_paths.add(db_path)

            try:
                conn = kb.connect(board=board)
            except Exception:
                logger.warning(
                    "Telegram task action could not open Kanban board %s",
                    board,
                    exc_info=True,
                )
                close_matches()
                return None, None, None, "board lookup failed"

            try:
                task = kb.get_task(conn, task_id)
                if task is None:
                    conn.close()
                    continue
                subscriptions = kb.list_notify_subs(conn, task_id)
                bound = False
                for sub in subscriptions:
                    bound_user = str(sub.get("user_id") or "")
                    if (
                        str(sub.get("platform") or "").lower() == "telegram"
                        and str(sub.get("chat_id") or "") == wanted_chat
                        and str(sub.get("thread_id") or "") == wanted_thread
                        and bool(bound_user)
                        and bound_user == wanted_user
                    ):
                        bound = True
                        break
                if bound:
                    matches.append((conn, task, board))
                else:
                    conn.close()
            except Exception:
                conn.close()
                logger.warning(
                    "Telegram task action could not inspect Kanban board %s",
                    board,
                    exc_info=True,
                )
                close_matches()
                return None, None, None, "board lookup failed"
    except Exception:
        close_matches()
        raise

    if len(matches) != 1:
        close_matches()
        detail = "ambiguous task mapping" if len(matches) > 1 else "stale or wrong chat/thread"
        return None, None, None, detail
    conn, task, board = matches[0]
    return conn, task, board, None


def _result_from_readback(
    *,
    ok: bool,
    message: str,
    task_id: str,
    board: Optional[str],
    current: Any,
) -> KanbanTaskActionResult:
    if current is None:
        return KanbanTaskActionResult(
            False,
            "Task was deleted before its state could be verified.",
            task_id,
            board=board,
        )
    return KanbanTaskActionResult(
        ok,
        message,
        task_id,
        board=board,
        title=current.title,
        status=current.status,
        priority=current.priority,
    )


def apply_telegram_kanban_action(
    *,
    task_id: str,
    action: str,
    chat_id: str,
    thread_id: Optional[str],
    user_id: str,
) -> KanbanTaskActionResult:
    """Mutate a subscription-bound task and return exact canonical readback."""
    from hermes_cli import kanban_db as kb

    if action not in VALID_ACTIONS:
        return KanbanTaskActionResult(False, "Invalid task action.", task_id)
    if not task_id or not chat_id or not user_id:
        return KanbanTaskActionResult(False, "Invalid task control context.", task_id)

    conn, task, board, error = _find_bound_task(
        kb,
        task_id=task_id,
        chat_id=chat_id,
        thread_id=thread_id,
        user_id=user_id,
    )
    if conn is None or task is None:
        message = (
            "Task lookup is temporarily unavailable."
            if error == "board lookup failed"
            else "This task control is stale or is not valid in this chat."
        )
        return KanbanTaskActionResult(False, message, task_id)

    try:
        status = task.status
        ok = False
        message = ""

        if action == "complete":
            if status == "done":
                ok, message = True, "Task is already completed."
            elif status in {"running", "ready", "blocked", "review"}:
                ok = kb.complete_task(
                    conn,
                    task_id,
                    summary="Completed by an authenticated Telegram task action.",
                    metadata={"source": "telegram-task-action"},
                )
                message = "Task completed." if ok else "Task could not be completed."
            else:
                message = f"Task cannot be completed from status {status!r}."
        elif action == "start":
            if status == "running":
                ok, message = True, "Task is already running."
            elif status == "ready":
                ok, message = True, "Task is already in the work queue."
            elif status in {"blocked", "scheduled"}:
                ok = kb.unblock_task(conn, task_id)
                message = "Task moved to the work queue." if ok else "Task could not be started."
            elif status == "todo":
                ok, detail = kb.promote_task(
                    conn,
                    task_id,
                    actor=f"telegram:{user_id}",
                    reason="Started from an authenticated Telegram task action.",
                )
                message = "Task moved to the work queue." if ok else (detail or "Task could not be started.")
            elif status == "triage":
                message = "Task needs specification before it can start."
            else:
                message = f"Task cannot be started from status {status!r}."
        elif action == "defer":
            if status == "scheduled":
                ok, message = True, "Task is already deferred."
            elif status in {"todo", "ready", "running", "blocked"}:
                ok = kb.schedule_task(
                    conn,
                    task_id,
                    reason="Deferred by an authenticated Telegram task action.",
                )
                message = "Task deferred." if ok else "Task could not be deferred."
            else:
                message = f"Task cannot be deferred from status {status!r}."
        elif action == "cancel":
            if status == "archived":
                ok, message = True, "Task is already cancelled."
            elif status == "done":
                message = "A completed task cannot be cancelled."
            else:
                ok = kb.archive_task(conn, task_id)
                message = "Task cancelled." if ok else "Task could not be cancelled."
        else:
            priority = PRIORITY_ACTIONS[action]
            if status in {"done", "archived"}:
                message = "A finished task cannot be reprioritized."
            else:
                ok = kb.reprioritize_task(conn, task_id, priority, board=board)
                message = f"Priority set to {action.upper()}." if ok else "Priority could not be changed."

        current = kb.get_task(conn, task_id)
        if ok and action == "start" and current is not None:
            if current.status == "todo":
                message = "Task is waiting on parent dependencies."
            elif current.status == "ready":
                message = "Task is in the work queue."
            elif current.status == "running":
                message = "Task is running."
            elif current.status == "review":
                message = "Task returned to review."
        return _result_from_readback(
            ok=ok,
            message=message,
            task_id=task_id,
            board=board,
            current=current,
        )
    except Exception:
        logger.warning(
            "Telegram task action failed for %s action=%s board=%s",
            task_id,
            action,
            board,
            exc_info=True,
        )
        try:
            current = kb.get_task(conn, task_id)
        except Exception:
            current = None
        return _result_from_readback(
            ok=False,
            message="Task action failed; canonical state was not acknowledged as changed.",
            task_id=task_id,
            board=board,
            current=current,
        )
    finally:
        conn.close()
