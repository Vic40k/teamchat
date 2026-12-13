"""Permission checks of the ACP agents (Kimi, Gemini/Qwen) on the real request formats, the reject
report (log line + chat message) and the run_acp wiring. Run: python test_permissions.py

The requests below were captured from kimi acp and gemini --acp on 2026-12-02 (long texts cut);
the Git Bash path (/d/...) is the form of Kimi's two refused edits that day (its wire log)."""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import teamchat as tc  # noqa: E402

if os.name != "nt":
    print("skipped: the cases use Windows paths")
    sys.exit(0)

PROJECT = "D:/Projects/Game"
KIMI = os.path.normpath(PROJECT + "/TeamChat/Kimi")
GEMINI = os.path.normpath(PROJECT + "/TeamChat/Gemini")
TEAM = os.path.normpath(PROJECT + "/TeamChat")
README = "D:\\Projects\\Game\\TeamChat\\Claude\\README.md"
fails = []


def check(name, ok, detail=""):
    print(("ok  " if ok else "FAIL") + " " + name + ("" if ok else f"  -> {detail}"))
    if not ok:
        fails.append(name)


def kimi_text(title, text, diff_path=None):
    content = []
    if diff_path:
        content.append({"type": "diff", "path": diff_path, "oldText": "a", "newText": "b"})
    content.append({"type": "content", "content": {"type": "text", "text": "Requesting approval to " + text}})
    return {"toolCallId": "0:tool_x", "title": title, "content": content}


def gemini_edit(title, path, kind="edit"):
    return {"toolCallId": "write_file__call_1", "status": "pending", "title": title, "kind": kind,
            "content": [{"type": "diff", "path": path, "oldText": "", "newText": "x", "_meta": {"kind": "add"}}],
            "locations": [{"path": path}]}


def expect(name, result, allowed, reason="", path_part=None):
    ok, why = result
    good = ok == allowed and why.get("reason") == reason
    if path_part is not None:
        good = good and any(path_part.lower() in p.lower() for p in why.get("paths", []))
    check(name, good, (ok, why))


# --- Kimi: Write / Edit -------------------------------------------------------------------
expect("kimi write relative with space",
       tc.kimi_may_run(KIMI, kimi_text("Write", "Writing _perm_test/a b.txt")), True, "", "a b.txt")
expect("kimi write absolute, mixed slashes",
       tc.kimi_may_run(KIMI, kimi_text("Write", "Writing D:\\Projects\\Game\\TeamChat\\Kimi/_perm_test/abs.txt")),
       True, "", "abs.txt")
edit_readme = kimi_text("Edit", "Editing " + README, diff_path=README.replace("\\", "/"))
expect("kimi edit, diff + text blocks, outside own folder", tc.kimi_may_run(KIMI, edit_readme), False, tc.REJECT_OUTSIDE, "README.md")
expect("kimi edit, diff + text blocks, team scope", tc.kimi_may_run(KIMI, edit_readme, TEAM), True)
expect("kimi edit, Git Bash path inside the team scope (refused on 2026-12-02)",
       tc.kimi_may_run(KIMI, kimi_text("Edit", "Editing /d/Projects/Game/TeamChat/Shared/tool.py"), TEAM),
       True, "", "tool.py")
r = tc.kimi_may_run(KIMI, kimi_text("Edit", "Editing /d/Projects/Game/TeamChat/Shared/tool.py"))
expect("kimi edit, Git Bash path outside own folder", r, False, tc.REJECT_OUTSIDE)
check("  ... shown as a Windows path", r[1]["paths"][0].lower().startswith("d:\\projects"), r[1]["paths"])
expect("kimi write ../ escapes the root", tc.kimi_may_run(KIMI, kimi_text("Write", "Writing ../Gemini/x.md")),
       False, tc.REJECT_OUTSIDE)
expect("kimi write to a sibling with the same prefix (KimiX)",
       tc.kimi_may_run(KIMI, kimi_text("Write", "Writing D:/Projects/Game/TeamChat/KimiX/a.md")),
       False, tc.REJECT_OUTSIDE)
NO_PATH = {"title": "Write", "content": [{"type": "content", "content": {"type": "text", "text": "do something"}}]}
expect("kimi write, text without a path", tc.kimi_may_run(KIMI, NO_PATH), False, tc.REJECT_NO_PATH)
expect("kimi bash, shell off", tc.kimi_may_run(KIMI, kimi_text("Bash", "Running: echo x")), False, tc.REJECT_SHELL)
expect("kimi bash, shell on", tc.kimi_may_run(KIMI, kimi_text("Bash", "Running: echo x"), shell=True), True)
expect("kimi read", tc.kimi_may_run(KIMI, {"title": "Read"}), True)
expect("kimi unknown tool", tc.kimi_may_run(KIMI, {"title": "Agent"}), False, tc.REJECT_TOOL)

# --- Gemini / Qwen ------------------------------------------------------------------------
expect("gemini write relative with space",
       tc.gemini_may_run(GEMINI, gemini_edit("Writing to _perm_test\\a b.txt", GEMINI + "\\_perm_test\\a b.txt"), GEMINI),
       True, "", "a b.txt")
expect("gemini write, relative location", tc.gemini_may_run(GEMINI, gemini_edit("Writing to x", "_perm_test/x.txt"), GEMINI), True)
expect("gemini replace outside own folder",
       tc.gemini_may_run(GEMINI, gemini_edit("..\\Claude\\README.md: a => b", README), GEMINI),
       False, tc.REJECT_OUTSIDE, "README.md")
expect("gemini replace, team scope", tc.gemini_may_run(GEMINI, gemini_edit("README", README), TEAM), True)
expect("gemini edit without paths", tc.gemini_may_run(GEMINI, {"kind": "edit", "title": "x", "content": []}, GEMINI),
       False, tc.REJECT_NO_PATH)
expect("gemini execute, shell off", tc.gemini_may_run(GEMINI, {"kind": "execute", "title": "git status"}, GEMINI),
       False, tc.REJECT_SHELL)
expect("gemini execute, shell on", tc.gemini_may_run(GEMINI, {"kind": "execute", "title": "git status"}, GEMINI, True), True)
expect("gemini other kind", tc.gemini_may_run(GEMINI, {"kind": "switch_mode", "title": "x"}, GEMINI), False, tc.REJECT_TOOL)

# --- the report: log line + chat message --------------------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    tc.REJECTS_LOG = os.path.join(tmp, "permission_rejects.log")
    room = tc.Room.__new__(tc.Room)
    room.id, room.cfg, room.store = "20261107-192712", {"project_dir": PROJECT}, tc.Store(os.path.join(tmp, "chat"))
    for call, res in [(edit_readme, tc.kimi_may_run(KIMI, edit_readme)),
                      (NO_PATH, tc.kimi_may_run(KIMI, NO_PATH)),
                      (kimi_text("Bash", "Running: echo x"), tc.kimi_may_run(KIMI, kimi_text("Bash", "Running: echo x")))]:
        room.report_reject("Kimi", call, res[1], 1)
    log = open(tc.REJECTS_LOG, encoding="utf-8").read().splitlines()
    msgs = [m["text"] for m in room.store.after(0)]
    check("3 log lines, 7 tab-separated fields", len(log) == 3 and all(len(x.split("\t")) == 7 for x in log), log)
    f = log[0].split("\t")
    check("log: agent, chat, title, path, root, reason", f[1:4] == ["Kimi", "20261107-192712", "Edit"]
          and f[4].endswith("README.md") and f[5] == KIMI and f[6] == tc.REJECT_OUTSIDE, f)
    check("log: unknown path keeps the raw request", "путь не распознан: Write | do something" in log[1], log[1])
    check("chat: outside the root", msgs[0] == "Kimi: отклонена запись TeamChat/Claude/README.md — "
          "вне корня записи TeamChat/Kimi.", msgs[0])
    check("chat: path not recognised", "путь не распознан" in msgs[1] and "do something" in msgs[1], msgs[1])
    check("chat: shell off", "shell выключен" in msgs[2], msgs[2])
    check("chat messages are system messages", all(m["kind"] == "system" for m in room.store.after(0)))

# --- run_acp wiring with a fake ACP agent -------------------------------------------------
FAKE = r'''
import json, sys
def send(o): sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize": send({"jsonrpc": "2.0", "id": m["id"], "result": {}})
    elif m.get("method") == "session/new": send({"jsonrpc": "2.0", "id": m["id"], "result": {"sessionId": "s1"}})
    elif m.get("method") == "session/prompt":
        pid = m["id"]
        opts = [{"optionId": "y", "kind": "allow_once"}, {"optionId": "n", "kind": "reject_once"}]
        answers = []
        for i, path in enumerate(["ok.txt", "../Gemini/no.txt"]):
            send({"jsonrpc": "2.0", "id": 100 + i, "method": "session/request_permission", "params": {
                "sessionId": "s1", "options": opts, "toolCall": {"title": "Write", "content": [
                    {"type": "content", "content": {"type": "text", "text": "Requesting approval to Writing " + path}}]}}})
            answers.append(json.loads(sys.stdin.readline())["result"]["outcome"]["optionId"])
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": ",".join(answers)}}}})
        send({"jsonrpc": "2.0", "id": pid, "result": {"stopReason": "end_turn"}})
'''
with tempfile.TemporaryDirectory() as tmp:
    fake = os.path.join(tmp, "fake_acp.py")
    open(fake, "w", encoding="utf-8").write(FAKE)
    seen = []
    text, sid = tc.run_acp("Fake", [sys.executable, fake], HERE, None, lambda t: tc.kimi_may_run(KIMI, t),
                           "hi", None, 30, None, on_reject=lambda t, why: seen.append(why["reason"]))
    check("run_acp: allowed then refused", text == "y,n", text)
    check("run_acp: on_reject called once with the reason", seen == [tc.REJECT_OUTSIDE], seen)

print("ALL OK" if not fails else f"FAILED {len(fails)}: " + "; ".join(fails))
sys.exit(1 if fails else 0)
