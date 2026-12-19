"""LOCAL PATCH (Augustus): with ``gateway.owner_only_system_notices`` a member chat gets the model's words
only. What Hermes writes itself goes to the owner chat, or only to the log. Off unless the profile sets it."""

import asyncio
import contextlib
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import gateway
from agent.chat_completion_helpers import _EMPTY_SUMMARY_RESPONSE
from agent.conversation_loop import _HANDOFF_SKIP_FINAL_RESPONSE
from agent.i18n import _load_catalog, t
from agent.repetition_guard import REPETITION_LOOP_INTERRUPTED
from agent.turn_context import PRE_LLM_BLOCK_EXIT_REASON
from agent.turn_facade_lease import STOPPED_BEFORE_START
from agent.turn_failure_copy import (AUTOMATION_INTERRUPTED_NOTICE, FAILED_TURN_NOTICE,
                                     LOST_CHAT_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE, site_copy)
from agent.turn_finalizer import HELD_TRANSFORM_FAILED_REPLY
from agent.turn_retry_receipt import _CAUSE_LABELS, EXHAUSTED, REPAIRED, STOPPED, describe
from gateway import owner_only_notices as notices
from gateway.bot_peer_notices import automatic_notices_allowed
from gateway.platforms.base import BasePlatformAdapter, Platform, PlatformConfig, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from hermes_cli.config_backend import ConfigBackendUnavailable
from tests.gateway.test_shared_busy_receive_loop import _statuses, _wait_for

OWNER = "owner-chat"
SECTION = {"enabled": True, "owner_chat_id": OWNER, "owner_ids": ["u-owner"]}
ENABLED = {"gateway": {"owner_only_system_notices": SECTION}}
MODEL_REPLY = "⚠️ Heads up: the meeting moved to 3pm."  # the model may start a reply like a notice
RETRY_NOTICE = "⚠️ The model didn't answer after 3 attempts. Wait a minute and send /retry, or switch models with /model."
FAILED = {"final_response": RETRY_NOTICE, "failed": True}
ANSWERED = "text_response(finish_reason=stop)"  # ``turn_exit_reason`` of an answer that the model finished


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="test"), Platform.TELEGRAM)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((str(chat_id), content, reply_to))
        return SendResult(success=True, message_id="m1")

    async def get_chat_info(self, chat_id):
        return {"id": chat_id, "type": "group"}


@pytest.fixture
def config(monkeypatch):
    holder = {"cfg": {}, "error": None}

    def load(*_a, **_k):
        if holder["error"] is not None:
            raise holder["error"]
        return holder["cfg"]
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", load)
    monkeypatch.setitem(notices._last, "policy", notices._OFF)
    return holder


@pytest.fixture
def enabled(config):
    config["cfg"] = ENABLED


def _source(chat_id="team-chat", chat_type="group", user_id="u-member", **kwargs):
    return SessionSource(platform=kwargs.pop("platform", Platform.TELEGRAM), chat_id=chat_id, chat_type=chat_type,
                         user_id=user_id, user_name="Member", **kwargs)


def _event(verdict=None, source=None, **kwargs):
    return MessageEvent(text="hi", message_id="in-1", source=source or _source(), _runtime_notice=verdict,
                        **{"message_type": MessageType.TEXT, **kwargs})


def _deliver(text, verdict=None, **source):
    adapter = _Adapter()
    result, sender = asyncio.run(adapter.send_final_ledgered(
        _event(verdict, _source(**source)), "k", text, {}, reply_to="in-1"))
    assert result.success and sender is adapter
    return adapter.sent


def _to_owner(text, who="Member in team-chat"):
    return [(OWNER, f"[Augustus → {who}] {text}", None)]


# ---- off by default ---------------------------------------------------------------------------------

@pytest.mark.parametrize("cfg", [{}, None, {"gateway": None}, *(
    {"gateway": {"owner_only_system_notices": section}}
    for section in ({"enabled": False, "owner_chat_id": OWNER}, {"enabled": True}, "yes", None))])
def test_without_a_complete_section_nothing_changes(config, cfg):
    config["cfg"] = cfg
    assert _deliver(FAILED_TURN_NOTICE) == [("team-chat", FAILED_TURN_NOTICE, "in-1")]
    assert automatic_notices_allowed(_source())


@pytest.mark.parametrize("error", [RuntimeError, ConfigBackendUnavailable])  # the second is a SystemExit
def test_a_config_that_cannot_be_read_keeps_the_last_policy(config, error):
    unreadable = error("config unreadable")
    for cfg, failure, owner in ((None, unreadable, None),  # never read: delivery unchanged
                                (ENABLED, None, OWNER), (None, unreadable, OWNER),
                                ({}, None, None), (None, unreadable, None)):
        config.update(cfg=cfg, error=failure)
        assert notices.notice_owner(_event(), FAILED_TURN_NOTICE) == owner
        assert notices.route(_source(), "x")[0] == (owner or "team-chat")  # the send reads the policy again


def test_the_section_is_read_from_the_profile_config_file(tmp_path, monkeypatch):
    monkeypatch.setitem(notices._last, "policy", notices._OFF)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"gateway:\n  owner_only_system_notices:\n    enabled: true\n    owner_chat_id: {OWNER}\n    owner_ids: [u-owner]\n")
    assert notices.owner_chat_for(_source()) == OWNER


# ---- who is a member --------------------------------------------------------------------------------

@pytest.mark.parametrize("source, hidden", [
    (_source(), True),
    (_source(chat_id="u-member", chat_type="dm"), True),
    (_source(user_id="u-owner"), True),  # the other members of a shared group read it too
    (_source(chat_id=OWNER), False),
    (_source(chat_id=OWNER, user_id="u-owner", chat_type="dm"), False),
    (_source(chat_id="other-name", user_id="u-owner", chat_type="dm"), False),
    (_source(platform=Platform.API_SERVER), False),
    (_source(platform=Platform.LOCAL), False),
    (None, False),
], ids=["group", "member dm", "owner in a group", "owner chat", "owner dm", "owner dm by user id", "api", "local", "none"])
def test_who_reads_a_notice(enabled, source, hidden):
    assert notices.owner_chat_for(source) == (OWNER if hidden else None)
    assert automatic_notices_allowed(source) is not hidden


def test_every_notice_gate_is_known():
    """Upstream asks ``automatic_notices_allowed`` before each automatic notice. A new or moved site needs a
    decision here: hidden from members (keep it), or built for the owner (``is_bot_peer`` and a route)."""
    root, found = Path(gateway.__file__).parent, {}
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        counts = tuple(len(re.findall(rf"(?<!def )\b{name}\(", text)) for name in ("automatic_notices_allowed", "is_bot_peer"))
        if any(counts) and path.name != "bot_peer_notices.py":
            found[path.relative_to(root).as_posix()] = counts
    assert found == {  # file: (hidden from members, only from bots)
        "run_background.py": (0, 1), "run_busy.py": (2, 0), "run_inbound.py": (1, 1),
        "run_inbound_native_media.py": (1, 0), "run_notifications.py": (0, 1), "run_turn.py": (2, 2),
        "run_turn_hygiene.py": (0, 1), "run_turn_persistence.py": (2, 4), "run_turn_prepare.py": (1, 0),
        "run_turn_progress.py": (2, 0), "run_turn_runner.py": (0, 1), "run_turn_runner_approval_settle.py": (1, 0),
        "run_turn_runner_approval_transport.py": (1, 0), "run_turn_runner_clarify_delivery.py": (0, 1),
        "run_turn_setup_guard.py": (1, 1)}


# ---- the final reply --------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE, AUTOMATION_INTERRUPTED_NOTICE, f"⚠️ {LOST_CHAT_TURN_NOTICE}",
    RETRY_NOTICE, "⏸️ This conversation is paused: a previous turn did not finish when Hermes restarted.",
    "⏳ Hermes is restarting — your message is saved and will be answered when it is back.",
    "Operation interrupted: waiting for model response (4.2s elapsed).", STOPPED_BEFORE_START,
    "The admitted turn failed.", "Worker execution is unknown.", t("gateway.notify.turn_error"),
    t("gateway.busy.another_turn_running"), t("gateway.busy.compressing_history"),
    t("gateway.shared.session_db_unavailable"),
    t("gateway.unknown_command", command="ciao"), t("gateway.proxy.no_response"),
    t("gateway.unauthorized.admin_only", command="stop", suffix="You can run: /help, /whoami")])
def test_a_text_no_turn_judged_goes_to_the_owner_when_it_reads_like_a_notice(enabled, text):
    assert _deliver(text) == _to_owner(text)
    assert _deliver(text, chat_id=OWNER) == [(OWNER, text, "in-1")]


def test_a_notice_names_the_person_and_the_shared_chat(enabled):
    for source, who in ((_source(chat_name="Video"), "Member in Video"), (_source(), "Member in team-chat"),
                        (_source(chat_id="dm-1", chat_type="dm", chat_name="Member"), "Member")):
        assert notices.route(source, "x")[:2] == (OWNER, f"[Augustus → {who}] x")


def test_the_chat_goes_on_before_the_owner_has_the_notice(enabled):
    """The session authority holds the chat's queue until the adapter releases the turn."""
    adapter, event, steps = _Adapter(), _event(True), []
    event._gateway_marker_released = SimpleNamespace(set=lambda: steps.append("released"))
    adapter._send_with_retry = AsyncMock(side_effect=lambda **_k: steps.append("sent") or SendResult(success=True))
    asyncio.run(adapter.send_final_ledgered(event, "k", RETRY_NOTICE, {}, reply_to=None))
    assert steps == ["released", "sent"]


def test_a_command_reply_during_a_running_turn_has_the_same_gate(enabled):
    adapter = _Adapter()
    for text, sent in ((t("gateway.unknown_command", command="ciao"), None), ("📖 Commands", "team-chat")):
        adapter.sent.clear()
        adapter._message_handler = AsyncMock(return_value=text)
        asyncio.run(adapter._dispatch_inline_reply(_event()))
        assert [(chat, body) for chat, body, _ in adapter.sent] == (
            [(sent, text)] if sent else [(OWNER, f"[Augustus → Member in team-chat] {text}")])


@pytest.mark.parametrize("command, chat", [
    ("/status", OWNER), ("/context", OWNER), ("/subgoal x", OWNER), ("/ciao", OWNER), ("/Help", "team-chat"),
    ("/whoami", "team-chat"), ("/tmp/a.txt", "team-chat"), ("status", "team-chat")])
def test_what_hermes_answers_to_a_command_is_for_the_owner(enabled, command, chat):
    """During a running turn ``/status``, ``/context`` and a renamed command are answered before the access check."""
    text, adapter = "Plain words of an answer.", _Adapter()
    adapter._message_handler = AsyncMock(return_value=text)
    for verdict in (None, False):  # False: the command started a turn, and the model answered
        event = _event(verdict)
        event.text = command
        adapter.sent.clear()
        asyncio.run(adapter._dispatch_inline_reply(event))
        asyncio.run(adapter.send_final_ledgered(event, "k", text, {}, reply_to=None))
        assert [sent for sent, _body, _reply_to in adapter.sent] == [chat if verdict is None else "team-chat"] * 2


def test_a_member_chat_gets_no_streamed_preview(enabled):
    from gateway.config import StreamingConfig
    from gateway.run_config_loaders import streaming_config_for_source
    runner = SimpleNamespace(config=SimpleNamespace(streaming=StreamingConfig(enabled=True)))
    assert [streaming_config_for_source(runner, source).globally_enabled
            for source in (_source(), _source(chat_id=OWNER))] == [False, True]


def test_the_finished_turn_decides_not_the_words(enabled):
    assert _deliver(MODEL_REPLY, False) == [("team-chat", MODEL_REPLY, "in-1")]
    assert _deliver("Plain words of a failed turn.", True) == _to_owner("Plain words of a failed turn.")
    assert _deliver("Here is the summary you asked for.") == [("team-chat", "Here is the summary you asked for.", "in-1")]


def test_a_failed_send_to_the_owner_does_not_raise_and_names_no_message(enabled):
    adapter = _Adapter()
    adapter._send_with_retry = AsyncMock(side_effect=RuntimeError("network down"))
    result = asyncio.run(notices.send_to_owner(adapter, _source(), RETRY_NOTICE))
    assert (result.success, result.message_id) == (False, None)
    assert asyncio.run(notices.send_to_owner(_Adapter(), _source(), RETRY_NOTICE)).message_id is None


def test_every_failure_line_of_the_catalogue_is_failure_copy(enabled):
    lines = [t(key) for key in _load_catalog("en") if key.startswith("gateway.errors.")]
    whole = [line for line in lines if line.startswith(notices._SIGNS)]
    assert len(whole) > 15
    assert [line for line in whole if not notices.is_failure_copy(line)] == []
    assert not any(map(notices.is_failure_copy, (MODEL_REPLY, "", None, "⚠️", "Processing completed.",
                                                 "The connection to the studio works again.",
                                                 f"Hermes wrote: {LOST_CHAT_TURN_NOTICE} It means the turn was lost.")))


@pytest.mark.parametrize("text", [_EMPTY_SUMMARY_RESPONSE, _HANDOFF_SKIP_FINAL_RESPONSE, REPETITION_LOOP_INTERRUPTED, *(
    site_copy(code, detail="KeyError", limit=60, model="m", label="p")
    for code in ("local_processing_error", "loop_error", "max_iterations_no_summary", "truncated"))])
def test_an_outcome_of_the_agent_loop_is_failure_copy_also_without_a_failed_mark(enabled, text):
    assert notices.is_runtime_reply({"final_response": text, "failed": False, "completed": False}, text)
    assert notices.is_runtime_reply({"final_response": "An answer.", "turn_exit_reason": ANSWERED}, text)  # replaced later
    assert notices.is_runtime_reply({"final_response": text}, t("gateway.reasoning.block", reasoning="Hm.", response=text))


@pytest.mark.parametrize("result, runtime", [
    (FAILED, True), ({"final_response": "x", "partial": True}, True), ({"final_response": "(empty)"}, True),
    ({"final_response": "x", "compression_exhausted": True}, True), ({"final_response": FAILED_TURN_NOTICE}, True),
    ({"final_response": "I stopped retrying because ...", "turn_exit_reason": "guardrail_halt"}, True),
    ({"final_response": "Blocked by a hook.", "turn_exit_reason": PRE_LLM_BLOCK_EXIT_REASON}, True),
    ({"final_response": HELD_TRANSFORM_FAILED_REPLY, "turn_exit_reason": ANSWERED}, True),
    ({"final_response": "Stopped before this turn started.", "interrupted": True, "api_calls": 0}, True),
    ({"final_response": MODEL_REPLY, "interrupted": True, "api_calls": 2}, False),
    ({"final_response": f"The log ends with:\n\n{FAILED_TURN_NOTICE}", "turn_exit_reason": ANSWERED}, False),
    ({"final_response": MODEL_REPLY}, False), (None, False)])
def test_the_verdict_on_a_finished_turn(enabled, result, runtime):
    event, text = _event(), (result or {}).get("final_response") or "Done."
    assert notices.settle_reply(event, event.source, result, text) == text
    assert event._runtime_notice is runtime


def test_the_explanation_of_a_silent_turn_is_cut_from_a_member_reply_only(enabled):
    text = "Done.\n\n" + t("explainer.no_reply_prefix") + " the model stopped early."
    event, own = _event(), _event(source=_source(chat_id=OWNER))
    assert notices.settle_reply(event, event.source, {"final_response": text}, text) == "Done."
    assert notices.settle_reply(own, own.source, {"final_response": text}, text) == text
    assert own._runtime_notice is None
    finished = {"final_response": text, "turn_exit_reason": ANSWERED}
    assert notices.settle_reply(event, event.source, finished, text) == text  # the model's own paragraph


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    {"final_response": "", "interrupted": True, "api_calls": 0, "messages": []},
    {"final_response": "(empty)", "model": "m", "api_calls": 2, "messages": []},
    {"final_response": "", "failed": True, "error": "boom", "api_calls": 1, "messages": []},
], ids=["interrupted before start", "empty after retries", "failed turn"])
async def test_a_failed_turn_of_a_member_still_writes_its_copy_for_the_owner(enabled, result):
    from tests.gateway.test_bot_peer_runtime_notices import _shape
    text, _silent, _messages = await _shape(dict(result), _source())
    assert text and notices.is_runtime_reply(result, text)


# ---- the whole way: adapter, authority, drain, delivery ----------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("rewritten", [False, True], ids=["as sent", "rewritten by a plugin"])
async def test_a_real_gateway_sends_each_text_to_its_reader(enabled, monkeypatch, rewritten):
    """Real runner, adapter, authority and drain; the agent turn is a stand-in that ends as a real one does
    (``_deliver_turn_response_then_limit_offer``). The verdict is taken on a restored copy of the event."""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_results import execution_result

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u-member")
    if rewritten:
        async def rewrite(name, **kwargs):
            return [{"action": "rewrite", "text": kwargs["event"].text + "!"}] if name == "pre_gateway_dispatch" else []
        monkeypatch.setattr("hermes_cli.lifecycle.ainvoke_hook", rewrite)
    runner, adapter, gate = GatewayRunner(GatewayConfig()), _Adapter(), asyncio.Event()
    adapter.gateway_runner, runner.adapters = runner, {Platform.TELEGRAM: adapter}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(adapter)

    async def turn(event, source, _key, _generation):
        asked = event.text.rstrip("!")
        if asked == "first":
            await gate.wait()
        if asked == "crash":
            raise RuntimeError("boom")
        result = {**(FAILED if asked == "fail" else {"final_response": f"{MODEL_REPLY} ({asked})"}), "messages": []}
        execution_result.get()["result"] = result
        return notices.settle_reply(event, source, result, result["final_response"])
    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)

    async def say(text):
        await adapter.handle_message(MessageEvent(text=text, source=_source(), message_id=text))

    first = "first!" if rewritten else "first"
    await say("first")
    await _wait_for(lambda: _statuses(authority).get(first) == "started", 60)  # a loaded machine is slow
    await say("busy")  # queued behind the running turn: another delivery lane
    gate.set()
    await _wait_for(lambda: len(adapter.sent) == 2 and not adapter._background_tasks, 60)
    for text in ("fail", "crash"):
        await say(text)
        await _wait_for(lambda: not adapter._background_tasks, 60)
    assert [(chat, text) for chat, text, _reply_to in adapter.sent] == [
        ("team-chat", f"{MODEL_REPLY} (first)"), ("team-chat", f"{MODEL_REPLY} (busy)"),
        *(sent[:2] for sent in _to_owner(RETRY_NOTICE) + _to_owner("The admitted turn failed."))]
    assert not authority.reply_senders


@pytest.mark.asyncio
@pytest.mark.parametrize("result, chat", [(FAILED, OWNER), ({"final_response": MODEL_REPLY}, "team-chat")])
async def test_the_first_reply_before_a_queued_follow_up(enabled, result, chat):
    from gateway.run import GatewayRunner
    runner, adapter = object.__new__(GatewayRunner), _Adapter()
    ctx = SimpleNamespace(
        mute_notification_reply=False, session_key="", stream_consumer_holder=[None], source=_source(),
        persist_user_display_kind=None, reply_expected=None, _status_thread_metadata=None, event_message_id="in-1",
        inbound_message_id="in-1", run_generation=None)
    result = dict(result)
    await runner._run_agent_deliver_first_response(ctx, adapter, result, result, None)
    assert [sent[0] for sent in adapter.sent] == [chat]
    assert result["already_sent"] is True


# ---- notices with their own lane --------------------------------------------------------------------

def _runner(adapter):
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    runner.config = None
    runner._delivery_adapter_for = lambda source: adapter
    runner._thread_metadata_for_source = lambda source, anchor=None: None
    return runner


@pytest.mark.asyncio
async def test_setup_and_delegation_notices_go_to_the_owner(enabled):
    adapter = _Adapter()
    await _runner(adapter)._deliver_platform_notice(_source(), "⚠️ Subagent failed: timeout")
    assert adapter.sent == _to_owner("⚠️ Subagent failed: timeout")


def test_a_member_sees_no_status_line_and_the_owner_gets_the_account_notice(enabled):
    from gateway.run_turn_runner import TurnRunner
    turn, told = object.__new__(TurnRunner), []
    turn._schedule = lambda coro, _error: told.append(coro)
    turn._runner = SimpleNamespace(_deliver_platform_notice=lambda source, line: (source.chat_id, line))
    turn._ctx = SimpleNamespace(
        mute_notification_reply=False, source=_source(), _status_adapter=_Adapter(), _run_still_current=lambda: True,
        user_config={}, _status_chat_id="team-chat", _status_thread_metadata=None, _cleanup_progress=False)
    turn._status_callback_sync("lifecycle", "⚠️ Model fallback: primary unavailable")
    assert told == []
    turn._notice_callback_sync(SimpleNamespace(key="credits.low", text="Credits are low", level="warn"))
    (chat, line), = told
    assert chat == "team-chat" and "Credits are low" in line  # ``_deliver_platform_notice`` sends it to the owner


@pytest.mark.parametrize("resolution", [REPAIRED, EXHAUSTED, STOPPED])
@pytest.mark.parametrize("cause", list(_CAUSE_LABELS))
def test_the_retry_line_of_v1_1_0_reaches_no_chat_at_all(cause, resolution):
    """Also where the notice policy is off: the line is for the log, and no upstream setting hides only it."""
    from gateway.run import _prepare_gateway_status_message
    line = describe({"cause": cause, "attempts": 2, "waited_s": 3.0, "discarded_chars": 4, "delivered_chars": 0,
                     "resolution": resolution})
    assert "Retry" in line
    for platform in (Platform.TELEGRAM, Platform.SLACK, Platform.WHATSAPP):
        for chat_type in ("dm", "group"):
            assert _prepare_gateway_status_message(platform, "lifecycle", line, chat_type) is None
            assert _prepare_gateway_status_message(platform, "lifecycle", "Retry when you are back.", chat_type)


@pytest.mark.asyncio
async def test_a_request_hermes_could_not_take_is_reported_to_the_owner(enabled, monkeypatch):
    adapter = _Adapter()
    runner = _runner(adapter)
    monkeypatch.setattr("gateway.session_context_refs.inbound_references",
                        AsyncMock(return_value=(None, "Context injection refused.")))
    assert await runner._expand_inbound_context_references(_source(), "k", "@file:big") is None
    assert adapter.sent == _to_owner("Context injection refused.")

    adapter.sent.clear()
    monkeypatch.setattr("gateway.run._load_gateway_config", dict)  # the next step has no runtime and raises
    await runner._run_background_task("look it up", _source(), "bg-1")
    (chat, text, _reply_to), = adapter.sent
    assert chat == OWNER and "look it up" in text


@pytest.mark.asyncio
async def test_a_stalled_session_is_reported_to_the_owner(enabled, tmp_path):
    adapter, notified = _Adapter(), {}
    adapter._pending_messages = {"k": object()}
    runner = _runner(adapter)
    runner._session_activity_for_stall = lambda key: {}
    runner._peek_session_state = lambda key: None
    runner._resolve_profile_home_for_source = lambda source: tmp_path
    assert await runner._notify_session_stall("k", adapter, _event(), 900.0, {}, 600.0, notified)
    (chat, text, _reply_to), = adapter.sent
    assert chat == OWNER and "I seem to be stuck" in text and notified == {"k": True}


@pytest.mark.asyncio
async def test_a_turn_error_and_a_process_message_go_to_the_owner(enabled, monkeypatch):
    adapter = _Adapter()
    monkeypatch.setattr("gateway.platforms.base.sender_may_see_activity", lambda *_a: True)
    await adapter._notify_turn_error(_event(), RuntimeError("boom"))
    assert adapter.sent == _to_owner(t("gateway.notify.turn_error"))

    runner = _runner(adapter)
    runner._build_process_event_source = lambda watcher: _source()
    runner._resolve_injection_adapter = lambda platform, source: adapter
    adapter.sent.clear()
    await runner._send_watcher_message("telegram", "team-chat", None, "[Background process finished]", {})
    assert adapter.sent == _to_owner("[Background process finished]", "team-chat")


@pytest.mark.asyncio
async def test_a_stuck_turn_and_a_failed_compaction_are_reported_to_the_owner(enabled):
    adapter = _Adapter()
    runner = _runner(adapter)
    await runner._run_agent_inactivity_warning(SimpleNamespace(agent_warning=900, agent_timeout=1800), _source(), None)
    await runner._hmwa_hygiene_notify(_source(), None, t("gateway.compress.hygiene_failed"), "warning")
    assert [chat for chat, _text, _ in adapter.sent] == [OWNER, OWNER]
    assert adapter.sent[1:] == _to_owner(t("gateway.compress.hygiene_failed"), "team-chat")


@pytest.mark.asyncio
async def test_lifecycle_notices_skip_a_member_chat(enabled, monkeypatch):
    from gateway.restart_ack import send_restart_ack
    adapter = _Adapter()
    runner = _runner(adapter)
    told = [await runner._send_notice_logged(adapter, chat, "⚠️ Hermes is shutting down", "telegram", "%s %s %s")
            for chat in ("team-chat", OWNER)]
    assert told == [False, True] and [chat for chat, _text, _ in adapter.sent] == [OWNER]
    assert await send_restart_ack(runner, adapter, _event(), t("gateway.restart.restarting")) is False
    assert notices.notice_owner(_event(), t("gateway.restart.restarting")) == OWNER  # its reply path

    async def through(_platform, chat_id, text, metadata=None):
        return await adapter.send(chat_id, text, metadata=metadata)
    transport = SimpleNamespace(adapter=adapter, is_relay=False, send=through)
    monkeypatch.setattr("gateway.delivery.resolve_delivery_transport", lambda *_a: transport)
    runner.config = SimpleNamespace(platforms={})
    runner._adapters_for_profile = runner._marker_profile = runner._pending_marker_metadata = lambda *_a: None
    runner._thread_metadata_for_target = lambda *_a, **_k: None
    adapter.sent.clear()
    await runner._deliver_restart_notification({"platform": "telegram", "chat_id": "team-chat"})
    home = SimpleNamespace(chat_id="team-chat", thread_id=None, user_id=None, scope_id=None)
    assert await runner._send_home_channel_message(Platform.TELEGRAM, home, transport, "♻️ online", "%s %s %s")
    assert adapter.sent == [*_to_owner(t("gateway.startup.restarted"), "team-chat"), *_to_owner("♻️ online", "team-chat")]


@pytest.mark.asyncio
async def test_a_member_chat_gets_no_summary_of_a_cold_refine(config, monkeypatch):
    from gateway import session_cold_review as cold
    parent, adapter = SimpleNamespace(valid_tool_names=set()), _Adapter()
    parent._spawn_background_review = lambda **_k: parent.background_review_callback("💾 Memory updated")
    monkeypatch.setattr(cold, "cold_review_parent", lambda *_a: contextlib.nullcontext(parent))
    for cfg, source in ((ENABLED, _source()), (ENABLED, _source(chat_id=OWNER)),
                        ({}, _source(chat_id="bot-chat", is_bot=True))):  # a bot peer: as without the patch
        config["cfg"] = cfg
        await cold.start_cold_refine(_runner(adapter), source, "k", "s", [], None)
    await _wait_for(lambda: len(adapter.sent) >= 2, 60)
    assert [chat for chat, _text, _reply_to in adapter.sent] == [OWNER, "bot-chat"]


@pytest.mark.asyncio
async def test_late_status_lines_go_to_the_owner(enabled):
    from gateway.kanban_watchers_notifier import _KanbanNotification
    adapter = _Adapter()
    await _runner(adapter)._send_goal_status_notice(_source(), "↻ Continuing toward the goal (2/20)")
    ping = object.__new__(_KanbanNotification)
    ping.sub, ping.adapter, ping.platform_str = {"chat_id": "team-chat"}, adapter, "telegram"
    ping.task_id, ping.board_slug = "t_1", "default"
    assert await ping._send_event(SimpleNamespace(kind="crashed", payload={}), "✖ Kanban t_1 crashed")
    assert adapter.sent == [*_to_owner("↻ Continuing toward the goal (2/20)"), *_to_owner("✖ Kanban t_1 crashed", "team-chat")]


@pytest.mark.asyncio
async def test_a_lost_file_is_reported_to_the_owner_and_its_caption_stays(enabled):
    adapter = _Adapter()
    result = await adapter._send_media_fallback_notice("send_video", "video", "/x/y.mp4", "team-chat", "The cut", None, None)
    assert not result.success
    assert adapter.sent == [*_to_owner("The cut\n⚠️ Couldn't deliver the video attachment.", "team-chat"),
                            ("team-chat", "The cut", None)]
    assert adapter.warning_text("shown", "hidden", chat_id="team-chat") == "hidden"
    assert adapter.warning_text("shown", "hidden", chat_id=OWNER) == "shown"


@pytest.mark.asyncio
async def test_a_reply_that_cannot_be_delivered_is_reported_to_the_owner(enabled, monkeypatch):
    class _Down(_Adapter):
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            if chat_id == "team-chat":
                self.sent.append((chat_id, "refused", None))
                return SendResult(success=False, error="connection reset", retryable=True)
            return await super().send(chat_id, content, reply_to, metadata)
    monkeypatch.setattr("gateway.platforms.base.asyncio.sleep", AsyncMock())
    adapter = _Down()
    assert not (await adapter._send_with_retry("team-chat", "The answer.", max_retries=1)).success
    assert adapter.sent[-1:] == _to_owner(t("gateway.notify.delivery_failed_retry"), "team-chat")
    assert {chat for chat, text, _ in adapter.sent if text != "refused"} == {OWNER}


def test_a_notice_is_never_spoken(enabled, monkeypatch):
    adapter = _Adapter()
    adapter._auto_tts_default = True
    runner = _runner(adapter)
    monkeypatch.setattr(runner, "_reply_will_be_spoken", lambda *_a: True, raising=False)
    for verdict, spoken in ((True, False), (False, True)):
        voice = _event(verdict, message_type=MessageType.VOICE)
        assert adapter._wants_auto_tts(voice, "k", asyncio.Event(), MODEL_REPLY, []) is spoken
        assert runner._should_send_voice_reply(_event(verdict), MODEL_REPLY, []) is spoken


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("request_data, body", [
    ({"command": "rm -rf build", "description": "deletes files"}, "deletes files\nrm -rf build"),
    ({"command": "<cronjob_manage> create", "description": "Every day at 9: post the report", "kind": "schedule"},
     "Every day at 9: post the report")], ids=["command", "schedule"])
def test_an_approval_request_is_refused_at_once_and_told_to_the_owner(enabled, background, request_data, body):
    from gateway.run_turn_runner import TurnRunner, _ExecApprovalDeclined
    adapter, runner = _Adapter(), object.__new__(TurnRunner)
    runner._schedule = lambda coro, _error: asyncio.run(coro)
    runner._ctx = SimpleNamespace(source=_source(), _status_adapter=adapter, _status_chat_id="team-chat")
    with pytest.raises(_ExecApprovalDeclined):
        runner._render_approval_sync(request_data, background=background)
    (chat, text, _reply_to), = adapter.sent
    assert chat == OWNER and text.startswith("[Augustus → Member in team-chat] ⚠️ Refused") and text.endswith("\n\n" + body)


def test_a_member_is_not_told_the_command_that_undoes_a_job(enabled, monkeypatch):
    """The job tool tells the model to pass this line on; only an admin can run ``/cron``."""
    from tools import cronjob_consent
    monkeypatch.setattr(cronjob_consent, "approval_when", lambda _job: "daily at 9:00")
    monkeypatch.setattr("cron.session_notes.remember_undo", lambda *_a: None)
    lines = []
    for platform, chat in (("telegram", "team-chat"), ("telegram", OWNER), ("", "")):  # the last: no chat, a CLI
        monkeypatch.setenv("HERMES_SESSION_PLATFORM", platform)
        monkeypatch.setenv("HERMES_SESSION_CHAT_ID", chat)
        lines.append(cronjob_consent.undo_line({"name": "Brief", "id": "j1"}))
    saved = 'Scheduled "Brief" (daily at 9:00).'
    assert lines == [saved, f"{saved} Undo: /cron remove j1", f"{saved} Undo: /cron remove j1"]


def test_a_cron_failure_goes_to_the_owner_and_a_result_to_its_chat(enabled):
    from cron.scheduler import _resolve_delivery_targets
    job = {"id": "j", "deliver": "origin", "origin": {"platform": "telegram", "chat_id": "team-chat", "thread_id": "7"}}
    (result,), (failure,) = _resolve_delivery_targets(job), _resolve_delivery_targets(job, for_failure=True)
    assert (result["chat_id"], result["thread_id"]) == ("team-chat", "7")
    assert (failure["platform"], failure["chat_id"], failure["thread_id"]) == ("telegram", OWNER, None)
    own = {**job, "origin": {"platform": "telegram", "chat_id": OWNER}}
    assert _resolve_delivery_targets(own, for_failure=True)[0]["chat_id"] == OWNER
    assert _resolve_delivery_targets({**job, "deliver": "local"}, for_failure=True) == []
    assert [notices.member_reads_report(each, {}) for each in (job, own, {**job, "deliver": "local"})] == [True, False, False]


@pytest.mark.parametrize("member", [True, False])
def test_a_report_that_a_member_reads_holds_the_models_words_only(tmp_path, monkeypatch, member):
    from tests.cron.test_cron_pre_agent_fallback_notice import _run
    target = {"platform": "telegram", "chat_id": "team-chat" if member else OWNER}
    monkeypatch.setattr(notices, "_owner", lambda: (OWNER, frozenset({OWNER})))
    monkeypatch.setattr("cron.scheduler_delivery._resolve_delivery_targets", lambda *_a, **_k: [target])
    success, report, _error, _agent = _run(tmp_path, response="Morning brief: all green.", primary_fails=True)
    assert success and (report == "Morning brief: all green.") is member  # else led by the provider switch
    explained = t("explainer.no_reply_prefix") + " the model stopped early."
    for text in (site_copy("max_iterations_no_summary", limit=60), _EMPTY_SUMMARY_RESPONSE, explained,
                 f"Half a brief\n\n{explained}"):
        success, _report, error, _agent = _run(tmp_path, response=text, primary_fails=False)
        assert success is not member and (text in (error or "")) is member  # a failure is told to the owner


def test_a_reply_recovered_after_a_restart(enabled):
    row = {"platform": "telegram", "chat_id": "team-chat", "thread_id": "7", "content": MODEL_REPLY, "needs_marker": True}
    assert notices.recovered_row(row) == {**row, "needs_marker": False}
    failed = notices.recovered_row({**row, "content": FAILED_TURN_NOTICE})
    assert (failed["chat_id"], failed["thread_id"], failed["content"]) == (
        OWNER, None, f"[Augustus → team-chat] {FAILED_TURN_NOTICE}")
    own = {**row, "chat_id": OWNER}
    assert notices.recovered_row(own) is own
