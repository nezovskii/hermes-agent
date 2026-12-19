"""LOCAL PATCH (Augustus): ``gateway.owner_only_system_notices`` sends Hermes-authored failure
notices to the owner instead of the chat that triggered them. Off unless the profile sets it."""

import asyncio

import pytest

from agent.turn_failure_copy import FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
from gateway.platforms import base
from gateway.platforms.base import BasePlatformAdapter, Platform, PlatformConfig, SendResult
from gateway.platforms.event import MessageEvent, MessageType

OWNER = "owner-chat"
ENABLED = {"gateway": {"owner_only_system_notices": {"enabled": True, "owner_chat_id": OWNER, "owner_ids": ["u-owner"]}}}
RETRY_NOTICE = "⚠️ The model didn't answer after 3 attempts. Wait a minute and send /retry, or switch models with /model."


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
    holder = {"cfg": {}}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: holder["cfg"])
    return holder


def _deliver(text, *, chat_id="team-chat", user_id="u-member"):
    adapter = _Adapter()
    event = MessageEvent(text="hi", message_type=MessageType.TEXT, message_id="in-1",
                         source=adapter.build_source(chat_id=chat_id, user_id=user_id, user_name="Member"))
    result, sender = asyncio.run(adapter.send_final_ledgered(event, "k", text, {}, reply_to="in-1"))
    assert result.success and sender is adapter
    return adapter.sent


def test_exact_notice_copy_still_matches_core():
    assert FAILED_TURN_NOTICE in base._OWNER_NOTICE_EXACT
    assert PARTIAL_FAILED_TURN_NOTICE in base._OWNER_NOTICE_EXACT


def test_off_by_default_notice_stays_in_the_chat(config):
    assert [chat for chat, _, _ in _deliver(FAILED_TURN_NOTICE)] == ["team-chat"]


@pytest.mark.parametrize("notice", [FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE, RETRY_NOTICE,
                                    "⚠️ Run `hermes auth add openai-codex --type oauth` to re-authenticate."])
def test_notice_from_a_team_chat_goes_to_the_owner_only(config, notice):
    config["cfg"] = ENABLED
    sent = _deliver(notice)
    assert len(sent) == 1
    chat, content, reply_to = sent[0]
    assert chat == OWNER and reply_to is None
    assert content == f"[Augustus → Member] {notice}"


@pytest.mark.parametrize("text", ["Here is the summary you asked for.", "⚠️ Heads up: the meeting moved to 3pm.",
                                  "You can send /retry if the upload fails."])
def test_ordinary_replies_are_not_redirected(config, text):
    config["cfg"] = ENABLED
    assert _deliver(text) == [("team-chat", text, "in-1")]


@pytest.mark.parametrize("source", [{"chat_id": OWNER}, {"user_id": "u-owner"}])
def test_the_owner_sees_notices_where_they_asked(config, source):
    config["cfg"] = ENABLED
    expected = source.get("chat_id", "team-chat")
    assert [chat for chat, _, _ in _deliver(FAILED_TURN_NOTICE, **source)] == [expected]


@pytest.mark.parametrize("section", [{"enabled": False, "owner_chat_id": OWNER}, {"enabled": True}, "yes", None])
def test_incomplete_or_disabled_config_changes_nothing(config, section):
    config["cfg"] = {"gateway": {"owner_only_system_notices": section}}
    assert [chat for chat, _, _ in _deliver(FAILED_TURN_NOTICE)] == ["team-chat"]


def test_a_config_read_error_fails_open(monkeypatch):
    def boom():
        raise RuntimeError("config unreadable")
    monkeypatch.setattr("hermes_cli.config.load_config", boom)
    assert [chat for chat, _, _ in _deliver(FAILED_TURN_NOTICE)] == ["team-chat"]
