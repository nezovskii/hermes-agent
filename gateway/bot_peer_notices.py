"""What the runtime itself may send to the author of an inbound message (#137027).

A bot peer reads every message in its chat as a new inbound turn, so a runtime-written notice (busy
ack, redirect, status, progress, warnings, failure copy, delegation failures) sent to it starts a
turn there, whose reply starts one here. The model's own reply is the only thing a bot peer gets.
Every automatic-notice egress asks ``automatic_notices_allowed``; none re-derives the rule.

LOCAL PATCH (Augustus): with ``gateway.owner_only_system_notices`` a member chat gets no automatic notice
either. The few sites that write failure copy (or carry the model's own words) ask ``is_bot_peer``: there
the text must be built, and ``gateway/owner_only_notices.py`` sends it to the owner.
"""

from __future__ import annotations

from typing import Any


def is_bot_peer(source: Any) -> bool:
    """The message came from a known bot (``SessionSource.is_bot``, a bool: the platform's bot flag or
    the adapter's ``bot_users`` opt-in). Anything but a real ``True`` is not a known bot."""
    return getattr(source, "is_bot", False) is True


def automatic_notices_allowed(source: Any) -> bool:
    """False for a known bot, and for a member chat whose notices go to the owner only."""
    from gateway.owner_only_notices import owner_chat_for
    return not is_bot_peer(source) and owner_chat_for(source) is None
