#!/usr/bin/env python3
"""agentwatch: a live list of the subagents that Claude Code and Codex start.

Shows, per subagent: which tool started it, its type/name, the model, the
reasoning effort, whether it is still running, how long it has run, tokens,
what it is doing right now, and its task.

Data comes only from the logs both tools already write:
  Claude Code: ~/.claude/projects/<project>/<session>/subagents/agent-*.jsonl
               (+ agent-*.meta.json: agentType, description, model, finished)
  Codex:       ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl whose first line
               (session_meta) has thread_source "subagent", or source "exec"
               (a non-interactive `codex exec` run, named after its prompt)

Commands (normally run through the `agentwatch` wrapper script):
  view [--table|--cards|--compact] [--popup]  the live list (curses)
  list             print the list once and exit
  watch            run in the foreground, open a terminal with `view --popup`
                   when a new subagent starts and no view is open
"""
import argparse
import curses
import glob
import json
import locale
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
import unicodedata
from datetime import datetime, timedelta

HOME = os.path.expanduser("~")
CACHE = os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache")
RUN = (os.path.join(os.environ["XDG_RUNTIME_DIR"], "agentwatch")
       if os.environ.get("XDG_RUNTIME_DIR") else os.path.join(CACHE, "agentwatch", "run"))
VIEWS = os.path.join(RUN, "views")
CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"),
                      "agentwatch", "config.json")

STALE = 600          # running, but no log write for this long: "stale"
POPUP_STALE = 120    # bound the wait for missing completion markers
NO_META_GRACE = 120  # Claude log without meta.json: running while written this recently
POLL = 1.5           # seconds between scans
CODEX_DAYS = 2       # Codex day folders to look in (today and yesterday)


# ---------------------------------------------------------------- helpers

def parse_ts(s):
    """ISO time ('2026-12-20T03:16:05.078Z') to epoch seconds, or None."""
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fmt_tok(n):
    if not n:
        return "-"
    if n < 1000:
        return str(n)
    if n < 10_000:
        return f"{n / 1000:.1f}k"
    if n < 1_000_000:
        return f"{n // 1000}k"
    return f"{n / 1_000_000:.1f}M"


def fmt_dur(s):
    if s is None:
        return "-"
    s = max(0, int(s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def short_model(m):
    if not m:
        return "?"
    return m[len("claude-"):] if m.startswith("claude-") else m


def tilde(p):
    if p and (p == HOME or p.startswith(HOME + "/")):
        return "~" + p[len(HOME):]
    return p or ""


def one_line(s, n=200):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def text_of(content):
    """Plain text from a Claude message content (str or list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def tool_brief(name, args):
    """'Grep login' style summary of a tool call."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    for k in ("description", "cmd", "command", "pattern", "file_path", "path",
              "url", "query", "task_name", "skill"):
        v = args.get(k)
        if isinstance(v, list):
            v = " ".join(map(str, v))
        if v:
            return f"{name} {one_line(v, 80)}"
    return name


class Agent:
    """What the list shows about one subagent."""

    def __init__(self, tool, key):
        self.tool = tool          # "claude" or "codex"
        self.key = key            # log file path, unique
        self.kind = ""            # Claude agentType / Codex role
        self.name = ""            # Claude description / Codex nickname / exec: from the prompt
        self.exec = False         # Codex: a top-level `codex exec` run, not a subagent
        self.task = ""            # Codex agent path; Claude: same as name
        self.model = ""
        self.effort = ""
        self.start = None
        self.last = None          # time of the newest log entry
        self.out_tok = 0
        self.ctx_tok = 0
        self.cwd = ""
        self.session = ""
        self.now = ""             # latest tool call
        self.prompt = ""
        self.last_text = ""
        self.depth = 1
        self.background = False
        self.finished = None      # True/False when the log says, else None
        self.mtime = 0
        self.status = "running"   # running | stale | done
        # tree links: Claude = toolUseId of the Agent call that started it, found among
        # another subagent's Agent calls; Codex = parent_thread_id vs another's thread id
        self.spawn_id = ""        # Claude: toolUseId from meta
        self.agent_id = ""        # Claude: <id> of agent-<id>.jsonl
        self.parent_id = ""       # Claude: parentAgentId from meta (nested agents)
        self.spawns = set()       # Claude: ids of the Agent/Task calls this agent made
        self.thread = ""          # Codex: own thread id
        self.parent = None        # key of the parent subagent, if it is in the list
        self.prefix = ""          # tree guides drawn before the agent type
        self.active = True        # it or something under it is not done
        self.nkids = 0

    def settle(self, now, stale_after=STALE):
        last = self.mtime or self.last or 0
        if self.finished is True:
            self.status = "done"
        elif self.finished is False:
            self.status = "stale" if now - last >= stale_after else "running"
        else:
            self.status = "running" if now - last < NO_META_GRACE else "done"

    def elapsed(self, now):
        if self.start is None:
            return None
        end = now if self.status == "running" else (self.last or now)
        return end - self.start


class Tail:
    """Reads only the new, complete lines of a growing file."""

    def __init__(self, path):
        self.path = path
        self.offset = 0

    def new_lines(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return [], 0
        if st.st_size < self.offset:      # truncated / replaced: start over
            self.offset = 0
        if st.st_size == self.offset:
            return [], st.st_mtime
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        end = data.rfind(b"\n")          # a partial last line waits for the next call
        out = []
        if end >= 0:
            for raw in data[: end + 1].splitlines():
                try:
                    out.append(json.loads(raw))
                except ValueError:
                    pass
            self.offset += end + 1
        return out, st.st_mtime


# ---------------------------------------------------------------- Claude Code

class ClaudeTracker:
    def __init__(self, path):
        self.tail = Tail(path)
        self.meta_path = path[: -len(".jsonl")] + ".meta.json"
        self.meta_mtime = None
        self.meta_finished = None
        self.seen_msgs = set()
        self.end_turn = False
        self.a = Agent("claude", path)
        self.a.session = os.path.basename(os.path.dirname(os.path.dirname(path)))
        self.a.agent_id = os.path.basename(path)[len("agent-"):-len(".jsonl")]

    def update(self):
        a = self.a
        lines, mtime = self.tail.new_lines()
        if mtime:
            a.mtime = mtime
        for d in lines:
            ts = parse_ts(d.get("timestamp"))
            if ts:
                # attachments can carry older times: the run starts at the first user/assistant entry
                if d.get("type") in ("user", "assistant"):
                    a.start = a.start or ts
                a.last = max(a.last or 0, ts)
            a.cwd = a.cwd or d.get("cwd", "")
            msg = d.get("message") or {}
            if d.get("type") in ("user", "assistant"):
                self.end_turn = msg.get("stop_reason") == "end_turn"
            if d.get("type") == "user" and not a.prompt:
                a.prompt = text_of(msg.get("content"))
            if d.get("type") != "assistant":
                continue
            a.model = msg.get("model") or a.model
            if d.get("effort"):
                a.effort = d["effort"]
            u = msg.get("usage") or {}
            mid = msg.get("id")
            if u and mid not in self.seen_msgs:
                self.seen_msgs.add(mid)
                a.out_tok += u.get("output_tokens", 0) or 0
            if u:
                a.ctx_tok = sum(u.get(k, 0) or 0 for k in (
                    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    if b.get("name") in ("Agent", "Task") and b.get("id"):
                        self.a.spawns.add(b["id"])
                    a.now = tool_brief(b.get("name", "?"), b.get("input"))
                elif b.get("type") == "text" and b.get("text", "").strip():
                    a.last_text = b["text"]
        self.read_meta()
        a.finished = self.end_turn or self.meta_finished
        return a

    def read_meta(self):
        a = self.a
        try:
            mt = os.stat(self.meta_path).st_mtime
        except OSError:
            return
        if mt == self.meta_mtime:
            return
        try:
            with open(self.meta_path) as f:
                m = json.load(f)
        except (OSError, ValueError):
            return
        self.meta_mtime = mt
        a.kind = m.get("agentType") or a.kind
        a.name = a.task = m.get("description") or a.name
        a.model = a.model or m.get("model", "")
        a.depth = m.get("spawnDepth") or 1
        a.spawn_id = m.get("toolUseId") or ""
        a.parent_id = m.get("parentAgentId") or ""
        a.background = m.get("requestShape") == "background"
        # written at launch without "finished"; it is added (true) at the end
        self.meta_finished = bool(m.get("finished", False))


# ---------------------------------------------------------------- Codex

class CodexTracker:
    def __init__(self, path, meta):
        self.tail = Tail(path)
        self.a = a = Agent("codex", path)
        source = meta.get("source")
        subagent = source.get("subagent") if isinstance(source, dict) else None
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        if not isinstance(spawn, dict):
            spawn = {}
        role = subagent if isinstance(subagent, str) else spawn.get("agent_role")
        a.exec = is_codex_exec(meta)
        a.kind = "exec" if a.exec else (role or "subagent")
        if a.exec:
            meta = dict(meta, agent_nickname=EXEC_NAME)   # until the prompt is logged
        a.name = meta.get("agent_nickname") or spawn.get("agent_nickname") or ""
        a.task = meta.get("agent_path") or spawn.get("agent_path") or ""
        a.depth = spawn.get("depth") or 1
        a.cwd = meta.get("cwd", "")
        a.session = meta.get("parent_thread_id") or spawn.get("parent_thread_id") or ""
        a.thread = meta.get("id") or ""
        a.start = parse_ts(meta.get("timestamp"))
        a.finished = False

    def update(self):
        a = self.a
        lines, mtime = self.tail.new_lines()
        if mtime:
            a.mtime = mtime
        for d in lines:
            ts = parse_ts(d.get("timestamp"))
            if ts:
                a.last = ts
            p = d.get("payload")
            if not isinstance(p, dict):
                continue
            t, pt = d.get("type"), p.get("type")
            if t == "turn_context":
                a.model = p.get("model") or a.model
                a.effort = p.get("effort") or p.get("reasoning_effort") or a.effort
            elif t == "event_msg" and pt == "user_message" and a.exec and not a.task:
                self.set_prompt(str(p.get("message") or ""))
            elif t == "event_msg" and pt == "task_started":
                a.finished = False
            elif t == "event_msg" and pt in ("task_complete", "turn_aborted"):
                a.finished = True
                if p.get("last_agent_message"):
                    a.last_text = p["last_agent_message"]
                if pt == "turn_aborted":
                    a.now = "aborted"
            elif t == "event_msg" and pt == "token_count":
                info = p.get("info") or {}
                tot = info.get("total_token_usage") or {}
                last = info.get("last_token_usage") or {}
                a.out_tok = tot.get("output_tokens", a.out_tok) or a.out_tok
                a.ctx_tok = last.get("input_tokens", a.ctx_tok) or a.ctx_tok
            elif t == "response_item" and pt in ("function_call", "custom_tool_call"):
                a.now = tool_brief(p.get("name", "?"), p.get("arguments") or p.get("input"))
            elif t == "response_item" and pt == "message" and p.get("role") == "user" \
                    and a.exec and not a.task:
                self.set_prompt(exec_prompt(p.get("content")))
            elif t == "response_item" and pt == "message" and p.get("role") == "assistant":
                txt = "\n".join(c.get("text", "") for c in p.get("content") or []
                                if isinstance(c, dict))
                if p.get("phase") == "final_answer":
                    a.finished = True
                if txt.strip():
                    a.last_text = txt
        return a

    def set_prompt(self, text):
        self.a.task = one_line(text)
        self.a.name = exec_name(text)


EXEC_NAME = "delegated"           # a `codex exec` run whose prompt gives no name
NAME_LEN = 32
# Opening sentences that set the scene instead of saying what to do.
PREAMBLE = re.compile(r"(you are|you may|hi|hello|read|first|work in|working|project:|app:|use|do not"
                      r"|don't|never|keep|today|treat|follow)(?![\w-])", re.I)
ARTICLES = {"a", "an", "the"}
DANGLING = {"and", "or", "of", "in", "on", "to", "for", "with", "from", "by", "at", "as", "into",
            "is", "are", "so", "only", "just", "this", "that", "these", "your", "more", "+", "-", "&"}


def exec_name(prompt):
    """A short name for a `codex exec` run, taken from what its prompt asks for."""
    text = re.sub(r"(?m)^[\s#>*-]+", "", prompt)
    text = re.sub(r"\*\*|[`\"“”]", "", text)
    text = re.sub(r"\n(?=[a-z])", " ", text)      # a hard-wrapped sentence, not a new line
    label = re.search(r"(?mi)^(?:task|bug|goal|brief|follow-up):\s*(\S.*)", text)
    parts = [x.strip() for x in re.split(r"\n+|(?<=[.!?;])\s+|\s+[—–]\s+", label[1] if label else text)]
    parts = [x for x in parts if re.search(r"\w", x)]
    if not parts:
        return EXEC_NAME
    first = next((x for x in parts if not PREAMBLE.match(x)), parts[0])
    first = re.sub(r"(?i)^read-only\s+", "", first)
    first = re.sub(r"\s*\([^)]*\)?", "", first).strip() or first      # asides
    words = [w for w in first.split() if w.lower() not in ARTICLES]
    # Parallel runs often share an opening and differ only in their scope
    scope = None if label else re.search(r"(?i)\bscope:\s*([^\s,;()]+)", text)
    words = words[:2] + [scope[1]] if scope else words[:5]
    words = [w for w in (w.rstrip(".,:;!?'()").lstrip("'(") for w in words) if w]
    keep = 3 if len(words) > 2 and words[1].lower() in DANGLING else 2    # "Look at <long path>"
    while len(words) > keep and len(" ".join(words)) > NAME_LEN \
            or len(words) > 1 and words[-1].lower() in DANGLING | ARTICLES:
        words.pop()
    name = " ".join(words)
    return one_line(name[:1].upper() + name[1:], NAME_LEN) or EXEC_NAME


def exec_prompt(content):
    """The prompt of a `codex exec` run, skipping the AGENTS.md / environment blocks Codex adds."""
    for c in content or []:
        txt = (c.get("text") or "").strip() if isinstance(c, dict) else ""
        if txt and not txt.startswith(("<", "# AGENTS.md instructions")):
            return txt
    return ""


def is_codex_exec(meta):
    """A top-level `codex exec` run: started by a script or another agent, not typed in a TUI."""
    return (isinstance(meta, dict) and meta.get("source") == "exec"
            and meta.get("thread_source") != "subagent")


def codex_meta(path):
    """The session_meta payload of a rollout, or None if the line isn't complete yet."""
    try:
        with open(path, "rb") as f:
            line = f.readline()
    except OSError:
        return None
    if not line.endswith(b"\n"):
        return None
    d = json.loads(line)
    if not isinstance(d, dict):
        raise ValueError("expected a rollout record")
    if d.get("type") != "session_meta":
        return {}
    meta = d.get("payload")
    if not isinstance(meta, dict):
        raise ValueError("expected a session_meta object")
    return meta


# ---------------------------------------------------------------- scanning

TOOL_DIRS = {
    "claude": ("claude", ".claude", "claude-code", "Claude", "Claude Code", "com.anthropic.claudecode"),
    "codex": ("codex", ".codex", "Codex", "com.openai.codex"),
}
EDITORS = ("Code", "Code - Insiders", "Cursor", "VSCodium")
EXTENSIONS = {
    "anthropic.claude-code": ("claude", ".claude", "claude-code"),
    "openai.chatgpt": ("codex", ".codex"),
    "openai.codex": ("codex", ".codex"),
}


def editor_roots(editor):
    """Look only in extension-owned storage, including named profiles."""
    patterns = ("User/globalStorage", "User/workspaceStorage/*",
                "User/profiles/*/globalStorage", "logs/*/window*/exthost")
    for pattern in patterns:
        for storage in glob.iglob(os.path.join(glob.escape(editor), pattern)):
            for extension, names in EXTENSIONS.items():
                folder = os.path.join(storage, extension)
                if os.path.isdir(folder):
                    yield names[0], folder
                    for name in names:
                        yield names[0], os.path.join(folder, name)


def data_roots():
    """Candidate tool homes shared by snapshots, views and the watcher."""
    join = os.path.join
    for tool, key in (("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME")):
        if os.getenv(key):
            yield tool, os.path.expanduser(os.environ[key])

    home = os.path.expanduser("~")
    homes = [home]
    for pattern in (".var/app/*", "snap/*/current", "snap/*/common"):
        homes.extend(glob.glob(join(glob.escape(home), pattern)))

    bases = {join(home, "Library/Application Support")}
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        if os.getenv(key):
            bases.add(os.path.expanduser(os.environ[key]))
    for root in homes:
        yield "claude", join(root, ".claude")
        yield "codex", join(root, ".codex")
        for sub in (".config", ".local/share", ".local/state"):
            bases.add(join(root, sub))
        if root != home:
            # Flatpak redirects XDG directories directly under the app home.
            bases.update(join(root, sub) for sub in ("config", "data", "state"))

    for base in sorted(bases):
        if not os.path.isdir(base):
            continue
        for tool, names in TOOL_DIRS.items():
            for name in names:
                folder = join(base, name)
                if os.path.isdir(folder):
                    yield tool, folder
                    yield tool, join(folder, "." + tool)
        for name in EDITORS:
            editor = join(base, name)
            if os.path.isdir(editor):
                yield from editor_roots(editor)


def log_dirs(roots, tool, override, child):
    homes = [override] if override is not None else (root for kind, root in roots if kind == tool)
    paths = (os.path.join(root, child) for root in homes)
    return list(dict.fromkeys(os.path.realpath(p) for p in paths if os.path.isdir(p)))


def log_files(dirs, pattern):
    for folder in dirs:
        for path in glob.iglob(os.path.join(glob.escape(folder), pattern)):
            yield os.path.realpath(path)


class Scanner:
    def __init__(self, hours=24, claude_dir=None, codex_dir=None):
        self.keep = hours * 3600
        self.claude_dir = claude_dir
        self.codex_dir = codex_dir
        self.projects = []
        self.sessions = []
        self.trackers = {}
        self.codex_skip = set()
        self.reported_errors = set()

    def report_error(self, path, error):
        if path not in self.reported_errors:
            self.reported_errors.add(path)
            log(f"Skipping {path}: {error!r}")

    def scan(self, now=None, stale_after=STALE):
        now = now or time.time()
        roots = list(data_roots()) if self.claude_dir is None or self.codex_dir is None else []
        self.projects = log_dirs(roots, "claude", self.claude_dir, "projects")
        self.sessions = log_dirs(roots, "codex", self.codex_dir, "sessions")
        for p in log_files(self.projects, "*/*/subagents/agent-*.jsonl"):
            if p not in self.trackers:
                try:
                    if now - os.stat(p).st_mtime > self.keep:
                        continue
                except OSError:
                    continue
                try:
                    self.trackers[p] = ClaudeTracker(p)
                except Exception as error:
                    self.report_error(p, error)
        for p in self.codex_files(now):
            if p in self.trackers or p in self.codex_skip:
                continue
            try:
                if now - os.stat(p).st_mtime > self.keep:
                    self.codex_skip.add(p)
                    continue
            except OSError:
                continue
            try:
                meta = codex_meta(p)
                if meta is None:
                    continue                       # first line still being written
                if meta.get("thread_source") == "subagent" or is_codex_exec(meta):
                    self.trackers[p] = CodexTracker(p, meta)
                else:
                    self.codex_skip.add(p)
            except Exception as error:
                self.report_error(p, error)
        agents = []
        for p, tr in list(self.trackers.items()):
            if not os.path.exists(p):
                del self.trackers[p]
                continue
            try:
                a = tr.update()
                a.settle(now, stale_after)
                # Tree construction indexes these fields across all files.
                if not all(isinstance(key, str) for key in
                           (a.thread, a.session, a.parent_id, a.spawn_id)):
                    raise ValueError("invalid agent or parent identifier")
                if now - max(a.last or 0, a.mtime) <= self.keep:
                    agents.append(a)
            except Exception as error:
                self.report_error(p, error)
                del self.trackers[p]  # Retry from a clean state next scan.
        return tree_order(agents)

    def empty_message(self):
        missing = []
        if not self.projects:
            missing.append("Claude Code")
        if not self.sessions:
            missing.append("Codex")
        if missing:
            return " and ".join(missing) + " logs not found yet. Start a Claude Code or Codex subagent."
        return "Start a Claude Code or Codex subagent to see it here."

    def codex_files(self, now):
        for i in range(max(CODEX_DAYS, int(self.keep // 86400) + 1)):
            day = datetime.fromtimestamp(now) - timedelta(days=i)
            yield from log_files(self.sessions, day.strftime("%Y/%m/%d/rollout-*.jsonl"))


ORDER = {"running": 0, "stale": 1, "done": 2}


def tree_order(agents):
    """Sort into a tree: each subagent right under the one that spawned it.

    Top-level rows: running first (counting anything running below them), then
    newest first. Children: in the order they were started. Sets parent, prefix
    ("├─ ", "│  └─ ", ...), active and nkids on every agent.
    """
    by_spawn = {sid: a.key for a in agents for sid in a.spawns}
    by_thread = {a.thread: a.key for a in agents if a.thread}
    by_agent = {a.agent_id: a.key for a in agents if a.agent_id}
    keys = {a.key for a in agents}
    kids = {}
    for a in agents:
        if a.tool == "claude":
            a.parent = by_agent.get(a.parent_id) or by_spawn.get(a.spawn_id)
        else:
            a.parent = by_thread.get(a.session)
        if a.parent == a.key or a.parent not in keys:
            a.parent = None
        if a.parent:
            kids.setdefault(a.parent, []).append(a)
    for ch in kids.values():
        ch.sort(key=lambda a: a.start or a.mtime)

    rank = {}

    def subtree_rank(a, seen):
        if a.key in rank:
            return rank[a.key]
        seen.add(a.key)
        r = min([ORDER[a.status]] + [subtree_rank(c, seen) for c in kids.get(a.key, [])
                                     if c.key not in seen])
        rank[a.key] = r
        return r

    for a in agents:
        subtree_rank(a, set())
    # a parent link that loops back (shouldn't happen) would leave no root: break it
    roots = [a for a in agents if not a.parent]
    out, placed = [], set()

    def walk(a, prefix, guide):
        if a.key in placed:
            return
        placed.add(a.key)
        a.prefix = prefix
        a.active = rank[a.key] < ORDER["done"]
        ch = kids.get(a.key, [])
        a.nkids = len(ch)
        out.append(a)
        for i, c in enumerate(ch):
            last = i == len(ch) - 1
            walk(c, guide + ("└─ " if last else "├─ "), guide + ("   " if last else "│  "))

    roots.sort(key=lambda a: (rank[a.key], -(a.start or a.mtime)))
    for r in roots:
        walk(r, "", "")
    for a in agents:                   # anything only reachable through a loop
        if a.key not in placed:
            a.parent = None
            walk(a, "", "")
    return out


# ---------------------------------------------------------------- list (plain text)

COLS = [  # title, width
    ("STATUS", 7), ("TOOL", 6), ("AGENT", 22), ("MODEL", 15), ("EFFORT", 6),
    ("TIME", 7), ("OUT", 5), ("CTX", 5),
]


def row_cells(a, now):
    return [a.status, a.tool, a.prefix + (a.kind or "?"), short_model(a.model), a.effort or "-",
            fmt_dur(a.elapsed(now)), fmt_tok(a.out_tok), fmt_tok(a.ctx_tok)]


def task_label(a):
    if a.exec and a.task and a.name != EXEC_NAME:
        same = a.task.lower().startswith(a.name.lower())
        return a.task if same else f"{a.name}: {a.task}"
    if a.tool == "codex":
        return " ".join(x for x in (a.name, a.task) if x)
    return a.name or one_line(a.prompt, 80)


def fit(s, w):
    s = str(s)
    return s[:w].ljust(w) if len(s) <= w else s[: max(0, w - 1)] + "…"


def print_list(hours):
    now = time.time()
    scanner = Scanner(hours)
    agents = scanner.scan(now)
    if not agents:
        print(f"No subagents in the last {hours:g} h. {scanner.empty_message()}")
        return
    width = shutil.get_terminal_size((120, 20)).columns
    head = " ".join(fit(t, w) for t, w in COLS)
    print(head + " TASK")
    for a in agents:
        line = " ".join(fit(c, w) for c, (_, w) in zip(row_cells(a, now), COLS))
        rest = max(10, width - len(line) - 1)
        print(line + " " + fit(task_label(a), rest).rstrip())


# ---------------------------------------------------------------- settings

LAYOUTS = ("table", "cards", "compact")
# role -> (256-colour number, 8-colour fallback). -1 = the terminal's own colour.
THEMES = {
    "default": {"run": (2, 2), "stale": (3, 3), "claude": (173, 3), "codex": (74, 6),
                "head": (6, 6), "dim": (244, 7)},
    "ocean":   {"run": (79, 6), "stale": (221, 3), "claude": (209, 1), "codex": (117, 6),
                "head": (39, 4), "dim": (67, 4)},
    "forest":  {"run": (114, 2), "stale": (186, 3), "claude": (180, 3), "codex": (108, 2),
                "head": (150, 2), "dim": (65, 2)},
    "sunset":  {"run": (215, 3), "stale": (204, 1), "claude": (209, 1), "codex": (183, 5),
                "head": (213, 5), "dim": (139, 5)},
    "mono":    {"run": (-1, -1), "stale": (250, 7), "claude": (255, 7), "codex": (250, 7),
                "head": (-1, -1), "dim": (242, 7)},
    "contrast": {"run": (46, 2), "stale": (226, 3), "claude": (208, 1), "codex": (51, 6),
                 "head": (15, 7), "dim": (250, 7)},
}
DEFAULTS = {"layout": "table", "theme": "default"}


def load_settings(path=None):
    """Saved settings merged over the defaults; unknown or bad values are ignored."""
    out = dict(DEFAULTS)
    try:
        with open(path or CONFIG) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return out
    if isinstance(data, dict):
        if data.get("layout") in LAYOUTS:
            out["layout"] = data["layout"]
        if isinstance(data.get("theme"), str) and data["theme"] in THEMES:
            out["theme"] = data["theme"]
    return out


def save_settings(changes, path=None):
    path = path or CONFIG
    cfg = load_settings(path)
    cfg.update(changes)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return cfg


def next_theme(name):
    names = list(THEMES)
    return names[(names.index(name) + 1) % len(names)] if name in names else names[0]


def setting_cmd(key, value, choices):
    """`agentwatch layout|theme [value]`: show or change a saved setting."""
    cur = load_settings()[key]
    if value is None:
        print(f"{key}: {cur}   (choices: {', '.join(choices)})")
        return 0
    if value not in choices:
        print(f"Unknown {key} {value!r}. Choices: {', '.join(choices)}", file=sys.stderr)
        return 2
    save_settings({key: value})
    print(f"{key} set to {value}. New views and popups use it.")
    return 0


# ---------------------------------------------------------------- live view

CARD_HEIGHT = 10
SHORT_CARD_HEIGHT = 8
ICONS = {
    "claude": ("╲ │ ╱", "──✻──", "╱ │ ╲"),
    "codex":  (" ╱─╲ ", "│ ◇ │", " ╲─╱ "),
}
ASCII_ICONS = {
    "claude": ("\\ | /", "--*--", "/ | \\"),
    "codex":  (" /-\\ ", "| o |", " \\-/ "),
}


def card_grid(width):
    """Column count and box width, with one space between boxes."""
    cols = max(1, (width + 1) // 39)
    return cols, max(1, min(44, (width + 1) // cols - 1))


def cell_width(ch):
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def card_text(s, width, utf8, truncate=True):
    """Clip to terminal cells so a wide character can't overwrite the border."""
    if width <= 0:
        return ""
    s = "".join(ch if ch.isprintable() else " " for ch in s)
    if not utf8:
        s = s.encode("ascii", "replace").decode("ascii")
    used = 0
    for i, ch in enumerate(s):
        size = cell_width(ch)
        if used + size > width:
            if not truncate:
                return s[:i]
            end = i - 1 if used == width else i
            return s[:end] + ("…" if utf8 else ".")
        used += size
    return s


def tool_glyph(tool, utf8):
    if tool == "claude":
        return "✻" if utf8 else "*"
    return "◇" if utf8 else "o"


def agent_title(a):
    title = a.kind or a.tool
    if a.tool == "codex" and a.name:
        title = f"{a.name} ({title})"
    return title


def compact_line(a, now, width, utf8):
    """One row of (column, text, colour) spans, in terminal cells."""
    prefix = a.prefix if utf8 else a.prefix.translate(str.maketrans("│├└─", "|+`-"))
    status = {"running": "run", "done": "dim", "stale": "stale"}[a.status]
    task = a.task if a.tool == "codex" else task_label(a)
    spans = []
    x = 0

    def add(text, color="", limit=None):
        nonlocal x
        space = width - x
        value = card_text(text, min(space, limit) if limit else space, utf8)
        if value:
            spans.append((x, value, color or ("dim" if a.status == "done" else "")))
            x += sum(map(cell_width, value))

    add(prefix, "dim")
    add(tool_glyph(a.tool, utf8) + " ", a.tool)
    add(agent_title(a), "head", max(8, width // 5))
    add(" " + short_model(a.model), limit=18)
    add(f" {a.effort or '-'} ")
    add(a.status, status)
    add(f" {fmt_dur(a.elapsed(now))} {fmt_tok(a.out_tok)}/{fmt_tok(a.ctx_tok)} ")
    add(a.now or task or "-")
    return spans


def card_lines(a, parent, now, width, utf8, short=False):
    """Interior text as (row, column, text, colour) relative to the box."""
    icon = (ICONS if utf8 else ASCII_ICONS)[a.tool]
    lines = []

    def add(y, x, text, color=""):
        value = card_text(text, width - x - 2, utf8)
        if value:
            lines.append((y, x, value, color))

    status = f"{a.status}  {fmt_dur(a.elapsed(now))}"
    color = {"running": "run", "done": "dim", "stale": "stale"}[a.status]
    out, ctx = fmt_tok(a.out_tok), fmt_tok(a.ctx_tok)
    if short:
        add(1, 2, tool_glyph(a.tool, utf8), a.tool)
        add(1, 4, agent_title(a), "head")
        add(2, 2, f"{short_model(a.model)}  {a.effort or '-'}")
        add(3, 2, f"{status}  {out}/{ctx}", color)
    else:
        for y, glyph in enumerate(icon, 1):
            lines.append((y, 2, glyph[:max(0, width - 3)], a.tool))
        add(1, 8, agent_title(a), "head")
        add(2, 8, f"{short_model(a.model)}  {a.effort or '-'}")
        add(3, 8, status, color)
        add(4, 8, f"out {out}  ctx {ctx}")
    offset = 1 if short else 0
    if parent:
        arrow = "↳" if utf8 else "->"
        add(5 - offset, 2, f"{arrow} child of {parent.name or parent.kind or parent.task}", "dim")
    add(6 - offset, 2, f"now  {a.now or '-'}")
    task = (a.task if a.tool == "codex" else task_label(a)) or "-"
    task = " ".join(task.split())
    if short:
        add(6, 2, "task " + task)
        return lines
    first = card_text(task, width - 9, utf8, truncate=False)
    if len(first) < len(task) and task[len(first)] != " ":
        first = first.rpartition(" ")[0] or first
    add(7, 2, "task " + first)
    add(8, 7, task[len(first):].lstrip())
    return lines


def popup_timer(agents, now, linger, deadline, pinned=False):
    """Return the next monotonic deadline and whether to close this popup."""
    if pinned or any(a.status == "running" for a in agents):
        return None, False
    if deadline is None:
        deadline = now + linger
    return deadline, now >= deadline


def keeps_open(key):
    return key in (curses.KEY_ENTER, 10, 13, ord(" "), ord("h"), ord("v"), ord("t"), ord("r"))


class PopupInput:
    """Decode raw popup input across getch calls, including split terminal reports."""

    def __init__(self):
        self.state = ""
        self.mouse_bytes = 0

    def feed(self, key):
        if key in (-1, curses.KEY_RESIZE, curses.KEY_MOUSE):
            return -1
        if self.mouse_bytes:
            self.mouse_bytes -= 1  # X10 button and coordinates can look like commands
            return -1
        if key == 27:
            self.state = "esc"
            return -1
        if self.state == "esc":
            self.state = {ord("["): "csi", ord("O"): "ss3"}.get(key, "")
            return -1
        if self.state:
            if 0x20 <= key <= 0x3f:
                self.state = "params"
                return -1
            if self.state == "csi" and key == ord("M"):
                self.mouse_bytes = 3
            self.state = ""
            return {ord("A"): curses.KEY_UP, ord("B"): curses.KEY_DOWN}.get(key, -1)
        return key


class View:
    def __init__(self, scr, hours, popup, linger, layout=None):
        self.scr = scr
        cfg = load_settings()
        self.layout = layout or cfg["layout"]
        self.theme = cfg["theme"]
        self.utf8 = locale.nl_langinfo(locale.CODESET).lower().replace("-", "") == "utf8"
        self.scanner = Scanner(hours)
        self.hours = hours
        self.popup = popup
        self.linger = linger
        self.pinned = False
        self.deadline = None
        self.sel_key = None
        self.hide_done = False
        self.agents = []
        self.last_scan = -math.inf
        self.colors()

    def colors(self):
        self.c = {k: 0 for k in ("run", "stale", "dim", "claude", "codex", "head", "sel")}
        self.c["sel"] = curses.A_REVERSE
        if not curses.has_colors():
            self.c["dim"] = curses.A_DIM
            self.c["sel"] = curses.A_REVERSE
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        many = curses.COLORS >= 256
        for i, (k, (c256, c8)) in enumerate(THEMES[self.theme].items(), 1):
            fg = c256 if many else c8
            if fg == -1 and bg != -1:
                fg = curses.COLOR_WHITE
            curses.init_pair(i, fg, bg)
            self.c[k] = curses.color_pair(i)
        self.c["run"] |= curses.A_BOLD
        self.c["head"] |= curses.A_BOLD
        if not many:
            self.c["dim"] |= curses.A_DIM
        self.c["sel"] = curses.A_REVERSE

    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and x < w:
            try:
                if not self.utf8:
                    s = s.encode("ascii", "replace").decode("ascii")
                self.scr.addnstr(y, x, s, w - x - (1 if y == h - 1 else 0), attr)
            except curses.error:
                pass

    def save(self, changes):
        try:
            save_settings(changes)
        except OSError:
            pass                          # read-only config dir: the change lasts this session

    def visible(self):
        if self.hide_done:
            return [a for a in self.agents if a.active]
        return self.agents

    def run(self):
        curses.curs_set(0)
        self.scr.timeout(250)
        if self.popup:
            # Keep escape sequences intact, even when terminfo knows only a prefix.
            self.scr.keypad(False)
            decoder = PopupInput()
        while True:
            now = time.time()
            tick = time.monotonic()
            due = self.deadline is not None and tick >= self.deadline
            if due or tick - self.last_scan >= POLL:
                # Recheck at expiry in case an agent started between polls.
                self.agents = self.scanner.scan(now, POPUP_STALE if self.popup else STALE)
                self.last_scan = tick
                if self.popup and self.sel_key is None:
                    run = [a for a in self.agents if a.status == "running"]
                    if run:
                        self.sel_key = run[0].key
            if self.popup:
                self.deadline, close = popup_timer(
                    self.agents, tick, self.linger, self.deadline, self.pinned)
                if close:
                    return
            self.draw(now)
            k = self.scr.getch()
            if self.popup:
                k = decoder.feed(k)
            if k in (-1, curses.KEY_RESIZE, curses.KEY_MOUSE):
                continue
            if self.popup and keeps_open(k):
                self.pinned = True
            vis = self.visible()
            keys = [a.key for a in vis]
            i = keys.index(self.sel_key) if self.sel_key in keys else -1
            if k in (ord("q"), ord("Q"), 27):
                return
            elif k in (curses.KEY_DOWN, ord("j")) and vis:
                self.sel_key = keys[min(len(keys) - 1, i + 1)]
            elif k in (curses.KEY_UP, ord("k")) and vis:
                self.sel_key = keys[max(0, i - 1)]
            elif k == ord("v"):
                self.layout = LAYOUTS[(LAYOUTS.index(self.layout) + 1) % len(LAYOUTS)]
                self.save({"layout": self.layout})
            elif k == ord("t"):
                self.theme = next_theme(self.theme)
                self.colors()
                self.save({"theme": self.theme})
            elif k == ord("h"):
                self.hide_done = not self.hide_done
            elif k == ord("r"):
                self.last_scan = -math.inf

    def draw(self, now):
        s = self.scr
        s.erase()
        h, w = s.getmaxyx()
        nrun = sum(a.status == "running" for a in self.agents)
        ndone = sum(a.status == "done" for a in self.agents)
        self.put(0, 1, "AGENTWATCH", self.c["head"])
        right = f"{nrun} running  {ndone} done  last {self.hours:g}h   {time.strftime('%H:%M:%S')}"
        self.put(0, max(12, w - len(right) - 1), right, self.c["dim"])
        vis = self.visible()
        keys = [a.key for a in vis]
        if self.sel_key not in keys:
            self.sel_key = keys[0] if keys else None

        if self.layout == "compact":
            rows = max(0, h - 2)
            start = max(0, keys.index(self.sel_key) - rows + 1) if vis else 0
            for y, a in enumerate(vis[start:start + rows], 1):
                selected = self.c["sel"] if a.key == self.sel_key else 0
                for x, text, role in compact_line(a, now, w, self.utf8):
                    self.put(y, x, text, self.c.get(role, 0) | selected)
        elif self.layout == "cards":
            self.draw_cards(vis, keys.index(self.sel_key) if vis else 0, h, w, now)
        else:
            self.draw_table(vis, keys, h, w, now)
        if not vis:
            msg = self.scanner.empty_message()
            self.put(4, 1, msg, self.c["dim"])

        foot = (f"q quit  v layout  t theme ({self.theme})  up/down select"
                "  h hide done  r rescan")
        if self.popup and not self.pinned:
            if self.deadline is not None:
                left = max(0, math.ceil(self.deadline - time.monotonic()))
                foot = f"closing in {left}s  q quit"
            foot = "Space keep open  " + foot
        self.put(h - 1, 1, foot, self.c["dim"])
        s.refresh()

    def draw_cards(self, vis, selected, h, w, now):
        cols, width = card_grid(w)
        height = SHORT_CARD_HEIGHT if h < 20 else CARD_HEIGHT
        top = 1 if h < 20 else 2
        rows = max(1, (h - top - 1) // height)
        first = max(0, selected // cols - rows + 1) * cols
        left = (w - cols * (width + 1) + 1) // 2
        parents = {a.key: a for a in self.agents}
        for i, a in enumerate(vis[first:first + rows * cols]):
            row, col = divmod(i, cols)
            y, x = top + row * height, left + col * (width + 1)
            self.draw_card(a, parents.get(a.parent), now, y, x, width, height, h - 1)

    def draw_card(self, a, parent, now, top, left, width, height, bottom):
        if width < 4:
            return
        tl, tr, bl, br, hor, vert = "┌┐└┘─│" if self.utf8 else "++++-|"
        edge = self.c["head"] if a.key == self.sel_key else self.c["dim"]
        bar = hor * (width - 2)
        for y in range(min(height, bottom - top)):
            if y == 0:
                self.put(top, left, tl + bar + tr, edge)
            elif y == height - 1:
                self.put(top + y, left, bl + bar + br, edge)
            else:
                self.put(top + y, left, vert, edge)
                self.put(top + y, left + width - 1, vert, edge)
        for y, x, text, color in card_lines(a, parent, now, width, self.utf8, height == SHORT_CARD_HEIGHT):
            if top + y < bottom:
                self.put(top + y, left + x, text, self.c.get(color, 0))

    def draw_table(self, vis, keys, h, w, now):
        # the table gets up to half the screen when a detail pane fits under it
        detail_h = 10 if h >= 20 else 0
        top = 2
        list_h = max(1, h - top - 1 - 1 - (detail_h + 1 if detail_h else 0))
        head = " ".join(fit(t, wd) for t, wd in COLS) + " TASK"
        self.put(top, 1, head, self.c["dim"] | curses.A_UNDERLINE)
        start = 0
        if self.sel_key in keys:
            si = keys.index(self.sel_key)
            start = max(0, si - list_h + 1)
        for row, a in enumerate(vis[start:start + list_h]):
            y = top + 1 + row
            selected = a.key == self.sel_key
            cells = row_cells(a, now)
            x = 1
            for j, (c, (_, wd)) in enumerate(zip(cells, COLS)):
                attr = 0
                if j == 0:
                    attr = self.c["run"] if a.status == "running" else \
                        self.c["stale"] if a.status == "stale" else self.c["dim"]
                elif j == 1:
                    attr = self.c[a.tool]
                elif a.status == "done":
                    attr = self.c["dim"]
                if selected:
                    attr |= curses.A_REVERSE
                self.put(y, x, fit(c, wd) + " ", attr)
                x += wd + 1
            tail = fit(task_label(a), max(0, w - x - 1))
            self.put(y, x, tail, (self.c["dim"] if a.status == "done" else 0)
                     | (curses.A_REVERSE if selected else 0))

        if detail_h and self.sel_key in keys:
            self.draw_detail(vis[keys.index(self.sel_key)], h - 1 - detail_h, detail_h, w, now)

    def draw_detail(self, a, y0, hgt, w, now):
        self.put(y0, 0, "─" * w, self.c["dim"])
        who = "Claude Code" if a.tool == "claude" else "Codex"
        bits = [f"{who} subagent", f"depth {a.depth}"]
        if a.nkids:
            bits.append(f"{a.nkids} subagent{'s' if a.nkids > 1 else ''} under it")
        parent = next((p for p in self.agents if p.key == a.parent), None)
        if a.background:
            bits.append("background")
        lines = [
            ("agent", f"{a.kind or '?'}   ({', '.join(bits)})"),
            ("model", f"{a.model or '?'}  ·  effort {a.effort or '-'}"),
            ("where", f"{tilde(a.cwd)}  ·  session {a.session[:8]}"),
            ("now", a.now or "-"),
        ]
        if parent:
            lines.insert(1, ("parent", f"{parent.kind or '?'}  ·  {task_label(parent)}"))
        if a.tool == "codex":
            lines.insert(1, ("name", task_label(a)))
        else:
            lines.insert(1, ("task", a.name or "-"))
        y = y0 + 1
        for label, val in lines:
            self.put(y, 1, f"{label:>6}", self.c["dim"])
            self.put(y, 9, one_line(val, w), 0)
            y += 1
        label, body = ("result", a.last_text) if a.status != "running" and a.last_text else \
            ("prompt", a.prompt) if a.prompt else ("said", a.last_text)
        room = y0 + hgt - y
        if room > 0 and body:
            wrapped = textwrap.wrap(" ".join(body.split()), max(10, w - 10))
            self.put(y, 1, f"{label:>6}", self.c["dim"])
            for i, ln in enumerate(wrapped[:room]):
                if i == room - 1 and len(wrapped) > room:
                    ln = ln[: max(0, len(ln) - 1)] + "…"
                self.put(y + i, 9, ln, 0)


def view(hours, popup, linger, layout=None):
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or os.getenv("TERM") in (None, "", "dumb"):
        print_list(hours)
        return
    os.makedirs(VIEWS, mode=0o700, exist_ok=True)
    mark = os.path.join(VIEWS, str(os.getpid()))
    open(mark, "w").close()
    try:
        curses.wrapper(lambda scr: View(scr, hours, popup, linger, layout).run())
    except KeyboardInterrupt:
        pass
    finally:
        try:
            os.unlink(mark)
        except OSError:
            pass


# ---------------------------------------------------------------- watcher

def view_open():
    """True if some `view` is running (each leaves a file named after its pid)."""
    try:
        names = os.listdir(VIEWS)
    except OSError:
        return False
    alive = False
    for n in names:
        try:
            os.kill(int(n), 0)
            alive = True
        except (ValueError, ProcessLookupError):
            try:
                os.unlink(os.path.join(VIEWS, n))
            except OSError:
                pass
        except PermissionError:
            alive = True
    return alive


# Arguments before the child program, in detection order.
TERMINALS = {
    "gnome-terminal": ["--"],
    "kgx": ["--"],
    "ptyxis": ["--new-window", "--"],
    "konsole": ["-e"],
    "xfce4-terminal": ["-x"],
    "kitty": [],
    "alacritty": ["-e"],
    "wezterm": ["start", "--"],
    "foot": [],
    "xterm": ["-e"],
    "x-terminal-emulator": ["-e"],
}


def terminal_cmd(inner):
    """Keep the child argv intact, including checkout paths with spaces."""
    for key in ("AGENTWATCH_TERMINAL", "TERMINAL"):
        try:
            prefix = shlex.split(os.getenv(key, ""))
        except ValueError:
            continue
        if not prefix:
            continue
        if key == "AGENTWATCH_TERMINAL":  # explicit command prefix, as supplied
            return prefix + inner
        if shutil.which(prefix[0]):
            break
    else:
        terminal = next((t for t in TERMINALS if shutil.which(t)), None)
        if not terminal:
            return None
        prefix = [terminal]

    name = os.path.basename(prefix[0])
    if prefix[-1] in ("--", "-e", "-x", "--execute"):
        return prefix + inner
    if name == "gnome-terminal":
        geometry = "100x12" if load_settings()["layout"] == "compact" else "124x26"
        prefix += ["--title=agentwatch", f"--geometry={geometry}"]
    if name == "wezterm" and "start" in prefix:
        return prefix + ["--"] + inner
    return prefix + TERMINALS.get(name, ["-e"]) + inner


def open_terminal(hours, linger):
    inner = [sys.executable, os.path.abspath(__file__), "view", "--popup",
             "--hours", str(hours), "--linger", str(linger)]
    cmd = terminal_cmd(inner)
    if not cmd:
        log("no terminal program found (set AGENTWATCH_TERMINAL)")
        return False
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except OSError as e:
        log(f"could not open a terminal: {e}")
        return False


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def watch(hours, linger):
    sc = Scanner(hours)
    seen = {a.key for a in sc.scan()}
    log(f"watching ({len(seen)} subagents already known)")
    last_open = 0
    while True:
        time.sleep(POLL)
        try:
            agents = sc.scan()
        except Exception as e:  # keep watching whatever one log file does
            log(f"scan failed: {e!r}")
            continue
        new = [a for a in agents if a.key not in seen]
        for a in new:
            seen.add(a.key)
            log(f"new: {a.tool} {a.kind or '?'} {short_model(a.model)} {a.effort or '-'}"
                f" {task_label(a)!r} ({a.status})")
        if any(a.status == "running" for a in new) and not view_open() \
                and time.time() - last_open > 10:
            if open_terminal(hours, linger):
                last_open = time.time()
                log("opened a view")


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(prog="agentwatch", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    for name, choices in (("layout", LAYOUTS), ("theme", tuple(THEMES))):
        p = sub.add_parser(name, help=f"show or set the saved {name}")
        p.add_argument("value", nargs="?", help=", ".join(choices))
    for name in ("view", "list", "watch"):
        p = sub.add_parser(name)
        p.add_argument("--hours", type=float, default=6,
                       help="show subagents active in the last N hours (default 6)")
        if name == "view":
            g = p.add_mutually_exclusive_group()
            for layout in LAYOUTS:
                g.add_argument("--" + layout, dest="layout", action="store_const", const=layout,
                               help=f"{layout} this time, without changing the saved layout")
        if name in ("view", "watch"):
            p.add_argument("--linger", type=int, default=30,
                           help="popup closes N s after the last subagent ends (default 30)")
        if name == "view":
            p.add_argument("--popup", action="store_true",
                           help="opened by the watcher: closes itself when all are done")
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ["--" + name for name in LAYOUTS]:
        argv = ["view", *argv]
    args = ap.parse_args(argv)
    cmd = args.cmd
    if cmd == "layout":
        sys.exit(setting_cmd("layout", args.value, LAYOUTS))
    elif cmd == "theme":
        sys.exit(setting_cmd("theme", args.value, tuple(THEMES)))
    elif cmd == "list":
        print_list(args.hours)
    elif cmd == "watch":
        try:
            watch(args.hours, args.linger)
        except KeyboardInterrupt:
            pass
    else:
        view(args.hours, args.popup, args.linger, args.layout)


if __name__ == "__main__":
    main()
