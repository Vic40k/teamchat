"""Team chat for SandboxGame: one shared chat for Viktor and the agents.

A message that names an agent (@Claude, @Codex, @all ...) runs that agent headless
in its own persistent session; its answer is posted back into the chat.
Agents may read the project; where they may write is set per chat (own folder,
TeamFolder or the whole project; default_write in the config).

Independent chats: each has its own history and its own agent sessions, so an
agent in one chat knows nothing of another.

Run:  <UE python> teamchat.py   then open http://127.0.0.1:8765
Stdlib only. Data in ./data/chats/<id>/ (meta.json, messages.jsonl, state.json), not in git.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
CHATS = os.path.join(DATA, "chats")
CONFIG = os.path.join(HERE, "config.json")

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8765,
    "human": "Viktor",
    "project_dir": "D:/UnrealProjects/SandboxGame",
    # Agent-to-agent mentions in a row before the chat waits for the human.
    "max_hops": 3,
    "timeout_s": 900,
    # Messages handed to an agent that joins with an empty session.
    "first_context": 40,
    # Where agents may write in a new chat: "own" (own_dir), "team" (TeamFolder), "project".
    "default_write": "team",
    "agents": {
        # own_dir: the only folder the agent may write (relative to project_dir).
        # models: choices offered per chat ("" = the CLI's own default). Codex reads its
        # list from ~/.codex/models_cache.json when none is given here.
        "Claude": {"kind": "claude", "enabled": True, "aliases": ["claude", "клод"], "exe": "",
                   "own_dir": "TeamFolder/ClaudeFolder",
                   "models": ["opus", "sonnet", "haiku", "claude-fable-5-1", "claude-opus-5-5",
                              "claude-sonnet-5-5", "claude-haiku-5-5"],
                   "efforts": ["low", "medium", "high", "xhigh", "max"]},
        "Codex": {"kind": "codex", "enabled": True, "aliases": ["codex", "кодекс"], "exe": "",
                  "own_dir": "TeamFolder/CodexFolder"},
        # Kimi Code CLI over ACP; models from ~/.kimi-code/config.toml.
        "Kimi": {"kind": "kimi", "enabled": True, "aliases": ["kimi", "кими"], "exe": "",
                 "own_dir": "TeamFolder/KimiFolder", "efforts": ["low", "high", "max"]},
        "Gemini": {"kind": "none", "enabled": False, "aliases": ["gemini", "гемини"],
                   "own_dir": "TeamFolder/GeminiFolder"},
    },
}

ALL_ALIASES = {"all", "все", "всем"}

# Write scope per chat (the ⚙ panel): label shown in the chat.
WRITE_SCOPES = {"own": "своя папка", "team": "TeamFolder", "project": "весь проект"}


def write_dir(agent, scope):
    """Folder the agent may write, relative to project_dir ("" = the whole project)."""
    return {"own": agent.get("own_dir", ""), "team": "TeamFolder", "project": ""}[scope]


def write_rule(agent, scope):
    if scope == "own":
        return f"Писать можно только в свою личную папку {agent.get('own_dir', '')}"
    where = ("в папку TeamFolder (общие документы и твоя папка " + agent.get("own_dir", "") + ")"
             if scope == "team" else "в любые файлы проекта")
    return (f"Писать можно {where}; общие файлы правь только по правилам "
            "TeamFolder/docs/TEAM_COORDINATION.md (IN_PROGRESS в CHAT.md)")

PREAMBLE = """Ты — {name}, участник командного чата разработки игры SandboxGame (Unreal Engine 5.8, проект {project}).
Участники: {people}. {human} — руководитель проекта (человек), остальные — AI-агенты.
Это чат для обсуждений: архитектура, правила команды, решения. Тема этого чата: «{title}». Правила:
- Отвечай текстом, по-русски, коротко и по делу. Если не согласен с кем-то, скажи прямо и почему.
- Можешь читать любые файлы проекта, чтобы ответить точно. {write_rule}; остальное не меняй, ничего не коммить (коммитит {human}). Права записи могут меняться по ходу чата: смотри системные сообщения. Твои постоянные инструкции: TeamFolder/INSTRUCTIONS_LINKS.md и твой файл инструкций в этой папке.
- Обращение @Имя вызывает этого участника (он прочтёт чат и ответит). Пиши @Имя только когда действительно ждёшь его ответа; просто упоминая кого-то, пиши имя без @.
- Решение по вопросу принимает {human}.
Ниже сообщения чата, которых ты ещё не видел."""


def now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            user = json.load(f)
        agents = user.pop("agents", {})
        cfg.update(user)
        for name, a in agents.items():
            cfg["agents"].setdefault(name, {}).update(a)
    return cfg


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class Store:
    """One chat on disk: append-only message log + per-agent state, one lock."""

    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        self.messages_path = os.path.join(folder, "messages.jsonl")
        self.state_path = os.path.join(folder, "state.json")
        self.lock = threading.Lock()
        self.messages = []
        if os.path.exists(self.messages_path):
            with open(self.messages_path, encoding="utf-8") as f:
                self.messages = [json.loads(l) for l in f if l.strip()]
        self.state = {}
        if os.path.exists(self.state_path):
            with open(self.state_path, encoding="utf-8") as f:
                self.state = json.load(f)

    def add(self, author, text, hop=0, kind="msg"):
        with self.lock:
            msg = {"id": len(self.messages) + 1, "ts": now_ts(), "author": author,
                   "text": text, "hop": hop, "kind": kind}
            self.messages.append(msg)
            with open(self.messages_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
            return msg

    def after(self, msg_id):
        with self.lock:
            return [m for m in self.messages if m["id"] > msg_id]

    def agent_state(self, name):
        with self.lock:
            return dict(self.state.get(name, {}))

    def set_agent_state(self, name, **kw):
        with self.lock:
            self.state.setdefault(name, {}).update(kw)
            write_json(self.state_path, self.state)

    def summary(self):
        with self.lock:
            last = self.messages[-1] if self.messages else None
            return {"count": len(self.messages), "last_ts": last["ts"] if last else ""}


def child_env():
    # When started from inside a Claude Code session, its host variables would
    # redirect a child `claude` to that host; give children a clean environment.
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("CLAUDE") or k == "ANTHROPIC_BASE_URL")}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def find_claude(cfg_exe):
    if cfg_exe:
        return cfg_exe
    exe = shutil.which("claude")
    if exe:
        return exe
    # The native installer's folder (it does not always add itself to PATH).
    native = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe")
    if os.path.exists(native):
        return native
    # Fallback: the CLI bundled with the Claude desktop app (newest version).
    local = os.environ.get("LOCALAPPDATA", "")
    found = glob.glob(os.path.join(local, "Claude-Data", "*", "claude-code", "*", "*", "claude.exe"))
    return max(found, key=os.path.getmtime) if found else None


def find_codex(cfg_exe):
    if cfg_exe:
        return cfg_exe
    exe = shutil.which("codex")
    if exe:
        return exe
    local = os.environ.get("LOCALAPPDATA", "")
    found = glob.glob(os.path.join(local, "OpenAI", "Codex", "bin", "*", "codex.exe"))
    return max(found, key=os.path.getmtime) if found else None


def run_claude(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None):
    exe = find_claude(agent.get("exe"))
    if not exe:
        raise RuntimeError("claude.exe не найден (укажи путь в config.json)")
    # Reads anywhere; Write/Edit only inside wdir (path rules relative to cwd = project).
    wdir = agent["own_dir"] if wdir is None else wdir
    own = ("./" + wdir.strip("/") + "/**") if wdir.strip("/") else "./**"
    cmd = [exe, "-p", "--output-format", "json",
           "--tools", "Read,Grep,Glob,Write,Edit",
           "--allowedTools", "Read", "Grep", "Glob", f"Edit({own})", f"Write({own})",
           "--permission-mode", "default"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if session_id:
        cmd += ["--resume", session_id]
    else:
        session_id = str(uuid.uuid4())
        cmd += ["--session-id", session_id]
    p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", cwd=project, env=child_env(), timeout=timeout)
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError((p.stderr or p.stdout or "нет вывода").strip()[-1500:])
    if out.get("is_error"):
        status = out.get("api_error_status")
        head = f"API {status}: " if status else ""
        raise RuntimeError(head + str(out.get("result") or out)[:1500])
    return out.get("result", "").strip(), out.get("session_id") or session_id


def run_codex(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None):
    exe = find_codex(agent.get("exe"))
    if not exe:
        raise RuntimeError("codex.exe не найден (укажи путь в config.json)")
    fd, last = tempfile.mkstemp(suffix=".txt", prefix="teamchat_codex_")
    os.close(fd)
    try:
        # workspace-write: reads anywhere, writes in the cwd (own_dir, where Codex picks up
        # CodexFolder/AGENTS.md) plus wdir as an extra writable root.
        common = ["--skip-git-repo-check", "--json", "-o", last,
                  "-c", 'sandbox_mode="workspace-write"']
        if wdir is not None and wdir != agent["own_dir"]:
            root = os.path.normpath(os.path.join(project, wdir)).replace("\\", "/")
            common += ["-c", f'sandbox_workspace_write.writable_roots=["{root}"]']
        if model:
            common += ["-m", model]
        if effort:
            common += ["-c", f'model_reasoning_effort="{effort}"']
        project = os.path.join(project, agent["own_dir"])
        if session_id:
            cmd = [exe, "exec", "resume"] + common + [session_id, "-"]
        else:
            cmd = [exe, "exec"] + common + ["-"]
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=project, env=child_env(), timeout=timeout)
        failed = []
        for line in p.stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                session_id = ev["thread_id"]
            elif ev.get("type") == "turn.failed":
                failed.append((ev.get("error") or {}).get("message", "turn failed"))
            elif ev.get("type") == "error" and ev.get("message"):
                failed.append(ev["message"])
        with open(last, encoding="utf-8", errors="replace") as f:
            text = f.read().strip()
        if failed or not text:
            msg = "; ".join(dict.fromkeys(failed)) or (p.stderr or p.stdout or "пустой ответ").strip()
            raise RuntimeError(msg[-1500:])
        return text, session_id
    finally:
        os.remove(last)


def find_kimi(cfg_exe):
    if cfg_exe:
        return cfg_exe
    exe = shutil.which("kimi")
    if exe:
        return exe
    native = os.path.join(os.path.expanduser("~"), ".kimi-code", "bin", "kimi.exe")
    return native if os.path.exists(native) else None


def kimi_may_run(own_dir, tool_call, root_dir=None):
    """Answer to Kimi's permission request: reads anywhere, Write/Edit only inside root_dir
    (default own_dir).

    Kimi Code has no write sandbox, but over ACP in "default" mode it asks the client before
    every write and command. The request carries only display text such as
    "Requesting approval to Writing <path>" (path relative to the cwd = own_dir or absolute).
    Anything not understood is refused.
    """
    title = tool_call.get("title", "")
    if title in ("Read", "Grep", "Glob"):
        return True
    if title not in ("Write", "Edit"):
        return False  # Bash, subagents, cron, ... : a discussion chat does not need them
    texts = [c.get("content", {}).get("text", "") for c in tool_call.get("content", [])
             if isinstance(c, dict) and isinstance(c.get("content"), dict)]
    paths = [m.group(1).strip() for t in texts
             for m in [re.match(r"Requesting approval to \S+ (.+)$", t or "", re.S)] if m]
    if len(paths) != 1:
        return False
    root = os.path.join(os.path.normcase(os.path.abspath(root_dir or own_dir)), "")
    path = os.path.normcase(os.path.abspath(os.path.join(own_dir, paths[0])))
    return path.startswith(root)


def run_kimi(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None):
    """Kimi Code CLI over ACP (`kimi acp`, JSON-RPC on stdio), one process per call."""
    exe = find_kimi(agent.get("exe"))
    if not exe:
        raise RuntimeError("kimi.exe не найден (поставь Kimi Code CLI или укажи путь в config.json)")
    own = os.path.normpath(os.path.join(project, agent["own_dir"]))
    root = os.path.normpath(os.path.join(project, agent["own_dir"] if wdir is None else wdir))
    p = subprocess.Popen([exe, "acp"], cwd=own, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, encoding="utf-8", errors="replace", env=child_env())
    lock = threading.Lock()
    replies = {}
    done = threading.Condition(lock)
    chunks = []
    collect = [False]  # session/load replays the history: keep only the answer to this prompt
    stderr = []

    def send(obj):
        p.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        p.stdin.flush()

    def reader():
        for line in p.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if "method" in m and "id" in m:  # a request from Kimi
                if m["method"] == "session/request_permission":
                    params = m.get("params", {})
                    kind = "allow_once" if kimi_may_run(own, params.get("toolCall", {}), root) else "reject_once"
                    opts = params.get("options", [])
                    opt = next((o["optionId"] for o in opts if o.get("kind") == kind), None)
                    if opt is None:
                        result = {"outcome": {"outcome": "cancelled"}}
                    else:
                        result = {"outcome": {"outcome": "selected", "optionId": opt}}
                    send({"jsonrpc": "2.0", "id": m["id"], "result": result})
                else:
                    send({"jsonrpc": "2.0", "id": m["id"],
                          "error": {"code": -32601, "message": "not supported by teamchat"}})
            elif m.get("method") == "session/update":
                up = m.get("params", {}).get("update", {})
                if collect[0] and up.get("sessionUpdate") == "tool_call":
                    chunks.clear()  # narration before a tool call; the answer is the last message
                elif collect[0] and up.get("sessionUpdate") == "agent_message_chunk":
                    c = up.get("content", {})
                    if c.get("type") == "text":
                        chunks.append(c.get("text", ""))
            elif "id" in m:
                with lock:
                    replies[m["id"]] = m
                    done.notify_all()
        with lock:
            replies["eof"] = True
            done.notify_all()

    next_id = [0]
    deadline = time.time() + timeout

    def call(method, params):
        next_id[0] += 1
        rid = next_id[0]
        send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        with lock:
            while rid not in replies and "eof" not in replies:
                left = deadline - time.time()
                if left <= 0:
                    raise subprocess.TimeoutExpired("kimi acp", timeout)
                done.wait(left)
            r = replies.get(rid)
        if r is None:
            raise RuntimeError("Kimi завершился: " + "".join(stderr).strip()[-1500:])
        if "error" in r:
            e = r["error"]
            raise RuntimeError(f"{method}: {e.get('message', '')} {e.get('data', '') or ''}".strip()[:1500])
        return r.get("result", {})

    threading.Thread(target=reader, daemon=True).start()
    threading.Thread(target=lambda: stderr.extend(p.stderr), daemon=True).start()
    try:
        call("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        if session_id:
            call("session/load", {"sessionId": session_id, "cwd": own, "mcpServers": []})
        else:
            session_id = call("session/new", {"cwd": own, "mcpServers": []})["sessionId"]
        # "mode" stays "default" (asks before writes); model and thinking per chat.
        for config_id, value in (("model", model), ("thinking", effort)):
            if value:
                call("session/set_config_option", {"sessionId": session_id,
                                                    "configId": config_id, "value": value})
        collect[0] = True
        r = call("session/prompt", {"sessionId": session_id,
                                    "prompt": [{"type": "text", "text": prompt}]})
        text = "".join(chunks).strip()
        if not text:
            raise RuntimeError(f"пустой ответ (stopReason: {r.get('stopReason')})")
        return text, session_id
    finally:
        try:
            p.stdin.close()
            p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()


def kimi_models():
    # Model aliases from Kimi Code's own config (shared with the Kimi Code app).
    try:
        with open(os.path.join(os.path.expanduser("~"), ".kimi-code", "config.toml"), encoding="utf-8") as f:
            return re.findall(r'^\[models\."([^"]+)"\]', f.read(), re.M)
    except OSError:
        return []


RUNNERS = {"claude": run_claude, "codex": run_codex, "kimi": run_kimi}


def codex_cache():
    try:
        with open(os.path.join(os.path.expanduser("~"), ".codex", "models_cache.json"),
                  encoding="utf-8") as f:
            return [m for m in json.load(f).get("models", []) if m.get("visibility") == "list"]
    except (OSError, ValueError, AttributeError):
        return []


def model_choices(agent):
    if agent.get("models"):
        return list(agent["models"])
    if agent.get("kind") == "codex":
        return [m["slug"] for m in codex_cache() if m.get("slug")]
    if agent.get("kind") == "kimi":
        return kimi_models()
    return []


def effort_choices(agent):
    if agent.get("efforts"):
        return list(agent["efforts"])
    if agent.get("kind") == "codex":
        levels = []
        for m in codex_cache():
            for lv in m.get("supported_reasoning_levels", []):
                if lv.get("effort") and lv["effort"] not in levels:
                    levels.append(lv["effort"])
        return levels
    return []


class Room:
    """One independent chat: its own history, agent sessions and worker threads."""

    def __init__(self, hub, chat_id, meta):
        self.hub = hub
        self.cfg = hub.cfg
        self.id = chat_id
        self.meta = meta
        self.store = Store(os.path.join(CHATS, chat_id))
        self.status = {n: {"state": "idle", "since": now_ts()} for n in hub.enabled}
        self.pending = {}
        self.lock = threading.Lock()

    def trigger(self, name):
        with self.lock:
            if name not in self.pending:  # worker per (chat, agent), started on first call
                self.pending[name] = threading.Event()
                threading.Thread(target=self.worker, args=(name,), daemon=True).start()
            self.pending[name].set()

    def post(self, author, text, hop=0):
        msg = self.store.add(author, text, hop)
        targets = self.hub.mentions(text) - {author}
        if not targets:
            return msg
        if hop >= self.cfg["max_hops"]:
            self.store.add("system", f"Агенты обратились друг к другу {hop} раз подряд, "
                           f"жду {self.cfg['human']}.", hop, kind="system")
            return msg
        for name in sorted(targets):
            if name in self.hub.enabled:
                self.trigger(name)
            else:
                self.store.add("system", f"{name} пока не подключён к чату.", hop, kind="system")
        return msg

    def worker(self, name):
        agent = self.cfg["agents"][name]
        runner = RUNNERS[agent["kind"]]
        while True:
            self.pending[name].wait()
            self.pending[name].clear()
            st = self.store.agent_state(name)
            session = st.get("session_id")
            seen = st.get("last_seen", 0)
            new = [m for m in self.store.after(seen) if m["author"] != name]
            if not new:
                continue
            if not session:
                new = new[-self.cfg["first_context"]:]
            hop = 1 + max((m["hop"] for m in new if name in self.hub.mentions(m["text"])), default=0)
            last_id = new[-1]["id"]
            lines = [f"[{m['id']}] {m['author']} ({m['ts']}): {m['text']}" for m in new]
            prompt = "\n\n".join(lines)
            if not session:
                people = ", ".join([self.cfg["human"]] + list(self.cfg["agents"]))
                prompt = PREAMBLE.format(name=name, project=self.cfg["project_dir"], people=people,
                                         human=self.cfg["human"], title=self.meta["title"],
                                         write_rule=write_rule(agent, self.write_scope())) + "\n\n" + prompt
            self.status[name] = {"state": "thinking", "since": now_ts()}
            model = self.meta.get("models", {}).get(name, "")
            effort = self.meta.get("efforts", {}).get(name, "")
            try:
                text, session = runner(agent, prompt, session, self.cfg["project_dir"],
                                       self.cfg["timeout_s"], model, effort,
                                       write_dir(agent, self.write_scope()))
                self.store.set_agent_state(name, session_id=session, last_seen=last_id)
                self.status[name] = {"state": "idle", "since": now_ts()}
                self.post(name, text, hop)
            except subprocess.TimeoutExpired:
                self.status[name] = {"state": "error", "since": now_ts()}
                self.store.add("system", f"{name}: нет ответа за {self.cfg['timeout_s']} с, вызов прерван.",
                               hop, kind="system")
            except Exception as e:  # noqa: BLE001 - every failure goes into the chat
                self.status[name] = {"state": "error", "since": now_ts()}
                self.store.add("system", f"{name}: ошибка: {e}", hop, kind="system")

    def write_scope(self):
        scope = self.meta.get("write") or self.cfg.get("default_write", "own")
        return scope if scope in WRITE_SCOPES else "own"

    def info(self):
        busy = any(s["state"] == "thinking" for s in self.status.values())
        return dict(id=self.id, title=self.meta["title"], created=self.meta["created"],
                    busy=busy, models=self.meta.get("models", {}),
                    efforts=self.meta.get("efforts", {}), write=self.write_scope(),
                    **self.store.summary())


class Hub:
    """All chats: loads data/chats/*, creates and renames them."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.enabled = [n for n, a in cfg["agents"].items()
                        if a.get("enabled") and a.get("kind") in RUNNERS]
        self.alias = {}
        for name, a in cfg["agents"].items():
            for al in [name.lower()] + [x.lower() for x in a.get("aliases", [])]:
                self.alias[al] = name
        os.makedirs(CHATS, exist_ok=True)
        self.migrate_single_chat()
        self.rooms = {}
        for chat_id in sorted(os.listdir(CHATS)):
            meta_path = os.path.join(CHATS, chat_id, "meta.json")
            if os.path.exists(meta_path):
                with open(meta_path, encoding="utf-8") as f:
                    self.rooms[chat_id] = Room(self, chat_id, json.load(f))
        if not self.rooms:
            self.create("Общий")

    def migrate_single_chat(self):
        # Before independent chats the one history lived in data/ itself.
        old = os.path.join(DATA, "messages.jsonl")
        if not os.path.exists(old):
            return
        folder = os.path.join(CHATS, "general")
        os.makedirs(folder, exist_ok=True)
        for name in ("messages.jsonl", "state.json"):
            if os.path.exists(os.path.join(DATA, name)):
                os.replace(os.path.join(DATA, name), os.path.join(folder, name))
        write_json(os.path.join(folder, "meta.json"), {"title": "Общий", "created": now_ts()})

    def mentions(self, text):
        names = set()
        for m in re.finditer(r"@(\w+)", text):
            word = m.group(1).lower()
            if word in ALL_ALIASES:
                names.update(self.enabled)
            elif word in self.alias:
                names.add(self.alias[word])
        return names

    def create(self, title):
        with self.lock:
            chat_id = time.strftime("%Y%m%d-%H%M%S")
            while chat_id in self.rooms:
                chat_id += "x"
            meta = {"title": title, "created": now_ts()}
            os.makedirs(os.path.join(CHATS, chat_id), exist_ok=True)
            write_json(os.path.join(CHATS, chat_id, "meta.json"), meta)
            room = self.rooms[chat_id] = Room(self, chat_id, meta)
            return room

    def rename(self, chat_id, title):
        room = self.rooms[chat_id]
        room.meta["title"] = title
        write_json(os.path.join(CHATS, chat_id, "meta.json"), room.meta)
        return room

    def set_settings(self, chat_id, models, efforts, write=None):
        room = self.rooms[chat_id]
        if write in WRITE_SCOPES and write != room.write_scope():
            room.meta["write"] = write
            rule = {"own": "только своя папка (TeamFolder/<Имя>Folder)",
                    "team": "вся папка TeamFolder, общие файлы по TEAM_COORDINATION.md",
                    "project": "весь проект, общие файлы по TEAM_COORDINATION.md"}[write]
            room.store.add("system", f"Права записи для всех агентов: {rule}.", 0, kind="system")
        for key, values, label in (("models", models, "модель"), ("efforts", efforts, "глубина рассуждений")):
            old = room.meta.get(key, {})
            new = {n: (v or "").strip() for n, v in values.items() if n in self.enabled}
            new = {n: v for n, v in new.items() if v}
            room.meta[key] = new
            for n in self.enabled:
                if old.get(n, "") != new.get(n, ""):
                    room.store.add("system", f"{n}: {label} {new.get(n) or 'по умолчанию'}.", 0, kind="system")
        write_json(os.path.join(CHATS, chat_id, "meta.json"), room.meta)
        return room

    def delete(self, chat_id):
        # Not erased: moved to data/deleted/, so a chat deleted by mistake can be restored by hand.
        with self.lock:
            room = self.rooms[chat_id]
            if any(s["state"] == "thinking" for s in room.status.values()):
                raise RuntimeError("агенты ещё отвечают в этом чате, удали после ответа")
            del self.rooms[chat_id]
            trash = os.path.join(DATA, "deleted")
            os.makedirs(trash, exist_ok=True)
            dest = os.path.join(trash, chat_id)
            while os.path.exists(dest):
                dest += "x"
            os.replace(os.path.join(CHATS, chat_id), dest)
            empty = not self.rooms
        if empty:
            self.create("Общий")

    def list(self):
        rooms = [r.info() for r in list(self.rooms.values())]
        return sorted(rooms, key=lambda r: r["last_ts"] or r["created"], reverse=True)


def make_handler(hub):
    page = os.path.join(HERE, "index.html")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def query(self):
            q = urllib.parse.urlparse(self.path)
            return q.path, {k: v[0] for k, v in urllib.parse.parse_qs(q.query).items()}

        def do_GET(self):
            path, q = self.query()
            if path in ("/", "/index.html"):
                with open(page, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/chats":
                self.send_json({"chats": hub.list(), "human": hub.cfg["human"],
                                "agents": {n: n in hub.enabled for n in hub.cfg["agents"]},
                                "models": {n: model_choices(hub.cfg["agents"][n]) for n in hub.enabled},
                                "efforts": {n: effort_choices(hub.cfg["agents"][n]) for n in hub.enabled},
                                "write_scopes": WRITE_SCOPES})
            elif path == "/api/messages":
                room = hub.rooms.get(q.get("chat", ""))
                if not room:
                    return self.send_json({"error": "no such chat"}, 404)
                after = int(q.get("after", "0") or 0)
                self.send_json({"messages": room.store.after(after), "status": room.status})
            else:
                self.send_json({"error": "not found"}, 404)

        def do_POST(self):
            path, _ = self.query()
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if path in ("/api/chats/delete", "/api/chats/models"):
                if data.get("id") not in hub.rooms:
                    return self.send_json({"error": "no such chat"}, 404)
                try:
                    if path.endswith("delete"):
                        hub.delete(data["id"])
                        return self.send_json({"ok": True})
                    return self.send_json(hub.set_settings(data["id"], data.get("models", {}),
                                                           data.get("efforts", {}),
                                                           data.get("write")).info())
                except RuntimeError as e:
                    return self.send_json({"error": str(e)}, 409)
            if path == "/api/chats":
                title = (data.get("title") or "").strip()
                if not title:
                    return self.send_json({"error": "empty title"}, 400)
                if data.get("id"):
                    if data["id"] not in hub.rooms:
                        return self.send_json({"error": "no such chat"}, 404)
                    return self.send_json(hub.rename(data["id"], title).info())
                return self.send_json(hub.create(title).info())
            if path == "/api/send":
                room = hub.rooms.get(data.get("chat", ""))
                text = (data.get("text") or "").strip()
                if not room or not text:
                    return self.send_json({"error": "no chat or empty text"}, 400)
                return self.send_json(room.post(hub.cfg["human"], text, 0))
            self.send_json({"error": "not found"}, 404)

    return Handler


def main():
    cfg = load_config()
    hub = Hub(cfg)
    server = ThreadingHTTPServer((cfg["host"], cfg["port"]), make_handler(hub))
    print(f"Team chat: http://{cfg['host']}:{cfg['port']}  "
          f"(agents: {', '.join(hub.enabled) or 'none'}, chats: {len(hub.rooms)})")
    sys.stdout.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
