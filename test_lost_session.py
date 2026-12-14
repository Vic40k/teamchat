"""A session the agent's CLI has deleted: the chat starts a new one and answers. Run: python test_lost_session.py"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import teamchat as tc  # noqa: E402

# Each CLI's own words, measured 2026-12-14.
LOST = ["No conversation found with session ID: x", "thread/resume failed: no rollout found for thread id x (code -32600)",
        "session/load: Invalid params: Unknown sessionId: session_x", "session/load: Internal error Invalid session identifier \"x\"",
        "session/load: Resource not found: session:x"]
OTHER = "API 429: usage limit reached"


def run(error, always=False):
    """One call with an old session whose runner fails with `error`; returns (calls, messages, state)."""
    calls = []

    def runner(agent, prompt, session_id, *args, **kw):
        calls.append((session_id, prompt))
        if session_id or always:
            raise RuntimeError(error)
        return "ответ", "new-session"

    with tempfile.TemporaryDirectory() as tmp:
        tc.DATA, tc.CHATS = tmp, os.path.join(tmp, "chats")
        tc.RUNNERS["claude"] = runner
        cfg = tc.load_config()
        cfg.update(human="Alex", project_dir=tmp)
        hub = tc.Hub(cfg)
        room = next(iter(hub.rooms.values()))
        room.store.add("Alex", "старый вопрос")
        room.store.add("Claude", "мой старый ответ")
        room.store.set_agent_state("Claude", session_id="x", last_seen=2)
        room.post("Alex", "@Claude новый вопрос", 0)
        for _ in range(100):
            time.sleep(0.05)
            if room.status["Claude"]["state"] in ("error",) or room.store.messages[-1]["author"] == "Claude":
                break
        time.sleep(0.2)
        return calls, room.store.after(3), room.store.agent_state("Claude")


for err in LOST:
    calls, msgs, state = run(err)
    assert [c[0] for c in calls] == ["x", None], calls
    assert "старый вопрос" in calls[1][1] and "мой старый ответ" in calls[1][1] and "новый вопрос" in calls[1][1]
    assert [m["author"] for m in msgs] == ["system", "Claude"], msgs
    assert state == {"session_id": "new-session", "last_seen": 4}, state  # 4 = the notice about the new session
calls, msgs, state = run(OTHER)
assert len(calls) == 1 and state["session_id"] == "x" and OTHER in msgs[-1]["text"], (calls, msgs, state)
calls, msgs, state = run(LOST[0], always=True)
assert len(calls) == 2 and len(msgs) == 2, (len(calls), msgs)  # no endless retry
assert "messages.jsonl" not in calls[1][1]  # the whole chat fits: no pointer to the file
tc.DEFAULT_CONFIG["first_context"] = 2
calls, msgs, state = run(LOST[0])
assert "старый вопрос" not in calls[1][1] and "новый вопрос" in calls[1][1], calls
assert "messages.jsonl" in calls[1][1] and "№1-2" in calls[1][1], calls[1][1]
print("ALL OK")
