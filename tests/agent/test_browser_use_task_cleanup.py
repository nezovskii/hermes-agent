"""LOCAL PATCH: browser sessions that a task owns end with its turn, whatever exit the turn takes."""

import pytest

from tests.agent import test_run_agent as _base

agent = _base.agent
_mock_plugin_discovery = _base._mock_plugin_discovery


class _ProviderDown(Exception):
    status_code = 500


@pytest.fixture
def released(monkeypatch):
    tasks = []
    monkeypatch.setattr("tools.browser_use_lifecycle.release_task_sessions", tasks.append)
    return tasks


@pytest.mark.parametrize("answer, failed", [
    (_base._mock_response(content="Done.", finish_reason="stop"), False),
    (_ProviderDown("provider down"), True),  # returns before the turn finalizer
], ids=["answered", "retries exhausted"])
def test_a_turn_releases_the_browser_sessions_of_its_task(agent, monkeypatch, released, answer, failed):
    finalized = []
    monkeypatch.setattr(agent, "_cleanup_task_resources", finalized.append)
    monkeypatch.setattr(agent, "_persist_session", lambda *_a, **_k: None)
    agent._api_max_retries, agent.save_trajectories = 1, False
    if failed:
        agent.client.chat.completions.create.side_effect = answer
    else:
        agent.client.chat.completions.create.return_value = answer

    result = agent.run_conversation("hi", task_id="task-1")
    assert (bool(result.get("failed")), bool(finalized)) == (failed, not failed)
    assert released == ["task-1"]


def test_a_cancelled_turn_releases_them_too(agent, monkeypatch, released):
    def turn(running, *_args, **_kwargs):
        running._current_task_id = "task-1"
        raise KeyboardInterrupt
    monkeypatch.setattr("agent.conversation_loop._run_conversation_turn", turn)
    with pytest.raises(KeyboardInterrupt):
        agent.run_conversation("hi")
    assert released == ["task-1"]
