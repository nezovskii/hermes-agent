"""Kanban notifier routes non-final Telegram tasks through native controls."""

import asyncio

from gateway.config import Platform
from gateway.platforms.base import SendResult
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb


class TaskActionRecordingAdapter:
    def __init__(self):
        self.sent = []
        self.task_cards = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text, "metadata": metadata or {}})
        return SendResult(success=True, message_id="plain")

    async def send_kanban_task_actions(self, chat_id, text, **kwargs):
        self.task_cards.append({"chat_id": chat_id, "text": text, **kwargs})
        return SendResult(success=True, message_id="card")


async def _run_one_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _make_runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


def test_nonfinal_telegram_notification_uses_task_action_surface(tmp_path, monkeypatch):
    db_path = tmp_path / "task-actions.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kb.connect()
    try:
        task_id = kb.create_task(
            conn, title="button task", assignee="worker", priority=2
        )
        kb.add_notify_sub(
            conn,
            task_id=task_id,
            platform="telegram",
            chat_id="chat-1",
            thread_id="6",
            user_id="42",
        )
        assert kb.block_task(conn, task_id, reason="choose next step")
    finally:
        conn.close()

    adapter = TaskActionRecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_tick(monkeypatch, runner))

    assert adapter.sent == []
    assert len(adapter.task_cards) == 1
    card = adapter.task_cards[0]
    assert card["task_id"] == task_id
    assert card["title"] == "button task"
    assert card["status"] == "blocked"
    assert card["priority"] == 2
    assert card["metadata"]["thread_id"] == "6"


def test_completed_telegram_notification_has_no_live_controls(tmp_path, monkeypatch):
    db_path = tmp_path / "completed-task-actions.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kb.connect()
    try:
        task_id = kb.create_task(conn, title="finished task", assignee="worker")
        kb.add_notify_sub(
            conn,
            task_id=task_id,
            platform="telegram",
            chat_id="chat-1",
            thread_id="6",
            user_id="42",
        )
        assert kb.complete_task(conn, task_id, summary="verified")
    finally:
        conn.close()

    adapter = TaskActionRecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_tick(monkeypatch, runner))

    assert adapter.task_cards == []
    assert len(adapter.sent) == 1
    assert task_id in adapter.sent[0]["text"]


def test_ownerless_legacy_subscription_gets_plain_notification(tmp_path, monkeypatch):
    db_path = tmp_path / "ownerless-task-actions.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kb.connect()
    try:
        task_id = kb.create_task(conn, title="legacy task", assignee="worker")
        kb.add_notify_sub(
            conn,
            task_id=task_id,
            platform="telegram",
            chat_id="chat-1",
            thread_id="6",
        )
        assert kb.block_task(conn, task_id, reason="needs an owner")
    finally:
        conn.close()

    adapter = TaskActionRecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_tick(monkeypatch, runner))

    assert adapter.task_cards == []
    assert len(adapter.sent) == 1
    assert task_id in adapter.sent[0]["text"]
