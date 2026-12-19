"""LOCAL PATCH (owner rule 2026-11-27, Augustus): a member chat gets the model's words, no runtime notices.

    gateway:
      owner_only_system_notices: {enabled: true, owner_chat_id: "<chat>", owner_ids: ["<id>", ...]}

Off unless the profile sets it; a config that cannot be read keeps the last policy. A MEMBER CHAT is every
messaging chat except the owner's own (the owner chat, or a DM with one of ``owner_ids``). A shared group
stays a member chat when the owner writes there: its other members read the answer.

Runtime copy raised in a member chat (a failed, paused or lost turn, an approval request, a stall, an
undelivered file) goes to the owner chat, marked with whom it was for. Progress chatter (busy acks,
status lines, compaction) is only dropped, by ``bot_peer_notices.automatic_notices_allowed``. What Hermes
itself answers to a slash command goes to the owner chat too, except ``/help`` and ``/whoami``.

Scope: a profile with its own gateway process and one text platform (WhatsApp). Not covered: what an admin's
own ``/bg``, ``/btw`` or ``/update`` in a shared chat answers later, Slack's native status line and cards,
and a served profile of a multiplexing gateway (the policy is read from the active profile's config).
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# How runtime copy starts (``locales/en.yaml``). A model reply may start like this too, so it only decides
# about a text that no finished turn has judged (``MessageEvent._runtime_notice`` is None).
_SIGNS = ("⚠", "⏳", "⏱", "⏸", "◐", "🔄", "♻", "❌", "⛔", "📬", "🗜", "ℹ", "💾", "⚡", "⏩", "↪")
_PLAIN_HEADS = ("gateway.notify.turn_error", "gateway.shared.session_db_unavailable_prefix",
                "gateway.shared.error_prefix", "gateway.unknown_command")
_PLAIN_TEXTS = ("The admitted turn failed.", "Worker execution is unknown.")  # the session authority's own words
# A turn whose text Hermes or a plugin wrote, by its ``turn_exit_reason`` or by its ``final_response``. Copies,
# not imports: a renamed constant must fail a test, never a reply.
_RUNTIME_EXITS = ("guardrail_halt", "blocked_by_plugin_pre_llm_call")
_RUNTIME_FINALS = ("(empty)", "This reply was withheld: the plugin that rewrites replies in this session failed.")
_LOCAL_CRON_TARGETS = ("bot-chat", "room", "inbox")  # cron delivery stores, not chats

_OFF: tuple[str, frozenset[str]] = ("", frozenset())
_last = {"policy": _OFF}  # the last one read: a failed read between two steps must not change the reader


# ---- who reads it -----------------------------------------------------------------------------------

def _owner() -> tuple[str, frozenset[str]]:
    """``(owner chat, owner ids)``; an empty owner chat means the feature is off."""
    try:
        from hermes_cli.config import cfg_get, load_config_readonly
        cfg = cfg_get(load_config_readonly(), "gateway", "owner_only_system_notices", default=None)
        if isinstance(cfg, dict) and cfg.get("enabled"):
            chat = str(cfg.get("owner_chat_id") or "").strip()
            _last["policy"] = (chat, frozenset({chat, *map(str, cfg.get("owner_ids") or ())}))
        else:
            _last["policy"] = _OFF
    except (Exception, SystemExit):  # an unreachable remote config backend raises a SystemExit
        logger.warning("owner-only notices: config unreadable, the last policy stays", exc_info=True)
    return _last["policy"]


def owner_chat_for_chat(platform: Any, chat_id: Any) -> Optional[str]:
    """The owner chat when *chat_id* is a member chat, else None (for code that has no source)."""
    from gateway.session_context import NON_MESSAGING_SESSION_SURFACES
    owner, ids = _owner()
    name = str(getattr(platform, "value", platform) or "").lower()
    if not owner or str(chat_id) in ids or name in NON_MESSAGING_SESSION_SURFACES or name in _LOCAL_CRON_TARGETS:
        return None
    return owner


def owner_chat_for(source: Any) -> Optional[str]:
    """The owner chat when members would read a notice raised for *source*, else None."""
    if source is None or getattr(source, "detached_route", None):
        return None
    if getattr(source, "chat_type", None) == "dm" and str(getattr(source, "user_id", None)) in _owner()[1]:
        return None
    return owner_chat_for_chat(getattr(source, "platform", None), getattr(source, "chat_id", None))


def asked_in_a_member_chat() -> bool:
    """Whether the running tool call serves a turn of a member chat (from that turn's session context)."""
    from gateway.session_context import get_session_env
    return owner_chat_for_chat(get_session_env("HERMES_SESSION_PLATFORM"),
                               get_session_env("HERMES_SESSION_CHAT_ID")) is not None


def _who(source: Any) -> str:
    """Whom a notice was for: the person, and in a shared chat also which chat."""
    chat, person = getattr(source, "chat_name", None) or source.chat_id, getattr(source, "user_name", None)
    if getattr(source, "chat_type", None) == "dm" or not person:
        return person or chat
    return f"{person} in {chat}"


def _addressed(owner: str, who: Any, text: str) -> tuple[str, str, dict]:
    return owner, f"[Augustus → {who}] {text}", {"notify": True}


def route(source: Any, text: str, metadata: Any = None) -> tuple[Any, str, Any]:
    """``(chat, text, metadata)`` to send a notice for *source* with: as given, or addressed to the owner."""
    owner = owner_chat_for(source)
    return (source.chat_id, text, metadata) if owner is None else _addressed(owner, _who(source), text)


def route_chat(platform: Any, chat_id: Any, text: str, metadata: Any = None) -> tuple[Any, str, Any]:
    """``route`` for code that knows only the chat."""
    owner = owner_chat_for_chat(platform, chat_id)
    return (chat_id, text, metadata) if owner is None else _addressed(owner, chat_id, text)


async def send_to_owner(adapter: Any, source: Any, text: str) -> Any:
    """Send *text*, raised for *source*'s member chat, to the owner chat; never raises. The result names no
    message: an id from the owner chat must not drive an edit or a delete in the member chat."""
    from gateway.platforms.base import SendResult
    chat_id, content, metadata = route(source, text)
    logger.warning("Runtime notice for %s goes to the owner chat (%d chars)", source.chat_id, len(text))
    try:
        result = await adapter._send_with_retry(chat_id=chat_id, content=content, reply_to=None, metadata=metadata)
        return dataclasses.replace(result, message_id=None)
    except Exception as exc:
        logger.error("Runtime notice for %s did not reach the owner chat", source.chat_id, exc_info=True)
        return SendResult(success=False, error=str(exc))


# ---- is a text runtime copy or the model's reply? ---------------------------------------------------

def is_failure_copy(text: Any) -> bool:
    """Failure copy by its own words, read from the constants and catalogue lines that write it. Never
    raises: every reply of the profile passes here, and none may be lost to a renamed constant."""
    text = str(text or "").strip()
    try:
        from agent import turn_failure_copy as copy
        from agent.chat_completion_helpers import _EMPTY_SUMMARY_RESPONSE
        from agent.conversation_loop import _HANDOFF_SKIP_FINAL_RESPONSE, INTERRUPT_WAITING_FOR_MODEL_PREFIX
        from agent.i18n import _load_catalog, t
        from agent.repetition_guard import REPETITION_LOOP_INTERRUPTED
        from agent.turn_facade_lease import STOPPED_BEFORE_START
        # Such a notice is the whole text or its last paragraph; elsewhere in a text the model quotes it.
        if text.endswith((copy.FAILED_TURN_NOTICE, copy.PARTIAL_FAILED_TURN_NOTICE, copy.AUTOMATION_INTERRUPTED_NOTICE,
                          copy.LOST_CHAT_TURN_NOTICE, copy._STORED_LOST_CHAT_TURN_NOTICE)):
            return True
        signed = (t(key).split("{")[0].strip() for key in _load_catalog("en")
                  if key.startswith(("gateway.errors.", "gateway.proxy.")) or key == "explainer.no_reply_prefix")
        # Outcomes of the agent loop that carry no sign, some of them on a turn that does not count as failed.
        plain = (line.split("{")[0] for line in (
            *copy._SITE_COPY.values(), _EMPTY_SUMMARY_RESPONSE, _HANDOFF_SKIP_FINAL_RESPONSE,
            REPETITION_LOOP_INTERRUPTED, STOPPED_BEFORE_START, t("gateway.proxy.no_response")))
        return text.startswith((INTERRUPT_WAITING_FOR_MODEL_PREFIX.split(":")[0],
                                *(head for head in signed if head.startswith(_SIGNS) and len(head) > 8),
                                *(head for head in plain if len(head) > 20)))
    except Exception:
        logger.warning("owner-only notices: the failure copy could not be read", exc_info=True)
        return False


def is_runtime_reply(agent_result: Any, response: Any) -> bool:
    """A finished turn's text is runtime copy: what ``run_turn_persistence`` withholds from a bot peer,
    plus a partial result (its text mirrors ``error``), a guardrail stop, a plugin's block, a turn that was
    interrupted before it asked the model, and copy that filled an empty answer. An answer that the model
    finished is its own, whatever it quotes."""
    result = agent_result if isinstance(agent_result, dict) else {}
    said = str(result.get("final_response") or "").strip()
    if (any(result.get(key) for key in ("failed", "partial", "compression_exhausted"))
            or result.get("turn_exit_reason") in _RUNTIME_EXITS
            or (result.get("interrupted") and not result.get("api_calls")) or said in _RUNTIME_FINALS):
        return True
    if _finished(result) and said and said in str(response or ""):
        return False
    return is_failure_copy(response) or is_failure_copy(said)  # the reply may start with a reasoning block


def _finished(result: Any) -> bool:
    """The turn ended with an answer that the model finished."""
    return isinstance(result, dict) and str(result.get("turn_exit_reason") or "").startswith("text_response")


def _without_explanation(agent_result: Any, text: str) -> str:
    """The model's part of a reply the turn explainer appended its "No reply: ..." line to. The explainer
    never touches an answer that the model finished."""
    if _finished(agent_result):
        return text
    from agent.i18n import t
    said, explained, _why = text.partition("\n\n" + t("explainer.no_reply_prefix"))
    return said if explained else text


def settle_reply(event: Any, source: Any, agent_result: Any, response: Any) -> Any:
    """Record the finished turn's verdict on *event* for its final send; returns the text for that send."""
    if owner_chat_for(source) is None:
        return response
    event._runtime_notice = is_runtime_reply(agent_result, response)
    return response if event._runtime_notice or not response else _without_explanation(agent_result, response)


async def settle_queued_reply(adapter: Any, source: Any, agent_result: Any, response: str) -> str:
    """``settle_reply`` for the queue lane, whose send could also edit a streamed message into the notice:
    runtime copy goes to the owner here, and the text still owed to the chat is returned."""
    if owner_chat_for(source) is None:
        return response
    if not is_runtime_reply(agent_result, response):
        return _without_explanation(agent_result, response)
    await send_to_owner(adapter, source, response)
    return ""


def _hermes_answers(event: Any) -> bool:
    """*event* is a slash command, so a reply that no turn wrote is Hermes' own. Not the two commands that
    every member may use."""
    from gateway.slash_access import _ALWAYS_ALLOWED_FOR_USERS
    from hermes_cli.commands import resolve_command
    command = getattr(event, "get_command", lambda: None)()
    known = resolve_command(command) if command else None
    return bool(command) and (known.name if known else command) not in _ALWAYS_ALLOWED_FOR_USERS


def notice_owner(event: Any, text: Any) -> Optional[str]:
    """The owner chat when *text*, a final for *event*, is runtime copy raised in a member chat, else None.
    A text no turn judged (a command reply, a pause, a lost turn, an exception reply) is judged by what it
    answers and by how it reads."""
    owner = owner_chat_for(getattr(event, "source", None))
    verdict, text = getattr(event, "_runtime_notice", None), str(text or "").strip()
    if owner is None or verdict is False or not text:
        return None
    if verdict is None and not _hermes_answers(event) and not text.startswith((*_SIGNS, *_PLAIN_TEXTS)):
        from agent.i18n import t
        if not text.startswith(tuple(t(key).split("{")[0] for key in _PLAIN_HEADS)) and not is_failure_copy(text):
            return None
    return owner


# ---- lanes with their own shape ---------------------------------------------------------------------

def approval_refusal(source: Any, approval_data: dict) -> tuple[Any, str, Any]:
    """``route`` for an approval or schedule card: a member chat may neither read nor answer one."""
    from gateway.run import _redact_approval_command
    from gateway.run_turn_runner_approval_text import kind_and_body
    reason = _redact_approval_command(approval_data.get("description"))
    _kind, body = kind_and_body(approval_data, _redact_approval_command(approval_data.get("command")), reason)
    asked = body if body == reason else f"{reason}\n{body}"
    return route(source, "⚠️ Refused, because only you may approve it. Ask for it in this chat if you want it.\n\n"
                         + asked.strip()[:1500])


def failure_target(target: dict) -> dict:
    """A cron failure's delivery target, with the owner chat in place of a member chat."""
    owner = owner_chat_for_chat(target.get("platform"), target.get("chat_id"))
    return target if owner is None else {**target, "chat_id": owner, "thread_id": None}


def member_reads_report(job: dict, agent_result: dict) -> bool:
    """Whether a member chat is among the delivery targets of cron *job*'s report. Raises when that report is
    not only the model's words: the run then fails, and the owner gets the failure notice."""
    if not _owner()[0]:
        return False
    from cron.scheduler_delivery import _resolve_delivery_targets
    if not any(owner_chat_for_chat(target.get("platform"), target.get("chat_id"))
               for target in _resolve_delivery_targets(job)):
        return False
    text = str(agent_result.get("final_response") or "")
    if is_runtime_reply(agent_result, text) or _without_explanation(agent_result, text) != text:
        raise RuntimeError(text)
    return True


def recovered_row(row: dict) -> dict:
    """A redelivery-ledger row as a member chat may get it: without the "recovered reply" marker, and
    failure copy (a row from before this patch, or a stored failure) addressed to the owner."""
    platform, chat_id, content = row.get("platform"), row.get("chat_id"), str(row.get("content") or "")
    if owner_chat_for_chat(platform, chat_id) is None:
        return row
    if not is_failure_copy(content):
        return {**row, "needs_marker": False}
    chat_id, content, _metadata = route_chat(platform, chat_id, content)
    return {**row, "needs_marker": False, "chat_id": chat_id, "thread_id": None, "content": content}
