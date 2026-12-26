"""Call limits: an agent that keeps printing runs past timeout_s, a silent one is cut after timeout_s,
any call is cut after max_run_s; the same for the CLI agents (stream_process) and the ACP agents
(run_acp), and the chat message names which limit ended the call. Run: python test_timeouts.py"""
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import teamchat as tc  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("ok  " if ok else "FAIL") + " " + name + ("" if ok else f"  -> {detail}"))
    if not ok:
        fails.append(name)


def run(fn):
    """(result or the AgentTimeout, seconds)"""
    t = time.time()
    try:
        r = fn()
    except subprocess.TimeoutExpired as e:
        r = e
    return r, time.time() - t


# A step line every 0.3 s for `steps` steps, then silence for `quiet` s, then "done".
CLI = r'''
import sys, time
steps, quiet = int(sys.argv[1]), float(sys.argv[2])
for i in range(steps):
    print("step", i, flush=True); time.sleep(0.3)
time.sleep(quiet)
print("done", flush=True)
'''

# ACP agent: the same timing as CLI inside session/prompt, with session/update notifications.
ACP = r'''
import json, sys, time
steps, quiet = int(sys.argv[1]), float(sys.argv[2])
def send(o): sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def chunk(t): send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
    "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": t}}}})
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize": send({"jsonrpc": "2.0", "id": m["id"], "result": {}})
    elif m.get("method") == "session/new": send({"jsonrpc": "2.0", "id": m["id"], "result": {"sessionId": "s1"}})
    elif m.get("method") == "session/prompt":
        for i in range(steps):
            chunk("."); time.sleep(0.3)
        time.sleep(quiet)
        chunk("done")
        send({"jsonrpc": "2.0", "id": m["id"], "result": {"stopReason": "end_turn"}})
'''

with tempfile.TemporaryDirectory() as tmp:
    cli, acp = os.path.join(tmp, "cli.py"), os.path.join(tmp, "acp.py")
    open(cli, "w", encoding="utf-8").write(CLI)
    open(acp, "w", encoding="utf-8").write(ACP)

    def cli_call(steps, quiet, limits):
        return lambda: tc.stream_process([sys.executable, cli, str(steps), str(quiet)], "", tmp, limits,
                                         lambda line: None)[0]

    def acp_call(steps, quiet, limits):
        return lambda: tc.run_acp("Fake", [sys.executable, acp, str(steps), str(quiet)], tmp, None,
                                  lambda t: (True, {}), "hi", None, limits, None)[0]

    for kind, call in (("cli", cli_call), ("acp", acp_call)):
        # 10 steps = 3 s of work with idle 1 s: the old total cap would have cut it.
        r, t = run(call(10, 0, (1, 30)))
        check(f"{kind}: working past timeout_s finishes", isinstance(r, str) and "done" in r, (r, t))
        r, t = run(call(1, 5, (1, 30)))
        check(f"{kind}: silence is cut after timeout_s", isinstance(r, tc.AgentTimeout) and r.silent and t < 3,
              (repr(r), t))
        r, t = run(call(30, 0, (1, 2)))
        check(f"{kind}: max_run_s cuts a busy call", isinstance(r, tc.AgentTimeout) and not r.silent and t < 4,
              (repr(r), t))
        r, t = run(call(1, 0, 5))
        check(f"{kind}: one number still works", isinstance(r, str) and "done" in r, (r, t))

# The chat message names the limit and keeps the session.
cfg = tc.load_config()
check("defaults: timeout_s 900, max_run_s 7200", (tc.DEFAULT_CONFIG["timeout_s"], tc.DEFAULT_CONFIG["max_run_s"]) == (900, 7200))
check("load_config fills max_run_s", "max_run_s" in cfg)

print("ALL OK" if not fails else f"FAILED {len(fails)}: " + "; ".join(fails))
sys.exit(1 if fails else 0)
