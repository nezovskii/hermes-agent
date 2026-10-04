"""Telegram durable Kanban task-action buttons and canonical mutations."""

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_repo = str(Path(__file__).resolve().parents[2])
if _repo not in sys.path:
    sys.path.insert(0, _repo)


def _ensure_telegram_mock():
    if "telegram" in sys.modules and hasattr(sys.modules["telegram"], "__file__"):
        return
    mod = MagicMock()
    mod.ext.ContextTypes.DEFAULT_TYPE = type(None)
    mod.constants.ParseMode.MARKDOWN = "Markdown"
    mod.constants.ParseMode.MARKDOWN_V2 = "MarkdownV2"
    mod.constants.ParseMode.HTML = "HTML"
    mod.constants.ChatType.PRIVATE = "private"
    mod.constants.ChatType.GROUP = "group"
    mod.constants.ChatType.SUPERGROUP = "supergroup"
    mod.constants.ChatType.CHANNEL = "channel"
    mod.error.NetworkError = type("NetworkError", (OSError,), {})
    mod.error.TimedOut = type("TimedOut", (OSError,), {})
    mod.error.BadRequest = type("BadRequest", (Exception,), {})
    for name in ("telegram", "telegram.ext", "telegram.constants", "telegram.request"):
        sys.modules.setdefault(name, mod)
    sys.modules.setdefault("telegram.error", mod.error)


_ensure_telegram_mock()

from gateway.config import PlatformConfig
from gateway.kanban_task_actions import (
    KanbanTaskActionResult,
    apply_telegram_kanban_action,
)
from hermes_cli import kanban_db as kb
from plugins.platforms.telegram.adapter import TelegramAdapter


def _make_adapter():
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._bot = AsyncMock()
    adapter._app = MagicMock()
    return adapter


def _task_with_subscription(tmp_path, monkeypatch, *, status="ready"):
    db_path = tmp_path / "actions.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kb.connect()
    try:
        task_id = kb.create_task(conn, title="Verify task buttons", assignee="worker")
        if status == "blocked":
            assert kb.block_task(conn, task_id, reason="needs input")
        kb.add_notify_sub(
            conn,
            task_id=task_id,
            platform="telegram",
            chat_id="12345",
            thread_id="6",
            user_id="42",
        )
        return task_id
    finally:
        conn.close()


def _apply(task_id, action, **overrides):
    args = {
        "task_id": task_id,
        "action": action,
        "chat_id": "12345",
        "thread_id": "6",
        "user_id": "42",
    }
    args.update(overrides)
    return apply_telegram_kanban_action(**args)


def test_priority_action_is_bound_read_back_and_idempotent(tmp_path, monkeypatch):
    task_id = _task_with_subscription(tmp_path, monkeypatch)

    first = _apply(task_id, "p0")
    second = _apply(task_id, "p0")

    assert first.ok and second.ok
    assert first.priority == second.priority == 3
    conn = kb.connect()
    try:
        events = conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? AND kind = 'reprioritized'",
            (task_id,),
        ).fetchall()
        assert len(events) == 1
    finally:
        conn.close()


def test_action_survives_module_reload_without_process_state(tmp_path, monkeypatch):
    task_id = _task_with_subscription(tmp_path, monkeypatch)
    import gateway.kanban_task_actions as actions

    reloaded = importlib.reload(actions)
    result = reloaded.apply_telegram_kanban_action(
        task_id=task_id,
        action="p1",
        chat_id="12345",
        thread_id="6",
        user_id="42",
    )

    assert result.ok
    assert result.task_id == task_id
    assert result.priority == 2


def test_action_fails_closed_for_wrong_user_chat_or_thread(tmp_path, monkeypatch):
    task_id = _task_with_subscription(tmp_path, monkeypatch)

    wrong_user = _apply(task_id, "complete", user_id="99")
    wrong_chat = _apply(task_id, "complete", chat_id="99999")
    wrong_thread = _apply(task_id, "complete", thread_id="7")

    assert not wrong_user.ok
    assert not wrong_chat.ok
    assert not wrong_thread.ok
    conn = kb.connect()
    try:
        assert kb.get_task(conn, task_id).status == "ready"
    finally:
        conn.close()


def test_deleted_task_button_is_stale_and_cannot_mutate(tmp_path, monkeypatch):
    task_id = _task_with_subscription(tmp_path, monkeypatch)
    conn = kb.connect()
    try:
        assert kb.delete_task(conn, task_id)
    finally:
        conn.close()

    result = _apply(task_id, "p0")

    assert not result.ok
    assert "stale" in result.message.lower()


def test_ownerless_legacy_subscription_cannot_authorize_action(tmp_path, monkeypatch):
    db_path = tmp_path / "ownerless.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kb.connect()
    try:
        task_id = kb.create_task(conn, title="legacy task", assignee="worker")
        kb.add_notify_sub(
            conn,
            task_id=task_id,
            platform="telegram",
            chat_id="12345",
            thread_id="6",
        )
    finally:
        conn.close()

    result = _apply(task_id, "complete")

    assert not result.ok
    conn = kb.connect()
    try:
        task = kb.get_task(conn, task_id)
        assert task is not None
        assert task.status == "ready"
    finally:
        conn.close()


def test_ambiguous_cross_board_mapping_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    kb._INITIALIZED_PATHS.clear()
    kb.init_db(board="default")
    kb.create_board("second")
    duplicate_id = "t_deadbeef"

    for board in ("default", "second"):
        conn = kb.connect(board=board)
        try:
            original = kb.create_task(conn, title=f"duplicate on {board}", assignee="worker")
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET id = ? WHERE id = ?", (duplicate_id, original))
            kb.add_notify_sub(
                conn,
                task_id=duplicate_id,
                platform="telegram",
                chat_id="12345",
                thread_id="6",
                user_id="42",
            )
        finally:
            conn.close()

    result = _apply(duplicate_id, "p0")

    assert not result.ok
    for board in ("default", "second"):
        conn = kb.connect(board=board)
        try:
            assert kb.get_task(conn, duplicate_id).priority == 0
        finally:
            conn.close()


def test_defer_start_cancel_are_canonical_and_idempotent(tmp_path, monkeypatch):
    task_id = _task_with_subscription(tmp_path, monkeypatch)

    deferred = _apply(task_id, "defer")
    deferred_again = _apply(task_id, "defer")
    started = _apply(task_id, "start")
    started_again = _apply(task_id, "start")
    cancelled = _apply(task_id, "cancel")
    cancelled_again = _apply(task_id, "cancel")

    assert deferred.ok and deferred.status == "scheduled"
    assert deferred_again.ok and deferred_again.status == "scheduled"
    assert started.ok and started.status == "ready"
    assert started_again.ok and started_again.status == "ready"
    assert cancelled.ok and cancelled.status == "archived"
    assert cancelled_again.ok and cancelled_again.status == "archived"


def test_complete_reads_back_done_and_repeat_is_safe(tmp_path, monkeypatch):
    task_id = _task_with_subscription(tmp_path, monkeypatch, status="blocked")

    first = _apply(task_id, "complete")
    second = _apply(task_id, "complete")

    assert first.ok and first.status == "done"
    assert second.ok and second.status == "done"
    assert "already" in second.message.lower()


@pytest.mark.asyncio
async def test_send_task_actions_emits_explicit_keyboard_in_bound_thread():
    adapter = _make_adapter()
    adapter._bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=77))

    with patch(
        "plugins.platforms.telegram.adapter.InlineKeyboardButton",
        side_effect=lambda text, callback_data: SimpleNamespace(
            text=text, callback_data=callback_data
        ),
    ), patch(
        "plugins.platforms.telegram.adapter.InlineKeyboardMarkup",
        side_effect=lambda rows: SimpleNamespace(inline_keyboard=rows),
    ):
        result = await adapter.send_kanban_task_actions(
            "12345",
            "canonical task",
            task_id="t_deadbeef",
            board="personal-os",
            title="Canonical task",
            status="blocked",
            priority=1,
            metadata={"thread_id": "6"},
        )

    assert result.success
    kwargs = adapter._bot.send_message.call_args.kwargs
    assert kwargs["message_thread_id"] == 6
    flattened = [button for row in kwargs["reply_markup"].inline_keyboard for button in row]
    assert {button.callback_data for button in flattened} == {
        "kt:complete:t_deadbeef",
        "kt:start:t_deadbeef",
        "kt:defer:t_deadbeef",
        "kt:cancel:t_deadbeef",
        "kt:p0:t_deadbeef",
        "kt:p1:t_deadbeef",
        "kt:p2:t_deadbeef",
        "kt:p3:t_deadbeef",
    }
    assert max(len(button.callback_data.encode()) for button in flattened) <= 64


@pytest.mark.asyncio
async def test_callback_authenticates_then_edits_from_readback():
    adapter = _make_adapter()
    query = AsyncMock()
    query.data = "kt:p0:t_deadbeef"
    query.message = MagicMock()
    query.message.chat_id = 12345
    query.message.chat.type = "supergroup"
    query.message.message_thread_id = 6
    query.from_user = MagicMock(id=42, first_name="K")
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    update = MagicMock(callback_query=query)
    readback = KanbanTaskActionResult(
        True,
        "Priority set to P0.",
        "t_deadbeef",
        board="personal-os",
        title="Canonical task",
        status="ready",
        priority=3,
    )

    with patch.object(adapter, "_is_callback_user_authorized", return_value=True), patch(
        "gateway.kanban_task_actions.apply_telegram_kanban_action",
        return_value=readback,
    ) as apply:
        await adapter._handle_callback_query(update, MagicMock())

    apply.assert_called_once_with(
        task_id="t_deadbeef",
        action="p0",
        chat_id="12345",
        thread_id="6",
        user_id="42",
    )
    assert "ready" in query.edit_message_text.call_args.kwargs["text"]
    assert query.edit_message_text.call_args.kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_callback_rejects_unauthorized_without_touching_backend():
    adapter = _make_adapter()
    query = AsyncMock()
    query.data = "kt:complete:t_deadbeef"
    query.message = MagicMock(chat_id=12345)
    query.message.chat.type = "private"
    query.message.message_thread_id = None
    query.from_user = MagicMock(id=99, first_name="Mallory")
    update = MagicMock(callback_query=query)

    with patch.object(adapter, "_is_callback_user_authorized", return_value=False), patch(
        "gateway.kanban_task_actions.apply_telegram_kanban_action"
    ) as apply:
        await adapter._handle_callback_query(update, MagicMock())

    apply.assert_not_called()
    assert "not authorized" in query.answer.call_args.kwargs["text"].lower()
    query.edit_message_text.assert_not_called()


@pytest.mark.asyncio
async def test_malformed_callback_fails_before_auth_or_backend():
    adapter = _make_adapter()
    query = AsyncMock()
    query.data = "kt:explode:not-a-task"
    query.message = MagicMock(chat_id=12345)
    query.from_user = MagicMock(id=42, first_name="K")
    update = MagicMock(callback_query=query)

    with patch.object(adapter, "_is_callback_user_authorized") as auth, patch(
        "gateway.kanban_task_actions.apply_telegram_kanban_action"
    ) as apply:
        await adapter._handle_callback_query(update, MagicMock())

    auth.assert_not_called()
    apply.assert_not_called()
    assert "invalid" in query.answer.call_args.kwargs["text"].lower()
