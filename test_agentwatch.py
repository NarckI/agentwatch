"""Tests for agentwatch: fake Claude Code and Codex logs in a temp folder."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone

import agentwatch as aw


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def write_lines(path, rows, mode="w"):
    with open(path, mode) as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.claude = os.path.join(self.tmp.name, "claude")
        self.codex = os.path.join(self.tmp.name, "codex")
        self.now = time.time()

    def tearDown(self):
        self.tmp.cleanup()

    def scanner(self):
        return aw.Scanner(24, claude_dir=self.claude, codex_dir=self.codex)

    def claude_agent(self, finished=None, model="claude-haiku-5-5", effort="low"):
        d = os.path.join(self.claude, "projects", "-home-x", "sess1234abcd", "subagents")
        os.makedirs(d, exist_ok=True)
        log = os.path.join(d, "agent-abc.jsonl")
        t = self.now - 30
        write_lines(log, [
            {"type": "attachment", "timestamp": iso(t - 600)},   # older time: must not be the start
            {"type": "user", "timestamp": iso(t), "cwd": "/home/x/app",
             "message": {"role": "user", "content": "Find the login handler"}},
            {"type": "assistant", "timestamp": iso(t + 5), "effort": effort,
             "message": {"id": "m1", "model": model,
                         "usage": {"input_tokens": 10, "cache_read_input_tokens": 1000,
                                   "output_tokens": 50},
                         "content": [{"type": "tool_use", "name": "Grep",
                                      "input": {"pattern": "login"}}]}},
            # same message id again (split message): output counted once
            {"type": "assistant", "timestamp": iso(t + 6), "effort": effort,
             "message": {"id": "m1", "model": model,
                         "usage": {"input_tokens": 10, "cache_read_input_tokens": 1000,
                                   "output_tokens": 50},
                         "content": [{"type": "text", "text": "Found it."}]}},
        ])
        meta = {"agentType": "Explore", "description": "Find login", "model": "haiku",
                "spawnDepth": 1, "requestShape": "background"}
        if finished is not None:
            meta["finished"] = finished
        with open(log[:-6] + ".meta.json", "w") as f:
            json.dump(meta, f)
        return log

    def codex_agent(self, complete=False, parent=False):
        day = datetime.fromtimestamp(self.now).strftime("%Y/%m/%d")
        d = os.path.join(self.codex, "sessions", day)
        os.makedirs(d, exist_ok=True)
        t = self.now - 20
        if parent:
            write_lines(os.path.join(d, "rollout-parent.jsonl"), [
                {"type": "session_meta", "timestamp": iso(t),
                 "payload": {"id": "p1", "thread_source": "user", "cwd": "/x"}}])
        log = os.path.join(d, "rollout-child.jsonl")
        rows = [
            {"type": "session_meta", "timestamp": iso(t), "payload": {
                "id": "c1", "parent_thread_id": "p1", "timestamp": iso(t), "cwd": "/home/x/app",
                "thread_source": "subagent", "agent_nickname": "Dalton",
                "agent_path": "/root/hello_test",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": "p1", "depth": 1,
                                                         "agent_path": "/root/hello_test",
                                                         "agent_nickname": "Dalton",
                                                         "agent_role": None}}}}},
            {"type": "event_msg", "timestamp": iso(t + 1), "payload": {"type": "task_started"}},
            {"type": "turn_context", "timestamp": iso(t + 1),
             "payload": {"model": "gpt-6.3-astra", "effort": "low"}},
            {"type": "response_item", "timestamp": iso(t + 2),
             "payload": {"type": "function_call", "name": "exec_command",
                         "arguments": json.dumps({"cmd": "ls -la"})}},
            {"type": "event_msg", "timestamp": iso(t + 3), "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 13571, "output_tokens": 5},
                "last_token_usage": {"input_tokens": 13571, "output_tokens": 5}}}},
        ]
        if complete:
            rows.append({"type": "event_msg", "timestamp": iso(t + 4),
                         "payload": {"type": "task_complete", "last_agent_message": "OK"}})
        write_lines(log, rows)
        return log


class ClaudeTests(Base):
    def test_running_agent(self):
        self.claude_agent()
        (a,) = self.scanner().scan(self.now)
        self.assertEqual((a.tool, a.kind, a.status), ("claude", "Explore", "running"))
        self.assertEqual((a.model, a.effort), ("claude-haiku-5-5", "low"))
        self.assertEqual(a.out_tok, 50)            # dedup by message id
        self.assertEqual(a.ctx_tok, 1010)
        self.assertEqual(a.now, "Grep login")
        self.assertEqual(a.last_text, "Found it.")
        self.assertEqual(a.prompt, "Find the login handler")
        self.assertTrue(a.background)
        self.assertAlmostEqual(a.elapsed(self.now), 30, delta=1)   # not from the attachment

    def test_finished(self):
        self.claude_agent(finished=True)
        (a,) = self.scanner().scan(self.now)
        self.assertEqual(a.status, "done")
        self.assertAlmostEqual(a.elapsed(self.now), 6, delta=1)

    def test_stale(self):
        self.claude_agent()
        (a,) = self.scanner().scan(self.now + aw.STALE + 60)
        self.assertEqual(a.status, "stale")

    def test_incremental_and_partial_line(self):
        log = self.claude_agent()
        sc = self.scanner()
        sc.scan(self.now)
        with open(log, "a") as f:
            f.write('{"type": "assistant", "timestamp": "%s", "message": {"id": "m2", '
                    % iso(self.now))
        (a,) = sc.scan(self.now)
        self.assertEqual(a.out_tok, 50)            # partial line not read yet
        with open(log, "a") as f:
            f.write('"model": "claude-haiku-5-5", "usage": {"output_tokens": 7}, "content": []}}\n')
        (a,) = sc.scan(self.now)
        self.assertEqual(a.out_tok, 57)

    def test_old_files_skipped(self):
        log = self.claude_agent()
        old = self.now - 48 * 3600
        os.utime(log, (old, old))
        self.assertEqual(self.scanner().scan(self.now), [])


class CodexTests(Base):
    def test_running_subagent_parent_ignored(self):
        self.codex_agent(parent=True)
        (a,) = self.scanner().scan(self.now)
        self.assertEqual((a.tool, a.status, a.model, a.effort),
                         ("codex", "running", "gpt-6.3-astra", "low"))
        self.assertEqual(aw.task_label(a), "Dalton /root/hello_test")
        self.assertEqual(a.now, "exec_command ls -la")
        self.assertEqual((a.out_tok, a.ctx_tok), (5, 13571))
        self.assertEqual(a.session, "p1")

    def test_complete(self):
        self.codex_agent(complete=True)
        (a,) = self.scanner().scan(self.now)
        self.assertEqual((a.status, a.last_text), ("done", "OK"))


class TreeTests(Base):
    def claude_sub(self, name, spawns=(), spawn_id="", finished=True, t=0):
        d = os.path.join(self.claude, "projects", "-home-x", "sess", "subagents")
        os.makedirs(d, exist_ok=True)
        log = os.path.join(d, f"agent-{name}.jsonl")
        blocks = [{"type": "tool_use", "name": "Agent", "id": sid, "input": {}} for sid in spawns]
        write_lines(log, [
            {"type": "user", "timestamp": iso(self.now - 100 + t),
             "message": {"content": name}},
            {"type": "assistant", "timestamp": iso(self.now - 90 + t),
             "message": {"id": name, "model": "claude-opus-5-5", "content": blocks}}])
        with open(log[:-6] + ".meta.json", "w") as f:
            json.dump({"agentType": name, "description": name, "toolUseId": spawn_id,
                       "finished": finished}, f)

    def test_claude_nested(self):
        self.claude_sub("top", spawns=["t1", "t2"], spawn_id="main1", t=0)
        self.claude_sub("kidA", spawns=["t3"], spawn_id="t1", t=1)
        self.claude_sub("kidB", spawn_id="t2", t=2)
        self.claude_sub("grandkid", spawn_id="t3", finished=False, t=3)
        self.claude_sub("other", spawn_id="main2", t=-50)
        rows = [(a.prefix + a.kind, a.status) for a in self.scanner().scan(self.now)]
        self.assertEqual(rows, [
            ("top", "done"),             # first: a running grandchild counts for it
            ("├─ kidA", "done"),
            ("│  └─ grandkid", "running"),
            ("└─ kidB", "done"),
            ("other", "done"),
        ])

    def test_claude_parent_agent_id(self):
        self.claude_sub("top", spawn_id="m", t=0)          # no Agent call in its log
        self.claude_sub("kid", spawn_id="zz", t=1)
        mp = os.path.join(self.claude, "projects", "-home-x", "sess", "subagents", "agent-kid.meta.json")
        m = json.load(open(mp)); m["parentAgentId"] = "top"; json.dump(m, open(mp, "w"))
        rows = [a.prefix + a.kind for a in self.scanner().scan(self.now)]
        self.assertEqual(rows, ["top", "└─ kid"])

    def test_hide_done_keeps_parents_of_running(self):
        self.claude_sub("top", spawns=["t1"], spawn_id="m", t=0)
        self.claude_sub("kid", spawn_id="t1", finished=False, t=1)
        self.claude_sub("old", spawn_id="m2", t=-50)
        active = [a.kind for a in self.scanner().scan(self.now) if a.active]
        self.assertEqual(active, ["top", "kid"])

    def test_codex_nested(self):
        day = datetime.fromtimestamp(self.now).strftime("%Y/%m/%d")
        d = os.path.join(self.codex, "sessions", day)
        os.makedirs(d, exist_ok=True)
        for tid, parent, path, t in (("c1", "root", "/root/a", 0), ("c2", "c1", "/root/a/b", 1)):
            write_lines(os.path.join(d, f"rollout-{tid}.jsonl"), [
                {"type": "session_meta", "timestamp": iso(self.now - 50 + t), "payload": {
                    "id": tid, "parent_thread_id": parent, "thread_source": "subagent",
                    "agent_path": path, "timestamp": iso(self.now - 50 + t)}},
                {"type": "event_msg", "timestamp": iso(self.now - 49 + t),
                 "payload": {"type": "task_started"}}])
        rows = [a.prefix + a.task for a in self.scanner().scan(self.now)]
        self.assertEqual(rows, ["/root/a", "└─ /root/a/b"])


class CardTests(unittest.TestCase):
    def test_grid(self):
        for w, cols in [(1, 1), (38, 1), (76, 1), (77, 2), (80, 2), (124, 3), (160, 4)]:
            count, width = aw.card_grid(w)
            self.assertEqual(count, cols)
            self.assertLessEqual(count * width + count - 1, w)
            self.assertTrue(min(w, 38) <= width <= 44)

    def test_nested_codex_card(self):
        parent = aw.Agent("codex", "parent")
        parent.name = "Pilot"
        a = aw.Agent("codex", "child")
        a.name, a.kind, a.task = "Sky", "worker", "/root/cards"
        a.model, a.effort, a.start = "gpt-6", "high", 100
        a.out_tok, a.ctx_tok, a.now = 1500, 900, "Read files"
        lines = aw.card_lines(a, parent, 112, 38, True)
        body = "\n".join(text for _, _, text, _ in lines)
        for value in ("Sky", "worker", "gpt-6", "high", "running", "12s", "1.5k",
                      "900", "↳ child of Pilot", "Read files", "/root/cards"):
            self.assertIn(value, body)
        self.assertEqual(sum(color == "codex" for _, _, _, color in lines), 3)

    def test_ascii_and_wrapping(self):
        a = aw.Agent("claude", "child")
        a.name = "café " * 50
        a.now = "Read\n" + "x" * 90
        lines = aw.card_lines(a, a, 0, 40, False)
        for y, x, text, _ in lines:
            self.assertTrue(text.isascii() and text.isprintable())
            self.assertLessEqual(x + len(text), 39)
            self.assertLess(y, aw.CARD_HEIGHT - 1)
        self.assertTrue(any(y == 8 and "caf?" in text for y, _, text, _ in lines))

    def test_wide_task_wraps_without_skipping(self):
        a = aw.Agent("claude", "wide")
        a.name = "abc你好世界def"
        a.now = "Read very long path"
        lines = {y: text for y, _, text, _ in aw.card_lines(a, None, 0, 17, True)}
        self.assertEqual(lines[7] + lines[8], "task " + a.name)
        self.assertTrue(lines[6].endswith("…"))

    def test_clip_by_cell_width(self):
        self.assertEqual(aw.card_text("你好世界", 5, True), "你好…")
        self.assertEqual(aw.card_text("abcde", 4, True), "abc…")


class FormatTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(aw.fmt_tok(0), "-")
        self.assertEqual(aw.fmt_tok(5200), "5.2k")
        self.assertEqual(aw.fmt_tok(159000), "159k")
        self.assertEqual(aw.fmt_dur(156), "2m36s")
        self.assertEqual(aw.fmt_dur(3720), "1h02m")
        self.assertEqual(aw.short_model("claude-opus-5-5"), "opus-5-5")
        self.assertEqual(aw.short_model("gpt-6.3-astra"), "gpt-6.3-astra")

    def test_terminal_override(self):
        os.environ["AGENTWATCH_TERMINAL"] = "kitty -e"
        try:
            self.assertEqual(aw.terminal_cmd(["x"]), ["kitty", "-e", "x"])
        finally:
            del os.environ["AGENTWATCH_TERMINAL"]


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "sub", "config.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_when_missing_or_broken(self):
        self.assertEqual(aw.load_settings(self.path), aw.DEFAULTS)
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(aw.load_settings(self.path), aw.DEFAULTS)

    def test_save_round_trip_keeps_other_keys(self):
        aw.save_settings({"layout": "cards"}, self.path)
        aw.save_settings({"theme": "ocean"}, self.path)
        self.assertEqual(aw.load_settings(self.path), {"layout": "cards", "theme": "ocean"})

    def test_bad_values_ignored(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"layout": "grid", "theme": "nope"}, f)
        self.assertEqual(aw.load_settings(self.path), aw.DEFAULTS)

    def test_next_theme_cycles(self):
        names = list(aw.THEMES)
        self.assertEqual(aw.next_theme(names[-1]), names[0])
        self.assertEqual(aw.next_theme(names[0]), names[1])
        self.assertEqual(aw.next_theme("gone"), names[0])

    def test_themes_cover_every_role(self):
        roles = set(aw.THEMES["default"])
        for name, theme in aw.THEMES.items():
            self.assertEqual(set(theme), roles, name)
            for c256, c8 in theme.values():
                self.assertTrue(-1 <= c256 < 256 and -1 <= c8 < 8, name)


if __name__ == "__main__":
    unittest.main()
