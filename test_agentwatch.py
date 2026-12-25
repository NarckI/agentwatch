"""Tests for agentwatch: fake Claude Code and Codex logs in a temp folder."""
import json
import os
import shutil
import subprocess
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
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


class DiscoveryTests(Base):
    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home [test]"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def check_layout(self, claude, codex):
        expected = []
        for folder in claude:
            self.claude = self.home / folder
            expected.append(os.path.realpath(self.claude_agent()))
        for folder in codex:
            self.codex = self.home / folder
            expected.append(os.path.realpath(self.codex_agent()))
        self.assertCountEqual([a.key for a in aw.Scanner().scan(self.now)], expected)

    def test_merge_defaults_and_environment(self):
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME",
                    "XDG_DATA_HOME", "XDG_STATE_HOME"):
            os.environ[key] = str(self.home / key)
        bases = [".config", ".local/share", ".local/state",
                 "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"]
        self.check_layout([".claude", "CLAUDE_CONFIG_DIR"] + [b + "/claude" for b in bases],
                          [".codex", "CODEX_HOME"] + [b + "/codex" for b in bases])
        self.assertEqual(len(self.scanner().scan(self.now)), 2)

    def test_sandboxes_and_macos(self):
        self.check_layout([".var/app/app.one/.claude", ".var/app/app.two/config/claude",
                           "snap/test/current/.claude", "Library/Application Support/Claude Code"],
                          [".var/app/app.one/data/codex", "snap/test/current/.config/codex",
                           "snap/other/common/.codex", "Library/Application Support/Codex"])

    def test_editor_storage(self):
        self.check_layout([
            ".config/Code/User/globalStorage/anthropic.claude-code/.claude",
            "snap/code/current/.config/Code - Insiders/User/workspaceStorage/abc/anthropic.claude-code",
            ".config/Cursor/logs/123/window1/exthost/anthropic.claude-code",
        ], [
            "Library/Application Support/Cursor/User/globalStorage/openai.chatgpt",
            ".var/app/com.vscodium.codium/config/VSCodium/User/globalStorage/openai.chatgpt/.codex",
            ".config/Code/User/profiles/abc/globalStorage/openai.codex/codex",
        ])

    def test_rescan_and_aliases(self):
        scanner = aw.Scanner()
        self.assertEqual(scanner.scan(self.now), [])
        self.assertIn("Claude Code and Codex logs not found", scanner.empty_message())
        self.claude = self.home / ".claude"
        self.claude_agent()
        (self.home / ".config").mkdir()
        (self.home / ".config/claude").symlink_to(self.claude)
        self.assertEqual(len(scanner.scan(self.now)), 1)
        self.assertEqual(len(scanner.projects), 1)
        self.assertTrue(scanner.empty_message().startswith("Codex logs not found"))
        self.codex = self.home / ".codex"
        log = Path(self.codex_agent())
        log.with_name("rollout-alias.jsonl").symlink_to(log)
        self.assertEqual(len(scanner.scan(self.now)), 2)
        self.assertNotIn("not found", scanner.empty_message())


class PortabilityTests(Base):
    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home [sample]"
        self.root = self.home / "agent 100%"
        self.root.mkdir(parents=True)
        for file in ("agentwatch", "agentwatch.py", "install.sh"):
            shutil.copy2(Path(__file__).with_name(file), self.root)
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}

    def cli(self, *args, program=None):
        return subprocess.run([program or self.root / "agentwatch", *args],
                              cwd=self.home, env=self.env, text=True,
                              capture_output=True, check=True, timeout=10)

    def test_empty_home(self):
        for args in ((), ("list",)):
            result = self.cli(*args)
            self.assertIn("No subagents", result.stdout)
            self.assertIn("Claude Code and Codex logs not found", result.stdout)
            self.assertIn("Claude Code or Codex", result.stdout)
            self.assertFalse(result.stderr)
        self.assertEqual(list(self.home.iterdir()), [self.root])

    def test_log_roots(self):
        self.claude_agent()
        self.codex_agent()
        self.env["CLAUDE_CONFIG_DIR"] = self.claude
        self.assertIn("Explore", self.cli("list").stdout)
        del self.env["CLAUDE_CONFIG_DIR"]
        self.env["CODEX_HOME"] = self.codex
        self.assertIn("Dalton", self.cli("list").stdout)
        del self.env["CODEX_HOME"]
        Path(self.claude).rename(self.home / ".claude")
        Path(self.codex).rename(self.home / ".codex")
        output = self.cli("list").stdout
        self.assertIn("Explore", output)
        self.assertIn("Dalton", output)

    def test_install_and_autostart(self):
        install = self.root / "install.sh"
        link = self.home / ".local/bin/agentwatch"
        self.assertIn("PATH", self.cli(program=install).stderr)
        self.assertEqual(link.resolve(), self.root / "agentwatch")
        self.env["PATH"] = str(link.parent) + ":" + self.env["PATH"]
        self.assertFalse(self.cli(program=install).stderr)
        self.env["XDG_CONFIG_HOME"] = str(self.home / "settings")
        self.cli("autostart", "on", program=link)
        desktop = self.home / "settings/autostart/agentwatch.desktop"
        target = str(link.resolve()).replace("%", "%%")
        self.assertIn(f'Exec="{target}" start', desktop.read_text().splitlines())
        self.assertNotIn("OnlyShowIn", desktop.read_text())
        self.cli("autostart", "off")
        self.assertFalse(desktop.exists())
        self.cli("layout", "compact")
        self.assertTrue((self.home / "settings/agentwatch/config.json").exists())

    def test_watcher_runtime(self):
        for key, directory in ((None, ".cache/agentwatch/run"),
                               ("XDG_CACHE_HOME", "cache/agentwatch/run"),
                               ("XDG_RUNTIME_DIR", "runtime/agentwatch")):
            if key:
                self.env[key] = str(self.home / directory.split("/")[0])
            run = self.home / directory
            try:
                self.assertIn("Watcher started", self.cli("start").stdout)
                self.assertTrue((run / "watch.pid").exists())
                self.assertIn("watching", self.cli("log").stdout)
                self.assertIn("already running", self.cli("start").stdout)
            finally:
                self.cli("stop")
            self.assertFalse((run / "watch.pid").exists())

    def test_popup_from_new_log(self):
        terminal = self.home / "wezterm"
        terminal.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/args"\n')
        terminal.chmod(0o700)
        self.env.update(TERMINAL="wezterm", CLAUDE_CONFIG_DIR=self.claude,
                        PATH=str(self.home) + ":" + self.env["PATH"])
        args = self.home / "args"
        try:
            self.cli("start")
            self.claude_agent()
            for _ in range(50):
                if args.exists() and "--popup" in args.read_text():
                    break
                time.sleep(0.1)
            self.assertTrue(args.exists(), self.cli("log").stdout)
            argv = args.read_text().splitlines()
            self.assertEqual(argv[:2], ["start", "--"])
            self.assertEqual(argv[3:6], [str(self.root / "agentwatch.py"), "view", "--popup"])
        finally:
            self.cli("stop")

    def test_terminal_detection(self):
        inner = ["python3", "a path/test.py", "view"]
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(aw.shutil, "which") as which:
            for name, flags in (("kgx", ["--"]), ("ptyxis", ["--new-window", "--"]),
                                ("konsole", ["-e"]), ("xfce4-terminal", ["-x"]),
                                ("kitty", []), ("alacritty", ["-e"]),
                                ("wezterm", ["start", "--"]), ("foot", []),
                                ("xterm", ["-e"]), ("x-terminal-emulator", ["-e"])):
                which.side_effect = lambda t: t == name
                self.assertEqual(aw.terminal_cmd(inner), [name] + flags + inner)
            which.side_effect = lambda t: t in ("kitty", "wezterm")
            os.environ["TERMINAL"] = "wezterm"
            self.assertEqual(aw.terminal_cmd(inner), ["wezterm", "start", "--"] + inner)
            os.environ["TERMINAL"] = "missing"
            self.assertEqual(aw.terminal_cmd(inner), ["kitty"] + inner)
            which.side_effect = lambda t: False
            self.assertIsNone(aw.terminal_cmd(inner))


class PopupTests(Base):
    def test_timer_counts_only_running_agents(self):
        stale = aw.Agent("claude", "stale")
        stale.status = "stale"
        done = aw.Agent("codex", "done")
        done.status = "done"
        agents = [stale, done]
        deadline, close = aw.popup_timer(agents, 0, 30, None)
        self.assertEqual((deadline, close), (30, False))
        self.assertEqual(aw.popup_timer([], 29, 30, deadline), (30, False))
        self.assertEqual(aw.popup_timer(agents, 30, 30, deadline), (30, True))
        self.assertEqual(aw.popup_timer(agents, 30, 30, deadline, pinned=True), (None, False))
        self.assertEqual(aw.popup_timer([], 0, 0, None), (0, True))

    def test_new_run_at_expiry_restarts_linger(self):
        running = aw.Agent("codex", "other")
        deadline, close = aw.popup_timer([running], 30, 30, 30)
        self.assertEqual((deadline, close), (None, False))
        self.assertEqual(aw.popup_timer([], 34, 30, deadline), (64, False))

    def test_only_deliberate_commands_pin(self):
        for k in [aw.curses.KEY_UP, aw.curses.KEY_DOWN, aw.curses.KEY_RESIZE,
                  aw.curses.KEY_MOUSE, -1, 27, *b"jkxq"]:
            self.assertFalse(aw.keeps_open(k), k)
        for k in [aw.curses.KEY_ENTER, *b" \r\nhvtr"]:
            self.assertTrue(aw.keeps_open(k), k)

    def test_split_wheel_focus_mouse_and_control_sequences(self):
        decoder = aw.PopupInput()
        keys = []
        for byte in (b"\x1b[A\x1bOB\x1b[I\x1b[O\x1b[<64;3;5M\x1b[M hq"
                     b"\x1b[?1004h\x1b[1;2t"):
            decoder.feed(-1)
            key = decoder.feed(byte)
            if key != -1:
                keys.append(key)
        self.assertEqual(keys, [aw.curses.KEY_UP, aw.curses.KEY_DOWN])
        self.assertTrue(aw.keeps_open(decoder.feed(ord(" "))))

    def test_view_rechecks_at_expiry_even_with_short_linger(self):
        screen = mock.Mock()
        screen.getch.side_effect = [aw.curses.KEY_DOWN, ord("j"), -1]
        running = aw.Agent("codex", "new")
        with mock.patch.object(aw.curses, "has_colors", return_value=False), \
                mock.patch.object(aw.curses, "curs_set"), \
                mock.patch.object(aw.time, "monotonic", side_effect=[0, 1, 3, 4]):
            view = aw.View(screen, 6, True, 1, "compact")
            view.draw = mock.Mock()
            view.scanner.scan = mock.Mock(side_effect=[[], [running], [], []])
            view.run()
        self.assertEqual(view.scanner.scan.call_count, 4)
        self.assertEqual(view.deadline, 4)
        self.assertFalse(view.pinned)

    def test_quiet_unfinished_logs_age_out_and_resume(self):
        log = self.claude_agent()
        self.codex_agent()
        sc = self.scanner()
        later = self.now + aw.POPUP_STALE + 2
        self.assertEqual([a.status for a in sc.scan(later)], ["running", "running"])
        agents = sc.scan(later, aw.POPUP_STALE)
        self.assertEqual([a.status for a in agents], ["stale", "stale"])
        self.assertEqual(aw.popup_timer(agents, 0, 30, None), (30, False))
        os.utime(log, (later, later))
        self.assertEqual(aw.popup_timer(sc.scan(later, aw.POPUP_STALE), 1, 30, 30),
                         (None, False))

    def test_claude_end_turn_without_finished(self):
        log = self.claude_agent()
        write_lines(log, [{"type": "assistant", "message": {"stop_reason": "end_turn"}}], "a")
        sc = self.scanner()
        self.assertEqual(sc.scan(self.now)[0].status, "done")
        write_lines(log, [{"type": "user", "message": {"content": "again"}}], "a")
        self.assertEqual(sc.scan(self.now)[0].status, "running")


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
    def test_review_subagent(self):
        path = Path(self.codex_agent()).with_name("rollout-review.jsonl")
        write_lines(path, [{"type": "session_meta", "payload": {
            "id": "r1", "parent_thread_id": "c1", "thread_source": "subagent",
            "source": {"subagent": "review"}}}])
        parent, review = self.scanner().scan(self.now)
        self.assertEqual(review.kind, "review")
        self.assertEqual(review.parent, parent.key)
        self.assertFalse(review.exec)

    def test_subagent_without_spawn_details(self):
        for source in ("cli", "exec", {}, {"subagent": None}, {"subagent": {}},
                       {"subagent": {"thread_spawn": "unknown"}}):
            with self.subTest(source=source):
                agent = aw.CodexTracker("unused", {
                    "source": source, "thread_source": "subagent", "parent_thread_id": "p1"
                }).a
                self.assertEqual(agent.kind, "subagent")
                self.assertEqual(agent.session, "p1")
                self.assertFalse(agent.exec)

    def test_bad_meta_isolated_and_logged_once(self):
        path = Path(self.codex_agent()).with_name("rollout-bad.jsonl")
        write_lines(path, [{"type": "session_meta", "payload": ["bad"]}])
        scanner = self.scanner()
        with mock.patch.object(aw, "log") as log:
            for _ in range(2):
                self.assertEqual([a.thread for a in scanner.scan(self.now)], ["c1"])
            log.assert_called_once()
            self.assertIn(str(path), log.call_args.args[0])

    def test_bad_update_isolated_and_logged_once(self):
        self.claude_agent()
        write_lines(self.codex_agent(), [{"type": "event_msg", "payload": {
            "type": "token_count", "info": "bad"}}], "a")
        scanner = self.scanner()
        with mock.patch.object(aw, "log") as log:
            for _ in range(2):
                self.assertEqual([a.tool for a in scanner.scan(self.now)], ["claude"])
            log.assert_called_once()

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

    def codex_session(self, name, meta, prompt="Fix   the\nbug"):
        day = datetime.fromtimestamp(self.now).strftime("%Y/%m/%d")
        d = os.path.join(self.codex, "sessions", day)
        os.makedirs(d, exist_ok=True)
        t = self.now - 20
        write_lines(os.path.join(d, name), [
            {"type": "session_meta", "timestamp": iso(t),
             "payload": dict({"id": name, "timestamp": iso(t), "cwd": "/x"}, **meta)},
            {"type": "event_msg", "timestamp": iso(t + 1), "payload": {"type": "task_started"}},
            {"type": "event_msg", "timestamp": iso(t + 1),
             "payload": {"type": "user_message", "message": prompt}} if prompt else
            {"type": "response_item", "timestamp": iso(t + 1), "payload": {
                "type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "# AGENTS.md instructions for /x\n..."},
                    {"type": "input_text", "text": "<environment_context>...</environment_context>"},
                    {"type": "input_text", "text": "Make it\n compact"}]}},
            {"type": "turn_context", "timestamp": iso(t + 1),
             "payload": {"model": "gpt-6.3", "effort": "high"}},
        ])

    def test_exec_final_answer_abort_and_restart(self):
        self.codex_session("rollout-exec.jsonl", {"source": "exec", "thread_source": "user"})
        sc = self.scanner()
        log = sc.scan(self.now)[0].key
        for phase, status in [("commentary", "running"), ("final_answer", "done")]:
            write_lines(log, [{"type": "response_item", "payload": {
                "type": "message", "role": "assistant", "phase": phase}}], "a")
            self.assertEqual(sc.scan(self.now)[0].status, status)
        for event, status in [("task_started", "running"), ("turn_aborted", "done")]:
            write_lines(log, [{"type": "event_msg", "payload": {"type": event}}], "a")
            self.assertEqual(sc.scan(self.now)[0].status, status)

    def test_exec_session_named_after_prompt(self):
        self.codex_session("rollout-exec.jsonl", {"source": "exec", "thread_source": "user",
                                                  "originator": "codex_exec"})
        self.codex_session("rollout-tui.jsonl", {"source": "cli", "thread_source": "user"})
        (a,) = self.scanner().scan(self.now)
        self.assertTrue(a.exec)
        self.assertEqual((a.kind, a.name, a.status, a.effort), ("exec", "Fix bug", "running", "high"))
        self.assertEqual(a.task, "Fix the bug")
        self.assertEqual(aw.agent_title(a), "Fix bug (exec)")
        self.assertEqual(a.parent, None)

    def test_exec_prompt_from_response_item(self):
        self.codex_session("rollout-exec.jsonl", {"source": "exec", "thread_source": "user"},
                           prompt="")
        (a,) = self.scanner().scan(self.now)
        self.assertEqual((a.name, aw.task_label(a)), ("Make it compact", "Make it compact"))

    def test_exec_without_prompt_keeps_fallback_name(self):
        self.codex_session("rollout-exec.jsonl", {"source": "exec", "thread_source": "user"},
                           prompt=" ")
        (a,) = self.scanner().scan(self.now)
        self.assertEqual((a.name, aw.task_label(a)), ("delegated", "delegated"))

    def test_exec_name(self):
        audit = "Read-only audit. Do NOT edit files.\nApp: shop, a demo.\nScope: {}, docs.\nLook for bugs."
        for prompt, name in [
            (audit.format("server.py"), "Audit server.py"),
            (audit.format("public/app.js"), "Audit public/app.js"),
            ("You are a recipe parser. Convert the raw recipe below into JSON.", "Convert raw recipe below"),
            ("Read NOTES.md first.\n\nTask: make the search box remember filters.", "Make search box remember filters"),
            ("# Task: refresh the `index` page\n\n## Scope (strict)\n- only that", "Refresh index page"),
            ("Fix a crash in the parser (this repo). Read README first.", "Fix crash in parser"),
            ("Run ./tool (a small script)", "Run ./tool"),
            ("Look at examples/01-a-long-folder-name/ first", "Look at examples/01-a-long-fold…"),
            ("Fix the search box\nthat forgets filters.\nBe quick", "Fix search box that forgets"),
            ("Read the README", "Read README"),
            ("Hi!", "Hi"),
            ("x" * 80, "X" + "x" * 30 + "…"),
            ("", "delegated"), ("--- ...", "delegated"),
        ]:
            with self.subTest(prompt=prompt[:40]):
                self.assertEqual(aw.exec_name(prompt), name)

    def test_exec_label_shows_name_and_differing_task(self):
        self.codex_session("rollout-exec.jsonl", {"source": "exec", "thread_source": "user"},
                           prompt="You are careful. Sort the files.")
        (a,) = self.scanner().scan(self.now)
        self.assertEqual(aw.task_label(a), "Sort files: You are careful. Sort the files.")

    def test_exec_subagent_stays_subagent(self):
        self.codex_session("rollout-sub.jsonl", {"source": "exec", "thread_source": "subagent",
                                                 "agent_nickname": "Ada"})
        (a,) = self.scanner().scan(self.now)
        self.assertFalse(a.exec)
        self.assertEqual((a.kind, a.name, a.task), ("subagent", "Ada", ""))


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
        m = json.loads(Path(mp).read_text())
        m["parentAgentId"] = "top"
        Path(mp).write_text(json.dumps(m))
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

    def test_short_card(self):
        a = aw.Agent("claude", "child")
        a.name = "Review code"
        lines = aw.card_lines(a, a, 0, 38, True, short=True)
        self.assertEqual([t for _, _, t, role in lines if role == "claude"], ["✻"])
        self.assertLess(max(y for y, *_ in lines), aw.SHORT_CARD_HEIGHT - 1)
        self.assertIn("task Review code", [text for _, _, text, _ in lines])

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


class CompactTests(unittest.TestCase):
    def setUp(self):
        self.a = aw.Agent("codex", "child")
        self.a.prefix = "│  └─ "
        self.a.name, self.a.kind, self.a.task = "Sky", "worker", "/root/test"
        self.a.model, self.a.effort, self.a.start = "gpt-6", "high", 100
        self.a.out_tok, self.a.ctx_tok = 1500, 900

    def line(self, width=100, utf8=True):
        spans = aw.compact_line(self.a, 112, width, utf8)
        return "".join(text for _, text, _ in spans)

    def test_tree_and_fields(self):
        self.assertEqual(self.line(), "│  └─ ◇ Sky (worker) gpt-6 high running 12s 1.5k/900 /root/test")
        self.a.now = "Read files"
        self.assertTrue(self.line().endswith(" Read files"))

    def test_truncation(self):
        self.a.now = "Read\n" + "界" * 100
        line = self.line(70)
        self.assertTrue(line.isprintable() and line.endswith("…"))
        self.assertLessEqual(len(line) + line.count("界"), 70)
        self.assertEqual(self.line(0), "")
        self.assertEqual(len(self.line(12)), 12)

    def test_ascii_tree_and_glyphs(self):
        self.a.now = "café " * 50
        line = self.line(80, False)
        self.assertTrue(line.startswith("|  `- o Sky"))
        self.assertTrue(line.isascii() and line.endswith("."))
        self.a = aw.Agent("claude", "root")
        self.a.kind = "Explore"
        self.assertTrue(self.line().startswith("✻ Explore"))
        self.assertTrue(self.line(80, False).startswith("* Explore"))

    def test_scroll_to_eleventh_agent(self):
        screen = mock.Mock()
        screen.getmaxyx.return_value = (12, 100)
        with mock.patch.object(aw.curses, "has_colors", return_value=False):
            view = aw.View(screen, 6, False, 30, "compact")
        view.agents = [aw.Agent("codex", str(i)) for i in range(11)]
        for i, agent in enumerate(view.agents):
            agent.name = f"agent{i}"
        view.sel_key = view.agents[-1].key
        view.draw(112)
        rows = [(y, text) for (y, x, text, *_), _ in screen.addnstr.call_args_list
                if text.startswith("agent")]
        self.assertEqual(rows, [(i, f"agent{i} (codex)") for i in range(1, 11)])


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

    @mock.patch.object(aw.curses, "curs_set")
    @mock.patch.object(aw.curses, "has_colors", return_value=False)
    def test_v_cycles_and_saves(self, colors, cursor):
        with mock.patch.object(aw, "CONFIG", self.path):
            for expected in ("cards", "compact", "table"):
                screen = mock.Mock()
                screen.getch.side_effect = [ord("v"), ord("q")]
                view = aw.View(screen, 6, False, 30)
                view.scanner.scan = mock.Mock(return_value=[])
                view.draw = mock.Mock()
                view.run()
                self.assertEqual(aw.load_settings()["layout"], expected)

    def test_compact_override(self):
        with mock.patch.object(aw, "CONFIG", self.path), mock.patch.object(aw, "view") as view:
            aw.save_settings({"layout": "cards"})
            for args in (["--compact"], ["view", "--compact"]):
                aw.main(args)
                self.assertEqual(view.call_args.args[-1], "compact")
                self.assertEqual(aw.load_settings()["layout"], "cards")

    def test_popup_geometry(self):
        with mock.patch.object(aw, "CONFIG", self.path), mock.patch.dict(os.environ, AGENTWATCH_TERMINAL="", TERMINAL=""), \
                mock.patch.object(aw.shutil, "which", return_value="gnome-terminal"):
            for layout, size in (("table", "124x26"), ("cards", "124x26"), ("compact", "100x12")):
                aw.save_settings({"layout": layout})
                self.assertIn("--geometry=" + size, aw.terminal_cmd(["x"]))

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
