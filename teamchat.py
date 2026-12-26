"""Team chat: one shared chat for a developer and AI coding agents.

A message that names an agent (@Claude, @Codex, @all ...) runs that agent headless
in its own persistent session; its answer is posted back into the chat.
Candidates (agents on trial, "candidate": true) are not in @all: @candidates calls them.
Agents may read the project; where they may write is set per chat (own folder,
the team folder or the whole project; default_write in the config).

Independent chats: each has its own history and its own agent sessions, so an
agent in one chat knows nothing of another.

Run:  python teamchat.py   (opens http://127.0.0.1:8765; without config.json a setup page comes first)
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
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
REJECTS_LOG = os.path.join(DATA, "permission_rejects.log")  # refused agent permission requests, one tab-separated line each
CHATS = os.path.join(DATA, "chats")
CONFIG = os.path.join(HERE, "config.json")

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8765,
    # Filled by the setup page on the first start (config.json); the chat does not start without them.
    "human": "",
    "project_dir": "",
    # Shared folder of the team inside the project: the "team" write scope.
    "team_dir": "TeamChat",
    # Optional: the team's rules document (relative to project_dir), named in the agents' instructions.
    "rules_doc": "",
    # Optional: the agents' instruction text (a list of lines) instead of PREAMBLE; same {placeholders}.
    "preamble": [],
    # Optional: texts for shell on / off (shown to agents and as a system message).
    "shell_on_text": "",
    "shell_off_text": "",
    # Runaway guards between two human messages (raised 2026-12-01 for a team of five; 3 hops cut an
    # interview at "question - answer - follow-up"): depth of an agent-to-agent reply chain, and the
    # number of agent replies in all (one message may call several agents, so width matters too).
    "max_hops": 6,
    "max_replies": 15,
    # An agent call ends after timeout_s seconds of silence (no step, no output line) or after
    # max_run_s seconds in all; a working agent prints a line per step.
    "timeout_s": 900,
    "max_run_s": 7200,
    # Messages handed to an agent that joins with an empty session.
    "first_context": 40,
    # Where agents may write in a new chat: "own" (own_dir), "team" (team_dir), "project".
    "default_write": "own",
    # Shell commands (Bash) for Claude and Kimi in a new chat; switched per chat in ⚙.
    "default_shell": False,
    "agents": {
        # own_dir: the only folder the agent may write (relative to project_dir).
        # models: choices offered per chat ("" = the CLI's own default). Without a list here the chat asks
        # the agent's own sources: Claude ~/.claude.json, Codex ~/.codex/models_cache.json, Kimi its config.toml,
        # Gemini the API with the key (cached a day), Grok ~/.grok/models_cache.json.
        "Claude": {"kind": "claude", "enabled": True, "aliases": ["claude", "клод"], "exe": "",
                   "own_dir": "TeamChat/Claude",
                   # `claude setup-token` saved here (relative to this folder); no file = the CLI's own login.
                   "token_file": "secrets/claude_oauth_token.txt",
                   "efforts": ["low", "medium", "high", "xhigh", "max"]},
        "Codex": {"kind": "codex", "enabled": True, "aliases": ["codex", "кодекс"], "exe": "",
                  "own_dir": "TeamChat/Codex"},
        # Kimi Code CLI over ACP; models from ~/.kimi-code/config.toml.
        "Kimi": {"kind": "kimi", "enabled": True, "aliases": ["kimi", "кими"], "exe": "",
                 "own_dir": "TeamChat/Kimi", "efforts": ["low", "high", "max"]},
        # Gemini CLI over ACP with an API key (Google refuses the CLI a personal login);
        # api_key_file (relative to this folder, or absolute) is never shown; GEMINI_API_KEY works too.
        "Gemini": {"kind": "gemini", "enabled": True,
                   "aliases": ["gemini", "гемини", "джемини", "джем"], "exe": "",
                   "own_dir": "TeamChat/Gemini",
                   "api_key_file": "secrets/gemini_api_key.txt"},
        # "candidate": True = on trial: not in @all (@candidates calls them), writes at most to its own folder.
        # "active": False = frozen: stays listed, does not answer. Switched in ⚙ (data/active.json wins).
        # Grok Build CLI (`grok -p`, streaming-json); models from ~/.grok/models_cache.json.
        "Grok": {"kind": "grok", "enabled": True, "aliases": ["grok", "грок"],
                 "exe": "", "own_dir": "TeamChat/Grok"},
        # Qwen Code over ACP (a Gemini CLI fork), subscription login of the Qwen Code Desktop app (~/.qwen).
        "Qwen": {"kind": "qwen", "enabled": True, "aliases": ["qwen", "квен"],
                 "exe": "", "own_dir": "TeamChat/Qwen", "models": ["qwen4-max"]},
    },
}

ALL_ALIASES = {"all", "все", "всем"}
CANDIDATE_ALIASES = {"candidates", "кандидаты", "кандидатам", "кандидатов"}

# Write scope per chat (the ⚙ panel); the label of "team" is the config's team_dir.
WRITE_SCOPES = {"own": "своя папка", "team": "общая папка", "project": "весь проект"}


def scope_labels(cfg):
    return dict(WRITE_SCOPES, team=cfg.get("team_dir") or WRITE_SCOPES["team"])


def agent_scope(agent, scope):
    # A candidate never gets more than its own folder.
    return "own" if agent.get("candidate") else scope


def write_dir(agent, scope, cfg):
    """Folder the agent may write, relative to project_dir ("" = the whole project)."""
    scope = agent_scope(agent, scope)
    return {"own": agent.get("own_dir", ""), "team": cfg.get("team_dir", ""), "project": ""}[scope]


def write_rule(agent, scope, cfg):
    if agent.get("candidate"):
        return (f"Ты кандидат на испытательном сроке: писать можно только в свою личную папку "
                f"{agent.get('own_dir', '')}, общие файлы и файлы проекта не меняй")
    if scope == "own":
        return f"Писать можно только в свою личную папку {agent.get('own_dir', '')}"
    where = (f"в общую папку {cfg.get('team_dir', '')} (общие документы и твоя папка {agent.get('own_dir', '')})"
             if scope == "team" else "в любые файлы проекта")
    rules = cfg.get("rules_doc")
    return f"Писать можно {where}" + (f"; общие файлы правь только по правилам {rules}" if rules else "")


SHELL_ON = "Команды (Bash) разрешены. Они не ограничены папкой записи: сам держись её. Без просьбы человека ничего не коммить и не пушить"
SHELL_OFF = "Команд (Bash) нет, ничего не коммить"


def shell_text(cfg, on):
    return (cfg.get("shell_on_text") or SHELL_ON) if on else (cfg.get("shell_off_text") or SHELL_OFF)


def tz_now():
    z = time.strftime("%z")  # "+0500"
    return f"{now_ts()} UTC{z[:3]}:{z[3:]}" if len(z) == 5 else now_ts()

PREAMBLE = """Ты — {name}, участник командного чата разработки (проект {project}).
Участники: {people}. {human} — руководитель проекта (человек), остальные — AI-агенты.{candidates}
Это чат для обсуждений: архитектура, правила команды, решения. Тема этого чата: «{title}». Правила:
- Отвечай текстом, по-русски, коротко и по делу. Если не согласен с кем-то, скажи прямо и почему.
- Можешь читать любые файлы проекта, чтобы ответить точно. {write_rule}; остальное не меняй. {shell_rule}. Права записи и команд могут меняться по ходу чата: смотри системные сообщения.
- Обращение @Имя вызывает этого участника (он прочтёт чат и ответит), @all — всю команду, @кандидаты — кандидатов. Пиши @Имя только когда действительно ждёшь его ответа; просто упоминая кого-то, пиши имя без @.
- Решение по вопросу принимает {human}.
- Картинки: путь к файлу .png/.jpg/.webp/.gif/.bmp в сообщении — это изображение; чтобы увидеть его, открой файл своим инструментом чтения файлов. Свою картинку показывай полным путём к файлу в проекте отдельной строкой: чат покажет её.
Ниже сообщения чата, которых ты ещё не видел."""

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".bmp": "image/bmp"}
# An image path in a message: absolute (D:/... or D:\...) or relative to the project (folder/.../x.png).
IMAGE_PATH = re.compile(r"(?<![\w/:.\\-])(?:[A-Za-z]:[\\/]|\b[\w.-]+[\\/])"
                        r"[^\s`'\"<>|*?]+?\.(?:png|jpe?g|gif|webp|bmp)\b", re.I)
MAX_UPLOAD = 25 * 1024 * 1024
# The CLIs delete old sessions by themselves (Claude Code after 30 days by default). Their words for a missing
# session: Claude, Codex, Kimi, Gemini, Qwen (measured 2026-12-14). The chat then starts a new session.
SESSION_LOST = re.compile(r"No conversation found with session ID|no rollout found for thread|Unknown sessionId"
                          r"|Invalid session identifier|Resource not found: session:", re.I)


def now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def configured(cfg):
    return bool(cfg.get("human") and cfg.get("project_dir") and os.path.isdir(cfg["project_dir"]))


def secret_path(path):
    """A key / token file of the config: absolute, or relative to this tool's folder."""
    return path if os.path.isabs(path) else os.path.join(HERE, path)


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


def short(text, n=110):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def rel(path, project):
    """A path as shown in the progress line: relative to the project when inside it."""
    try:
        r = os.path.relpath(path, project)
        return path if r.startswith("..") else r.replace("\\", "/")
    except ValueError:
        return path


def unwrap_shell(command):
    # Codex runs `"...powershell.exe" -Command "<cmd>"`: show just <cmd>.
    m = re.match(r'^"?[^"]*?(?:powershell|pwsh|cmd|bash)(?:\.exe)?"?\s+(?:-Command|/c|-lc|-c)\s+(.*)$',
                 command, re.I | re.S)
    cmd = m.group(1) if m else command
    return cmd[1:-1] if len(cmd) > 1 and cmd[0] == cmd[-1] == '"' else cmd


class AgentTimeout(subprocess.TimeoutExpired):
    """A call cut by the chat: silent=True after `idle` seconds without a line from the agent,
    False when the whole call passed `total` seconds."""

    def __init__(self, cmd, seconds, silent):
        super().__init__(cmd, seconds)
        self.silent = silent


class Watch:
    """Time limits of one agent call. timeout is (idle, total) seconds or one number for both.
    An agent at work prints a line per step, so only silence or the overall cap ends a call
    (a plain 900 s cap cut Claude mid-task while it was working, 2026-12-26)."""

    def __init__(self, timeout):
        self.idle, self.total = timeout if isinstance(timeout, (tuple, list)) else (timeout, timeout)
        self.start = self.last = time.time()

    def touch(self):
        self.last = time.time()

    def left(self):
        """Seconds until a limit; <= 0 when one is passed."""
        now = time.time()
        return min(self.last + self.idle, self.start + self.total) - now

    def expired(self, cmd):
        silent = time.time() < self.start + self.total
        return AgentTimeout(cmd, self.idle if silent else self.total, silent)


def stream_process(cmd, stdin_text, cwd, timeout, on_line, env=None):
    """Run cmd, feed stdin_text, call on_line for every stdout line as it arrives.

    Returns (stdout, stderr); raises AgentTimeout after `timeout` (see Watch)."""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env or child_env())
    out, err, killed = [], [], []
    watch = Watch(timeout)
    finished = threading.Event()

    def feed():
        try:
            p.stdin.write(stdin_text)
            p.stdin.close()
        except OSError:
            pass

    def read_err():
        for line in p.stderr:
            err.append(line)
            watch.touch()

    def guard():
        while not finished.wait(min(max(watch.left(), 0.05), 1.0)):
            if watch.left() <= 0:
                killed.append(watch.expired(cmd[0]))
                p.kill()
                return

    threading.Thread(target=feed, daemon=True).start()
    threading.Thread(target=read_err, daemon=True).start()
    threading.Thread(target=guard, daemon=True).start()
    try:
        for line in p.stdout:
            watch.touch()
            out.append(line)
            try:
                on_line(line)
            except Exception:  # noqa: BLE001 - a progress glitch must not lose the answer
                pass
        p.wait()
    finally:
        finished.set()
    if killed:
        raise killed[0]
    return "".join(out), "".join(err)


def describe_tool(name, inp, project):
    """One line for a tool call: Read/Edit/Write path, Bash command, Grep pattern ..."""
    inp = inp if isinstance(inp, dict) else {}
    verbs = {"Read": "читает", "Edit": "правит", "Write": "пишет", "Grep": "ищет", "Glob": "ищет файлы",
             "Bash": "выполняет"}
    arg = (inp.get("file_path") or inp.get("command") or inp.get("pattern") or inp.get("path") or "")
    if inp.get("file_path"):
        arg = rel(arg, project)
    return short(f"{verbs.get(name, name)} {arg}".strip())


def run_claude(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None,
               shell=False, progress=None):
    exe = find_claude(agent.get("exe"))
    if not exe:
        raise RuntimeError("claude.exe не найден (укажи путь в config.json)")
    # Reads anywhere; Write/Edit only inside wdir. The rule is ABSOLUTE ("//d/path/**"): a
    # relative "./x/**" follows the Bash cwd, so after a `cd` inside the project it pointed
    # elsewhere and denied writes that were allowed (measured 2026-11-07).
    wdir = agent["own_dir"] if wdir is None else wdir
    full = os.path.abspath(os.path.join(project, wdir)).replace("\\", "/")
    drive, rest = os.path.splitdrive(full)
    full = ("//" + drive.rstrip(":").lower() + rest) if drive else "/" + full
    own = full.rstrip("/") + "/**"
    tools = "Read,Grep,Glob,Write,Edit" + (",Bash" if shell else "")
    cmd = [exe, "-p", "--output-format", "stream-json", "--verbose", "--tools", tools,
           "--allowedTools", "Read", "Grep", "Glob", f"Edit({own})", f"Write({own})"]
    # Bash is not sandboxed on Windows: with shell on, commands are not limited to wdir.
    cmd += (["Bash"] if shell else []) + ["--permission-mode", "default"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if session_id:
        cmd += ["--resume", session_id]
    else:
        session_id = str(uuid.uuid4())
        cmd += ["--session-id", session_id]
    final = {}

    def on_line(line):
        ev = json.loads(line)
        if ev.get("type") == "result":
            final.update(ev)
        elif ev.get("type") == "assistant" and progress:
            for b in (ev.get("message") or {}).get("content") or []:
                if b.get("type") == "tool_use":
                    progress(describe_tool(b.get("name", ""), b.get("input"), project))
                elif b.get("type") == "text" and b.get("text", "").strip():
                    progress(short(b["text"]))

    # Long-lived login: a token from `claude setup-token` in token_file is passed as
    # CLAUDE_CODE_OAUTH_TOKEN, so the chat no longer depends on the CLI's own login, which expires.
    env, token = child_env(), ""
    if agent.get("token_file"):
        try:
            with open(secret_path(agent["token_file"]), encoding="utf-8-sig") as f:
                token = f.read().strip()
        except OSError:
            pass
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    hide = (lambda t: t.replace(token, "<token>")) if token else (lambda t: t)
    stdout, stderr = stream_process(cmd, prompt, project, timeout, on_line, env)
    out = final
    if not out:
        raise RuntimeError(hide((stderr or stdout or "нет вывода").strip()[-1500:]))
    if out.get("is_error"):
        status = out.get("api_error_status")
        head = f"API {status}: " if status else ""
        raise RuntimeError(hide(head + str(out.get("result") or "; ".join(map(str, out.get("errors") or [])) or out)[:1500]))
    return out.get("result", "").strip(), out.get("session_id") or session_id


def run_codex(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None,
              shell=False, progress=None):
    exe = find_codex(agent.get("exe"))
    if not exe:
        raise RuntimeError("codex.exe не найден (укажи путь в config.json)")
    fd, last = tempfile.mkstemp(suffix=".txt", prefix="teamchat_codex_")
    os.close(fd)
    try:
        # workspace-write: reads anywhere, writes in the cwd (own_dir, where Codex picks up
        # CodexFolder/AGENTS.md) plus wdir as an extra writable root.
        # Shell on: no sandbox, like Claude/Kimi/Gemini with Bash (the sandbox keeps .git read-only and
        # runs as an offline sandbox account, so git commit/push failed; 2026-11-25). The write area
        # is then a rule in the prompt, not enforced.
        mode = "danger-full-access" if shell else "workspace-write"
        common = ["--skip-git-repo-check", "--json", "-o", last, "-c", f'sandbox_mode="{mode}"']
        if not shell and wdir is not None and wdir != agent["own_dir"]:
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
        def on_line(line):
            if not progress:
                return
            ev = json.loads(line)
            item = ev.get("item") or {}
            kind = item.get("type")
            if ev.get("type") == "item.started" and kind == "command_execution":
                progress(short("выполняет " + unwrap_shell(item.get("command", ""))))
            elif ev.get("type") == "item.completed" and kind in ("agent_message", "reasoning"):
                if item.get("text", "").strip():
                    progress(short(item["text"]))
            elif ev.get("type") == "item.completed" and kind == "file_change":
                paths = [rel(c.get("path", ""), project) for c in item.get("changes", [])]
                progress(short("правит " + ", ".join(paths)))
            elif ev.get("type") == "item.started" and kind in ("mcp_tool_call", "web_search"):
                progress(short(f"{kind}: {item.get('tool') or item.get('query') or ''}"))

        stdout, stderr = stream_process(cmd, prompt, project, timeout, on_line)
        failed = []
        for line in stdout.splitlines():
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
            msg = "; ".join(dict.fromkeys(failed)) or (stderr or stdout or "пустой ответ").strip()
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


REJECT_OUTSIDE = "вне корня"
REJECT_NO_PATH = "путь не распознан"
REJECT_TOOL = "инструмент не разрешён"
REJECT_SHELL = "shell выключен"


def permission_raw(tool_call):
    """The request's own text (title + content blocks), for a log line when no path is found."""
    parts = [tool_call.get("title", "")]
    for c in tool_call.get("content", []):
        if isinstance(c, dict):
            inner = c.get("content")
            parts.append(inner.get("text", "") if isinstance(inner, dict) else c.get("path", ""))
    return " | ".join(x for x in parts if x)


def resolve_path(own, path):
    """A requested path as an absolute normalised path. Git Bash paths (/d/Projects/x) are
    Windows paths (D:/Projects/x): Kimi sends them after a cd in its bash (measured 2026-12-02,
    os.path.abspath turned them into D:\\d\\Projects\\x and the write was refused)."""
    path = path.strip().strip('"').strip("'")
    m = re.match(r"^/([A-Za-z])(/.*)?$", path) if os.name == "nt" else None
    if m:
        path = m.group(1).upper() + ":" + (m.group(2) or "/")
    return os.path.normpath(os.path.abspath(os.path.join(own, path)))


def check_paths(own, paths, root):
    """(allowed, why) for a write to every one of paths, see kimi_may_run."""
    paths = list(dict.fromkeys(p for p in paths if p and p.strip()))
    root = os.path.normpath(os.path.abspath(root))
    if not paths:
        return False, {"reason": REJECT_NO_PATH, "paths": [], "root": root}
    full = list({os.path.normcase(f): f for f in (resolve_path(own, p) for p in paths)}.values())
    top = os.path.join(os.path.normcase(root), "")
    outside = [f for f in full if not os.path.normcase(f).startswith(top)]
    if outside:
        return False, {"reason": REJECT_OUTSIDE, "paths": outside, "root": root}
    return True, {"reason": "", "paths": full, "root": root}


def reject_lines(agent, chat_id, tool_call, why, project):
    """(log line, chat message) for a refused permission request."""
    title = tool_call.get("title") or tool_call.get("kind") or "действие"
    reason = why.get("reason") or "отклонено"
    root = why.get("root") or ""
    paths = why.get("paths") or []
    if paths:
        where = ", ".join(paths)
    elif reason in (REJECT_NO_PATH,) or reason.startswith("ошибка"):
        where = "путь не распознан: " + short(permission_raw(tool_call), 300)
    else:
        where = "-"
    line = "\t".join([now_ts(), agent, chat_id, short(title, 200), where, root, reason])
    show = lambda p: rel(p, project).replace("\\", "/")  # noqa: E731
    if reason == REJECT_OUTSIDE:
        msg = f"{agent}: отклонена запись {', '.join(show(p) for p in paths)} — вне корня записи {show(root)}."
    elif reason == REJECT_NO_PATH:
        msg = f"{agent}: отклонена запись — путь не распознан в запросе «{short(permission_raw(tool_call), 160)}»."
    elif reason == REJECT_SHELL:
        msg = f"{agent}: отклонена команда «{short(title, 120)}» — shell выключен (включается в ⚙)."
    elif reason == REJECT_TOOL:
        msg = f"{agent}: отклонено «{short(title, 120)}» — инструмент не разрешён в чате."
    else:
        msg = f"{agent}: отклонено «{short(title, 120)}» — {reason}."
    return line, msg


def kimi_may_run(own_dir, tool_call, root_dir=None, shell=False):
    """Answer to Kimi's permission request: reads anywhere, Write/Edit only inside root_dir
    (default own_dir). Returns (allowed, why): why = {"reason", "paths", "root"}, reason one of
    the REJECT_* texts ("" when allowed).

    Kimi Code has no write sandbox, but over ACP in "default" mode it asks the client before
    every write and command. The request carries display text such as
    "Requesting approval to Writing <path>" (path relative to the cwd = own_dir, absolute, or a
    Git Bash path /d/...), possibly next to diff blocks with a "path". Anything not understood is refused.
    """
    title = tool_call.get("title", "")
    root = root_dir or own_dir
    if title in ("Read", "Grep", "Glob") or (shell and title == "Bash"):
        return True, {"reason": "", "paths": [], "root": root}
    if title == "Bash":
        return False, {"reason": REJECT_SHELL, "paths": [], "root": root}
    if title not in ("Write", "Edit"):
        return False, {"reason": REJECT_TOOL, "paths": [], "root": root}  # subagents, cron, ...
    paths = []
    for c in tool_call.get("content", []):
        if not isinstance(c, dict):
            continue
        inner = c.get("content")
        if isinstance(inner, dict):
            m = re.match(r"Requesting approval to \S+ (.+)$", inner.get("text", "") or "", re.S)
            if m:
                paths.append(m.group(1))
        elif c.get("type") == "diff":
            paths.append(c.get("path"))
    paths += [x.get("path") for x in tool_call.get("locations", []) if isinstance(x, dict)]
    return check_paths(own_dir, paths, root)


def run_kimi(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None,
             shell=False, progress=None, on_reject=None):
    """Kimi Code CLI over ACP (`kimi acp`, JSON-RPC on stdio), one process per call."""
    exe = find_kimi(agent.get("exe"))
    if not exe:
        raise RuntimeError("kimi.exe не найден (поставь Kimi Code CLI или укажи путь в config.json)")
    own = os.path.normpath(os.path.join(project, agent["own_dir"]))
    root = os.path.normpath(os.path.join(project, agent["own_dir"] if wdir is None else wdir))
    return run_acp("Kimi", [exe, "acp"], own, child_env(),
                   lambda tc: kimi_may_run(own, tc, root, shell), prompt, session_id, timeout,
                   progress, [("model", model), ("thinking", effort)], on_reject)


def run_acp(name, cmd, own, env, may_run, prompt, session_id, timeout, progress, config=(), on_reject=None):
    """One prompt to an ACP agent (JSON-RPC on stdio), one process per call.

    may_run(toolCall) -> (allowed, why) answers the agent's permission requests, on_reject(toolCall, why)
    reports each refusal; config is a list of (configId, value) for session/set_config_option
    (empty values are skipped)."""
    p = subprocess.Popen(cmd, cwd=own, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, encoding="utf-8", errors="replace", env=env)
    lock = threading.Lock()
    replies = {}
    done = threading.Condition(lock)
    chunks = []
    collect = [False]  # session/load replays the history: keep only the answer to this prompt
    last_update = [0.0]
    refused = []  # titles of the actions the chat refused in this call
    stderr = []

    def send(obj):
        p.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        p.stdin.flush()

    def reader():
        for line in p.stdout:
            watch.touch()  # any message, an update or a permission request, means the agent is alive
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if "method" in m and "id" in m:  # a request from the agent
                if m["method"] == "session/request_permission":
                    params = m.get("params", {})
                    if progress:  # the request text names the file or command
                        for c in params.get("toolCall", {}).get("content", []):
                            t = (c.get("content") or {}).get("text", "") if isinstance(c, dict) else ""
                            if t:
                                progress(short(t.replace("Requesting approval to ", "")))
                    tool_call = params.get("toolCall", {})
                    try:
                        allowed, why = may_run(tool_call)
                    except Exception as e:  # noqa: BLE001 - a broken check refuses, never crashes the reader
                        allowed, why = False, {"reason": f"ошибка проверки: {e}", "paths": [], "root": ""}
                    kind = "allow_once" if allowed else "reject_once"
                    if not allowed:
                        refused.append(short(f"{tool_call.get('title') or 'действие'} ({why.get('reason')})", 160))
                        if on_reject:
                            try:
                                on_reject(tool_call, why)
                            except Exception:  # noqa: BLE001 - reporting must not break the answer
                                pass
                    opts = params.get("options", [])
                    opt = next((o["optionId"] for o in opts if o.get("kind") == kind), None)
                    if opt is None:
                        result = {"outcome": {"outcome": "cancelled"}}
                    else:
                        result = {"outcome": {"outcome": "selected", "optionId": opt}}
                    send({"jsonrpc": "2.0", "id": m["id"], "result": result})
                elif m["method"] == "craft/drainMidTurnQueue":
                    # Qwen Code asks for user messages queued mid-turn: there are none. An error
                    # reply made it end the turn without an answer (measured 2026-11-26).
                    send({"jsonrpc": "2.0", "id": m["id"], "result": {}})
                else:
                    send({"jsonrpc": "2.0", "id": m["id"],
                          "error": {"code": -32601, "message": "not supported by teamchat"}})
            elif m.get("method") == "session/update":
                last_update[0] = time.time()
                up = m.get("params", {}).get("update", {})
                if collect[0] and up.get("sessionUpdate") == "tool_call":
                    if progress:  # the narration so far, then the tool
                        if "".join(chunks).strip():
                            progress(short("".join(chunks)))
                        progress(short(up.get("title") or up.get("kind") or "инструмент"))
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
    watch = Watch(timeout)

    def call(method, params):
        next_id[0] += 1
        rid = next_id[0]
        send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        with lock:
            while rid not in replies and "eof" not in replies:
                left = watch.left()
                if left <= 0:
                    raise watch.expired(cmd[0])
                done.wait(min(left, 1.0))  # the reader moves the idle limit without notifying
            r = replies.get(rid)
        if r is None:
            raise RuntimeError(f"{name} завершился: " + "".join(stderr).strip()[-1500:])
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
            # Gemini still streams the replay after answering session/load: wait for quiet.
            start = time.time()
            while time.time() < start + 15 and (time.time() < start + 0.5 or time.time() - last_update[0] < 0.8):
                time.sleep(0.1)
        else:
            session_id = call("session/new", {"cwd": own, "mcpServers": []})["sessionId"]
        # "mode" stays "default" (asks before writes); model and thinking per chat.
        for config_id, value in config:
            if value:
                call("session/set_config_option", {"sessionId": session_id,
                                                    "configId": config_id, "value": value})
        collect[0] = True
        r = call("session/prompt", {"sessionId": session_id,
                                    "prompt": [{"type": "text", "text": prompt}]})
        text = "".join(chunks).strip()
        if not text and refused:
            # Qwen Code ends the whole turn silently when one action is refused (Gemini goes on):
            # say what was refused and ask once for the answer without it (measured 2026-11-26).
            note = ("Чат отклонил по правилам прав: " + "; ".join(dict.fromkeys(refused)) +
                    ". Это не отмена задачи: продолжи без этих действий (пиши только туда, куда разрешено) "
                    "и дай свой ответ в чат.")
            refused.clear()
            chunks.clear()
            r = call("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": note}]})
            text = "".join(chunks).strip()
        if not text:
            # Kimi reports an exhausted quota over ACP only as an empty end_turn (measured 2026-11-09).
            raise RuntimeError(f"пустой ответ (stopReason: {r.get('stopReason')}), возможно, исчерпан лимит")
        return text, session_id
    except subprocess.TimeoutExpired:
        p.kill()  # cut by a limit: the agent is still busy, waiting for it to close gains nothing
        raise
    finally:
        try:
            p.stdin.close()
            p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()


CLAUDE_FALLBACK = ["opus", "sonnet", "haiku"]
GEMINI_FALLBACK = ["auto", "gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-2.5-pro"]
# Not chat models: speech, pictures, music, live audio, agents (the API lists them all).
GEMINI_SKIP = re.compile(r"tts|image|banana|transcribe|robotics|computer-use|live|omni|customtools|antigravity|research", re.I)


def version_key(name):
    """Newest first: compares the numbers in a model id (gemini-4-neon > gemini-3.8-flash)."""
    nums = [-int(x) for x in re.findall(r"\d+", name)][:4]
    return tuple(nums + [0] * (4 - len(nums))), name


def claude_models():
    """Aliases, then the Claude 5+ ids Claude Code knows (its own cache in ~/.claude.json, refreshed by the CLI)."""
    try:
        with open(os.path.join(os.path.expanduser("~"), ".claude.json"), encoding="utf-8") as f:
            known = json.load(f).get("additionalModelCostsCache") or {}
    except (OSError, ValueError):
        known = {}
    ids = [k for k in known if re.fullmatch(r"claude-[a-z]+-\d+(-\d+)?", k) and int(re.findall(r"\d+", k)[0]) >= 5]
    families = ["fable", "opus", "sonnet", "haiku"]
    family = lambda k: families.index(k.split("-")[1]) if k.split("-")[1] in families else len(families)  # noqa: E731
    return CLAUDE_FALLBACK + sorted(ids, key=lambda k: (family(k), version_key(k))) if ids else list(CLAUDE_FALLBACK)


_gemini_fetch = threading.Lock()


def gemini_models(agent):
    """"auto" and the chat models the Gemini API offers this key: a day-old cache in data/, refreshed in the
    background so the page never waits; the built-in list until the first answer."""
    cache = os.path.join(DATA, "gemini_models.json")
    try:
        with open(cache, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    if time.time() - saved.get("fetched", 0) > 86400 and _gemini_fetch.acquire(blocking=False):
        def fetch():
            try:
                try:
                    with open(secret_path(agent.get("api_key_file", "")), encoding="utf-8-sig") as f:
                        key = f.read().strip()
                except OSError:
                    key = ""
                key = key or os.environ.get("GEMINI_API_KEY", "")
                if not key:
                    return
                req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=500",
                                             headers={"x-goog-api-key": key})
                with urllib.request.urlopen(req, timeout=20) as r:
                    models = json.load(r).get("models", [])
                names = [m["name"].split("/")[-1] for m in models
                         if "generateContent" in m.get("supportedGenerationMethods", [])]
                names = [n for n in names if n.startswith("gemini-") and not GEMINI_SKIP.search(n)]
                os.makedirs(DATA, exist_ok=True)
                write_json(cache, {"fetched": time.time(), "models": ["auto"] + sorted(names, key=version_key)})
            except Exception:  # noqa: BLE001 - no network or a bad key: keep the old list, try again later
                pass
            finally:
                _gemini_fetch.release()
        threading.Thread(target=fetch, daemon=True).start()
    return saved.get("models") or list(GEMINI_FALLBACK)


def kimi_models():
    # Model aliases from Kimi Code's own config (shared with the Kimi Code app).
    try:
        with open(os.path.join(os.path.expanduser("~"), ".kimi-code", "config.toml"), encoding="utf-8") as f:
            return re.findall(r'^\[models\."([^"]+)"\]', f.read(), re.M)
    except OSError:
        return []


def find_grok(cfg_exe):
    if cfg_exe:
        return cfg_exe
    exe = shutil.which("grok")
    if exe:
        return exe
    native = os.path.join(os.path.expanduser("~"), ".grok", "bin", "grok.exe")
    return native if os.path.exists(native) else None


def run_grok(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None,
             shell=False, progress=None):
    """Grok Build CLI headless (`grok -p`), NDJSON of ACP updates (--output-format streaming-json)."""
    exe = find_grok(agent.get("exe"))
    if not exe:
        raise RuntimeError("grok.exe не найден (укажи путь в config.json)")
    wdir = agent["own_dir"] if wdir is None else wdir
    root = os.path.abspath(os.path.join(project, wdir)).replace("\\", "/").rstrip("/")
    os.makedirs(root, exist_ok=True)
    fd, pfile = tempfile.mkstemp(suffix=".txt", prefix="teamchat_grok_")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(prompt)
    # dontAsk: reads are built in, Write/Edit only by the allow rules, anything else is denied.
    cmd = [exe, "--prompt-file", pfile, "--output-format", "streaming-json", "--no-auto-update",
           "--permission-mode", "dontAsk", "--allow", f"Write({root}/**)", "--allow", f"Edit({root}/**)",
           "--no-subagents"]
    cmd += ["--allow", "Bash"] if shell else ["--disallowed-tools", "run_terminal_cmd"]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["--effort", effort]
    if session_id:
        cmd += ["--resume", session_id]
    else:
        session_id = str(uuid.uuid4())
        cmd += ["--session-id", session_id]
    chunks, end, errors = [], {}, []

    def on_line(line):
        ev = json.loads(line)
        kind = ev.get("type")
        if kind == "text":
            chunks.append(ev.get("data", ""))
        elif kind == "tool_call":
            if progress:  # the narration so far, then the tool
                if "".join(chunks).strip():
                    progress(short("".join(chunks)))
                inp = ev.get("rawInput") or {}
                arg = str(inp.get("path") or inp.get("file_path") or inp.get("command")
                          or inp.get("pattern") or "")
                progress(short(f"{ev.get('toolName') or ev.get('title') or 'инструмент'} "
                               f"{rel(arg, project) if os.path.isabs(arg) else arg}"))
            chunks.clear()  # narration before a tool call; the answer is the last message
        elif kind == "end":
            end.update(ev)
        elif kind == "error":
            errors.append(ev.get("message", "ошибка"))

    try:
        stdout, stderr = stream_process(cmd, "", project, timeout, on_line)
    finally:
        os.remove(pfile)
    if errors or not end:
        raise RuntimeError(("; ".join(errors) or stderr or stdout or "нет вывода").strip()[-1500:])
    return "".join(chunks).strip(), end.get("sessionId") or session_id


def grok_cache():
    try:
        with open(os.path.join(os.path.expanduser("~"), ".grok", "models_cache.json"), encoding="utf-8") as f:
            return {k: v.get("info", {}) for k, v in json.load(f).get("models", {}).items()
                    if not v.get("info", {}).get("hidden")}
    except (OSError, ValueError, AttributeError):
        return {}


def find_gemini(cfg_exe):
    if cfg_exe:
        return cfg_exe
    for name in ("gemini.cmd", "gemini"):
        exe = shutil.which(name)
        if exe:
            return exe
    npm = os.path.join(os.environ.get("APPDATA", ""), "npm", "gemini.cmd")
    return npm if os.path.exists(npm) else None


def gemini_may_run(own, tool_call, root, shell=False):
    """Gemini's (and Qwen's) permission request: reads anywhere, a command only with shell on, edits
    only when every path (locations + diff paths, absolute or relative to own) is inside root.
    Returns (allowed, why) like kimi_may_run."""
    kind = tool_call.get("kind")
    if kind in ("read", "search", "fetch", "think"):
        return True, {"reason": "", "paths": [], "root": root}
    if kind == "execute":
        return shell, {"reason": "" if shell else REJECT_SHELL, "paths": [], "root": root}
    if kind not in ("edit", "delete", "move"):
        return False, {"reason": REJECT_TOOL, "paths": [], "root": root}
    paths = [x.get("path") for x in tool_call.get("locations", []) if isinstance(x, dict)]
    paths += [c.get("path") for c in tool_call.get("content", []) if isinstance(c, dict) and c.get("type") == "diff"]
    return check_paths(own, paths, root)


def run_gemini(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None,
               shell=False, progress=None, on_reject=None):
    """Gemini CLI over ACP (`gemini --acp`), API key auth in its own CLI home (data/gemini_home),
    so the user's ~/.gemini login (Antigravity) stays untouched."""
    exe = find_gemini(agent.get("exe"))
    if not exe:
        raise RuntimeError("Gemini CLI не найден (npm install -g @google/gemini-cli)")
    try:
        with open(secret_path(agent.get("api_key_file", "")), encoding="utf-8-sig") as f:
            key = f.read().strip()
    except OSError:
        key = ""
    key = key or os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("нет ключа API Gemini (api_key_file в config.json)")
    home = os.path.join(DATA, "gemini_home")
    settings = os.path.join(home, ".gemini", "settings.json")
    if not os.path.exists(settings):
        os.makedirs(os.path.dirname(settings), exist_ok=True)
        write_json(settings, {"security": {"auth": {"selectedType": "gemini-api-key"}}})
    env = child_env()
    env.update(GEMINI_API_KEY=key, GEMINI_CLI_HOME=home)
    own = os.path.normpath(os.path.join(project, agent["own_dir"]))
    os.makedirs(own, exist_ok=True)
    root = os.path.normpath(os.path.join(project, agent["own_dir"] if wdir is None else wdir))
    # cwd = own folder (its GEMINI.md loads), the whole project readable as an extra workspace dir.
    cmd = [exe, "--acp", "--skip-trust", "--include-directories", os.path.normpath(project)]
    if model:
        cmd += ["-m", model]
    try:
        return run_acp("Gemini", cmd, own, env, lambda tc: gemini_may_run(own, tc, root, shell),
                       prompt, session_id, timeout, progress, on_reject=on_reject)
    except RuntimeError as e:
        raise RuntimeError(str(e).replace(key, "<key>"))


def find_qwen(cfg_exe):
    if cfg_exe:
        return cfg_exe
    for name in ("qwen.cmd", "qwen"):
        exe = shutil.which(name)
        if exe:
            return exe
    # The CLI bundled with Qwen Code Desktop.
    app = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Qwen Code Desktop", "runtime", "qwen-code", "bin", "qwen.cmd")
    return app if os.path.exists(app) else None


def run_qwen(agent, prompt, session_id, project, timeout, model="", effort="", wdir=None,
             shell=False, progress=None, on_reject=None):
    """Qwen Code over ACP (`qwen --acp`); a Gemini CLI fork, so the same permission kinds as Gemini.
    Login: the subscription of Qwen Code Desktop in ~/.qwen."""
    exe = find_qwen(agent.get("exe"))
    if not exe:
        raise RuntimeError("Qwen Code не найден (поставь Qwen Code Desktop или укажи путь в config.json)")
    own = os.path.normpath(os.path.join(project, agent["own_dir"]))
    os.makedirs(own, exist_ok=True)
    root = os.path.normpath(os.path.join(project, agent["own_dir"] if wdir is None else wdir))
    # approval "default": every write and command asks the chat. Qwen Code's own default is AUTO, which
    # approves writes inside its workspace (the whole project here) without asking (measured 2026-11-26).
    cmd = [exe, "--acp", "--approval-mode", "default", "--include-directories", os.path.normpath(project)]
    if model:
        cmd += ["-m", model]
    return run_acp("Qwen", cmd, own, child_env(), lambda tc: gemini_may_run(own, tc, root, shell),
                   prompt, session_id, timeout, progress, on_reject=on_reject)


RUNNERS = {"claude": run_claude, "codex": run_codex, "kimi": run_kimi, "grok": run_grok,
           "gemini": run_gemini, "qwen": run_qwen}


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
    if agent.get("kind") == "grok":
        return list(grok_cache())
    if agent.get("kind") == "claude":
        return claude_models()
    if agent.get("kind") == "gemini":
        return gemini_models(agent)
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
    if agent.get("kind") == "grok":
        levels = []
        for info in grok_cache().values():
            for lv in info.get("reasoning_efforts", []):
                if lv.get("id") and lv["id"] not in levels:
                    levels.append(lv["id"])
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
        self.steps = {n: [] for n in hub.enabled}  # progress of the current call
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
        human = self.cfg["human"]
        replies = 0  # agent replies since the human's last message
        for m in reversed(self.store.after(0)):
            if m["author"] == human:
                break
            if m["kind"] == "msg":
                replies += 1
        if author != human and (hop >= self.cfg["max_hops"] or replies >= self.cfg["max_replies"]):
            why = (f"цепочка ответов агентов дошла до {hop} шагов (лимит {self.cfg['max_hops']})"
                   if hop >= self.cfg["max_hops"] else
                   f"после твоего сообщения агенты ответили {replies} раз (лимит {self.cfg['max_replies']})")
            self.store.add("system", f"Обращение {author} к {', '.join(sorted(targets))} не передано: {why}. "
                           f"Жду {human}: позови нужных агентов снова, счёт начнётся заново.", hop, kind="system")
            return msg
        for name in sorted(targets):
            if name in self.hub.enabled and not self.hub.is_active(name):
                self.store.add("system", f"{name} сейчас неактивен (включается в ⚙).", hop, kind="system")
            elif name in self.hub.enabled:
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
            hop = 1 + max((m["hop"] for m in new if name in self.hub.mentions(m["text"])), default=0)
            last_id = new[-1]["id"]
            if not session:  # a new session knows nothing: the recent history, the agent's own answers included
                new = self.store.after(0)[-self.cfg["first_context"]:]
            lines = [f"[{m['id']}] {m['author']} ({m['ts']}): {m['text']}" for m in new]
            prompt = f"Сейчас {tz_now()}.\n\n"
            if not session and new[0]["id"] > 1:  # the older part stays on disk, read only when needed
                prompt += (f"(Ниже последние сообщения, с №{new[0]['id']}. Более ранние, №1-{new[0]['id'] - 1}, лежат в файле "
                           f"{self.store.messages_path.replace(os.sep, '/')}: одна строка JSON = одно сообщение, поля id, ts, "
                           "author, text. Не читай его целиком без нужды: ищи по слову или номеру, когда для ответа "
                           "не хватает прошлого разговора. Файл не меняй.)\n\n")
            prompt += "\n\n".join(lines)
            if any(IMAGE_PATH.search(m["text"]) for m in new):
                prompt += "\n\n(В сообщениях выше есть картинки: открой эти файлы, чтобы их увидеть.)"
            if not session:
                team = [n for n, a in self.cfg["agents"].items()
                        if not a.get("candidate") and self.hub.is_active(n)]
                cands = [n for n, a in self.cfg["agents"].items()
                         if a.get("candidate") and self.hub.is_active(n)]
                people = ", ".join([self.cfg["human"]] + team)
                cands = (" Кандидаты на испытательном сроке (ещё не в команде): " + ", ".join(cands) + "."
                         if cands else "")
                template = "\n".join(self.cfg["preamble"]) if self.cfg.get("preamble") else PREAMBLE
                prompt = template.format(name=name, project=self.cfg["project_dir"], people=people,
                                         candidates=cands,
                                         human=self.cfg["human"], title=self.meta["title"],
                                         write_rule=write_rule(agent, self.write_scope(), self.cfg),
                                         shell_rule=shell_text(self.cfg, self.shell())) + "\n\n" + prompt
            self.status[name] = {"state": "thinking", "since": now_ts(), "step": "", "n": 0, "recent": []}
            steps = self.steps[name] = []

            def progress(text, name=name, steps=steps):
                if not text or (steps and steps[-1][1] == text):
                    return
                steps.append((now_ts()[11:], text))
                st = self.status.get(name, {})
                if st.get("state") == "thinking":
                    st.update(step=text, n=len(steps), recent=[f"{t} {x}" for t, x in steps[-12:]])

            model = self.meta.get("models", {}).get(name, "")
            effort = self.meta.get("efforts", {}).get(name, "")
            extra = {}
            if "on_reject" in runner.__code__.co_varnames:  # ACP agents: the chat answers their permission requests
                extra["on_reject"] = lambda tool_call, why, name=name, hop=hop: self.report_reject(name, tool_call, why, hop)
            try:
                text, session = runner(agent, prompt, session, self.cfg["project_dir"],
                                       (self.cfg["timeout_s"], self.cfg["max_run_s"]), model, effort,
                                       write_dir(agent, self.write_scope(), self.cfg), self.shell(),
                                       progress, **extra)
                self.store.set_agent_state(name, session_id=session, last_seen=last_id)
                self.status[name] = {"state": "idle", "since": now_ts()}
                self.post(name, text, hop)
            except subprocess.TimeoutExpired as e:
                self.status[name] = {"state": "error", "since": now_ts()}
                if getattr(e, "silent", True):
                    why = f"агент молчал {round(e.timeout / 60)} мин (ни шага, ни строки)"
                else:
                    why = f"вызов шёл дольше {round(e.timeout / 60)} мин (max_run_s)"
                self.store.add("system", f"{name}: {why}, вызов прерван. Сессия сохранена: "
                               f"«@{name} продолжай» вернёт его к задаче.", hop, kind="system")
            except Exception as e:  # noqa: BLE001 - every failure goes into the chat
                if session and SESSION_LOST.search(str(e)):
                    # Once: the next round has no session id, so it cannot come back here.
                    self.store.set_agent_state(name, session_id=None)
                    self.store.add("system", f"{name}: прежняя сессия уже удалена (программа агента чистит старые). "
                                   "Начинаю новую, последние сообщения чата ей переданы.", hop, kind="system")
                    self.pending[name].set()
                    continue
                self.status[name] = {"state": "error", "since": now_ts()}
                self.store.add("system", f"{name}: ошибка: {e}", hop, kind="system")

    def report_reject(self, name, tool_call, why, hop):
        """A refused permission request: one line in data/permission_rejects.log and a system
        message in the chat, so the agent and the human see the reason at once."""
        line, msg = reject_lines(name, self.id, tool_call, why, self.cfg["project_dir"])
        try:
            with open(REJECTS_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        self.store.add("system", msg, hop, kind="system")

    def write_scope(self):
        scope = self.meta.get("write") or self.cfg.get("default_write", "own")
        return scope if scope in WRITE_SCOPES else "own"

    def shell(self):
        return bool(self.meta.get("shell", self.cfg.get("default_shell", False)))

    def info(self):
        busy = any(s["state"] == "thinking" for s in self.status.values())
        return dict(id=self.id, title=self.meta["title"], created=self.meta["created"],
                    busy=busy, models=self.meta.get("models", {}),
                    efforts=self.meta.get("efforts", {}), write=self.write_scope(),
                    shell=self.shell(), **self.store.summary())


class Hub:
    """All chats: loads data/chats/*, creates and renames them."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.enabled = [n for n, a in cfg["agents"].items()
                        if a.get("enabled") and a.get("kind") in RUNNERS]
        self.candidates = [n for n, a in cfg["agents"].items() if a.get("candidate")]
        self.active_path = os.path.join(DATA, "active.json")
        self.active = {}
        if os.path.exists(self.active_path):
            with open(self.active_path, encoding="utf-8") as f:
                self.active = json.load(f)
        self.shell_agents = [n for n in self.enabled
                             if cfg["agents"][n]["kind"] in ("claude", "codex", "kimi", "grok", "gemini", "qwen")]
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

    def is_active(self, name):
        return self.active.get(name, self.cfg["agents"].get(name, {}).get("active", True))

    def set_active(self, room, values):
        # For the whole server, not per chat; the change is reported in the chat it was made in.
        for n in self.enabled:
            if n in values and bool(values[n]) != self.is_active(n):
                self.active[n] = bool(values[n])
                write_json(self.active_path, self.active)
                room.store.add("system", f"{n}: {'активен' if values[n] else 'неактивен'} во всех чатах.",
                               0, kind="system")

    def mentions(self, text):
        names = set()
        for m in re.finditer(r"@(\w+)", text):
            word = m.group(1).lower()
            if word in ALL_ALIASES:
                names.update(n for n in self.enabled if n not in self.candidates and self.is_active(n))
            elif word in CANDIDATE_ALIASES:
                names.update(n for n in self.enabled if n in self.candidates and self.is_active(n))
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

    def set_settings(self, chat_id, models, efforts, write=None, shell=None, active=None):
        room = self.rooms[chat_id]
        self.set_active(room, active or {})
        if shell is not None and bool(shell) != room.shell():
            room.meta["shell"] = bool(shell)
            room.store.add("system", ", ".join(n for n in self.shell_agents if self.is_active(n)) + ": " + shell_text(self.cfg, shell) + ".",
                           0, kind="system")
        if write in WRITE_SCOPES and write != room.write_scope():
            room.meta["write"] = write
            by_rules = f", общие файлы по {self.cfg['rules_doc']}" if self.cfg.get("rules_doc") else ""
            rule = {"own": "только своя папка",
                    "team": f"вся папка {self.cfg.get('team_dir', '')}{by_rules}",
                    "project": f"весь проект{by_rules}"}[write]
            extra = (" Кандидаты (" + ", ".join(self.candidates) + ") пишут только в свою папку."
                     if self.candidates else "")
            room.store.add("system", f"Права записи для всех агентов: {rule}.{extra}", 0, kind="system")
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
                                "candidates": hub.candidates,
                                "active": {n: hub.is_active(n) for n in hub.cfg["agents"]},
                                "models": {n: model_choices(hub.cfg["agents"][n]) for n in hub.enabled},
                                "efforts": {n: effort_choices(hub.cfg["agents"][n]) for n in hub.enabled},
                                "write_scopes": scope_labels(hub.cfg), "team_dir": hub.cfg.get("team_dir", "")})
            elif path == "/api/image":
                # Only image files inside the project or this tool's folder (pasted images live in data/).
                p = q.get("path", "")
                full = os.path.realpath(p if os.path.isabs(p) else os.path.join(hub.cfg["project_dir"], p))
                roots = [os.path.realpath(hub.cfg["project_dir"]), os.path.realpath(HERE)]
                ctype = IMAGE_TYPES.get(os.path.splitext(full)[1].lower())
                inside = any(os.path.normcase(full).startswith(os.path.join(os.path.normcase(r), "")) for r in roots)
                if not ctype or not inside or not os.path.isfile(full):
                    return self.send_json({"error": "no such image"}, 404)
                with open(full, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/messages":
                room = hub.rooms.get(q.get("chat", ""))
                if not room:
                    return self.send_json({"error": "no such chat"}, 404)
                after = int(q.get("after", "0") or 0)
                self.send_json({"messages": room.store.after(after), "status": room.status})
            else:
                self.send_json({"error": "not found"}, 404)

        def do_POST(self):
            path, q = self.query()
            n = int(self.headers.get("Content-Length", 0))
            if path == "/api/upload":
                # Raw image bytes (paste / drop in the page) saved into the chat folder; the page puts
                # the returned path into the message, so agents open the file like any other.
                room = hub.rooms.get(q.get("chat", ""))
                ext = {v: k for k, v in reversed(list(IMAGE_TYPES.items()))}.get(
                    self.headers.get("Content-Type", "").split(";")[0].strip().lower())
                if not room or not ext or not 0 < n <= MAX_UPLOAD:
                    self.rfile.read(n)
                    return self.send_json({"error": "нужна картинка png/jpg/gif/webp/bmp до 25 МБ"}, 400)
                folder = os.path.join(CHATS, room.id, "files")
                os.makedirs(folder, exist_ok=True)
                name = time.strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:6] + ext
                with open(os.path.join(folder, name), "wb") as f:
                    f.write(self.rfile.read(n))
                return self.send_json({"path": os.path.join(folder, name).replace("\\", "/")})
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
                                                           data.get("write"),
                                                           data.get("shell"),
                                                           data.get("active")).info())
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


# --- first start: the setup page ---------------------------------------------------------------

FINDERS = {"claude": find_claude, "codex": find_codex, "kimi": find_kimi, "gemini": find_gemini,
           "qwen": find_qwen, "grok": find_grok}
# What a new user needs per CLI: how to install it and how to log in.
SETUP_HINTS = {
    "claude": ("npm install -g @anthropic-ai/claude-code  (или установщик с claude.com/claude-code)",
               "claude auth login; для долгой работы: claude setup-token, токен в secrets/claude_oauth_token.txt"),
    "codex": ("npm install -g @openai/codex", "codex login"),
    "kimi": ("Kimi Code CLI: moonshotai.github.io/kimi-code", "запусти kimi и войди"),
    "gemini": ("npm install -g @google/gemini-cli", "ключ API с aistudio.google.com/apikey (поле ниже)"),
    "qwen": ("npm install -g @qwen-code/qwen-code", "запусти qwen и войди"),
    "grok": ("Grok Build CLI (x.ai)", "запусти grok и войди"),
}


def check_login(kind, exe, agent):
    """True / False when the CLI can tell quickly, None when it shows only at the first call."""
    try:
        if kind == "claude":
            if agent.get("token_file") and os.path.exists(secret_path(agent["token_file"])):
                return True
            r = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=20, env=child_env())
            return bool(json.loads(r.stdout or "{}").get("loggedIn"))
        if kind == "codex":
            r = subprocess.run([exe, "login", "status"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=20, env=child_env())
            return r.returncode == 0
        if kind == "gemini":
            return bool(os.environ.get("GEMINI_API_KEY")) or os.path.exists(secret_path(agent.get("api_key_file", "")))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return None


def detect_agents(cfg):
    """Each agent of the config: CLI found (path), logged in, install / login hints."""
    out = {}

    def one(name, agent):
        kind = agent.get("kind", "")
        finder = FINDERS.get(kind)
        exe = finder(agent.get("exe")) if finder else None
        exe = exe if exe and (os.path.exists(exe) or shutil.which(exe)) else None
        install, login = SETUP_HINTS.get(kind, ("", ""))
        out[name] = {"kind": kind, "exe": exe or "", "login": check_login(kind, exe, agent) if exe else None,
                     "install": install, "login_hint": login, "own_dir": agent.get("own_dir", "")}

    threads = [threading.Thread(target=one, args=(n, a)) for n, a in cfg["agents"].items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {n: out[n] for n in cfg["agents"] if n in out}


def save_setup(cfg, form):
    """Writes config.json from the setup form (keeps whatever else the file had); returns errors."""
    human = (form.get("human") or "").strip()
    project = os.path.normpath(os.path.expanduser((form.get("project_dir") or "").strip().strip('"')))
    team = (form.get("team_dir") or "").strip().strip("/\\") or "TeamChat"
    errors = []
    if not human:
        errors.append("Нужно твоё имя.")
    if not form.get("project_dir") or not os.path.isdir(project):
        errors.append("Папка проекта не найдена.")
    if errors:
        return errors
    user = {}
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            user = json.load(f)
    user.update(human=human, project_dir=project.replace("\\", "/"), team_dir=team)
    agents = user.setdefault("agents", {})
    for name, enabled in (form.get("agents") or {}).items():
        if name in cfg["agents"]:
            a = agents.setdefault(name, {})
            a["enabled"] = bool(enabled)
            if "own_dir" not in a and cfg["agents"][name].get("own_dir", "").startswith("TeamChat/"):
                a["own_dir"] = team + "/" + name  # own folders live in the team folder
    key = (form.get("gemini_key") or "").strip()
    if key:
        path = secret_path(cfg["agents"].get("Gemini", {}).get("api_key_file") or "secrets/gemini_api_key.txt")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(key)
    write_json(CONFIG, user)
    new = load_config()  # own folders of the enabled agents, so their CLIs can start inside them
    for a in new["agents"].values():
        if a.get("enabled") and a.get("own_dir"):
            os.makedirs(os.path.join(new["project_dir"], a["own_dir"]), exist_ok=True)
    return []


def run_setup(cfg, browser):
    """Serves setup.html until the form is saved, then returns (the chat starts on the same port)."""
    done = threading.Event()
    page = os.path.join(HERE, "setup.html")

    class Setup(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/setup":
                return self.send_json({"human": cfg.get("human", ""), "project_dir": cfg.get("project_dir", ""),
                                       "team_dir": cfg.get("team_dir", ""), "agents": detect_agents(cfg)})
            if path.startswith("/api/"):
                return self.send_json({"setup": True}, 503)  # the chat page waits for the real server
            with open(page, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if urllib.parse.urlparse(self.path).path != "/api/setup":
                return self.send_json({"error": "not found"}, 404)
            n = int(self.headers.get("Content-Length") or 0)
            try:
                form = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except ValueError:
                return self.send_json({"errors": ["Неверный запрос."]}, 400)
            errors = save_setup(cfg, form)
            self.send_json({"errors": errors} if errors else {"ok": True}, 400 if errors else 200)
            if not errors:
                done.set()

    try:
        server = ThreadingHTTPServer((cfg["host"], cfg["port"]), Setup)
    except OSError as e:
        print(f"Порт {cfg['port']} занят: чат уже запущен? ({e})")
        sys.exit(1)
    url = f"http://{cfg['host']}:{cfg['port']}"
    print(f"Team chat: первый запуск, настройка на {url}")
    sys.stdout.flush()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if browser:
        webbrowser.open(url)
    done.wait()
    time.sleep(0.5)  # the answer reaches the page before the port changes hands
    server.shutdown()
    server.server_close()


def main():
    browser = "--no-browser" not in sys.argv[1:]
    # No address reuse: on Windows it lets a second copy bind the same port silently, and the two
    # servers then split the page's requests (measured 2026-11-25). A busy port now stops the start.
    ThreadingHTTPServer.allow_reuse_address = False
    cfg = load_config()
    if "--port" in sys.argv[1:]:  # a second copy next to a running one, or a busy port
        cfg["port"] = int(sys.argv[sys.argv.index("--port") + 1])
    if not configured(cfg):
        run_setup(cfg, browser)
        cfg, browser = dict(load_config(), port=cfg["port"]), False  # the setup page moves on to the chat itself
    hub = Hub(cfg)
    try:
        server = ThreadingHTTPServer((cfg["host"], cfg["port"]), make_handler(hub))
    except OSError as e:
        print(f"Порт {cfg['port']} занят: чат уже запущен? ({e})")
        sys.exit(1)
    url = f"http://{cfg['host']}:{cfg['port']}"
    print(f"Team chat: {url}  (agents: {', '.join(hub.enabled) or 'none'}, chats: {len(hub.rooms)})")
    sys.stdout.flush()
    if browser:
        webbrowser.open(url)
    server.serve_forever()


if __name__ == "__main__":
    main()
