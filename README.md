# agentwatch

A live terminal list of the subagents that Claude Code and Codex start: which tool, agent type/name, model, reasoning effort, running or done, time, tokens, what it is doing now and its task. A small background watcher opens a terminal with the list whenever a new subagent starts. Top-level `codex exec` runs (Codex started from a script or by another agent) are listed too, named after what their prompt asks for (`delegated` if it doesn't say).

**No setup needed.** On Linux with Bash and Python 3, run `./agentwatch` from
the clone. No hooks, settings edits, API keys or extra Python packages are needed.
Either tool works on its own. With no matching logs, the view stays empty and
waits for activity. Piping the output gives a single snapshot.

Optionally, `./install.sh` links the launcher into `~/.local/bin` and
warns if that directory is missing from `PATH`. Keep the clone in place.

```
./agentwatch                 # live list in this terminal (q quits, up/down select, h hide done,
                           #   v cycles table → cards → compact, t changes theme, both save)
./agentwatch layout compact  # save the layout in ~/.config/agentwatch/config.json
./agentwatch theme ocean     # default, ocean, forest, sunset, mono, contrast
./agentwatch --compact       # one run only, also --table or --cards
./agentwatch list            # print once
./agentwatch start | stop | restart | status | log
./agentwatch autostart on    # run the watcher at login (XDG desktops)
```

Compact shows one agent per line. Tree guides show nesting, and ✻ marks Claude while ◇ marks Codex
(`*` and `o` without UTF-8). Each row shows the agent, model, effort, status, elapsed time,
output/context tokens and the current tool call or task. Long text is clipped to fit.

With compact saved, new GNOME Terminal popups open at 100×12, enough for ten agents
between the header and footer. Table and cards use 124×26. Below 20 terminal rows,
cards use a single glyph and one line of task text.

Watcher popups close 30 seconds after the last running agent finishes. Change the
delay with `./agentwatch start --linger N`. Press **Space** or **Enter** to keep a
popup open. Using `h`, `v`, `t` or `r` also keeps it open. Arrows, `j`/`k`, scrolling
and focus changes leave the countdown alone. Press `q` to quit a popup. A manually
opened view stays open.

A new running agent cancels the countdown. Done and stale rows never delay closing.
When a log has no completion signal, a popup stops waiting after two minutes
without a log write, then starts the countdown. A long silent tool call can
therefore outlast its popup. Regular views use ten minutes for stale status.

## Automatic discovery

Every scan combines local Claude Code `projects/` and Codex `sessions/`
logs from the following locations. You can start agentwatch before either
tool writes its first log.

- `~/.claude` and `~/.codex`, plus `CLAUDE_CONFIG_DIR` and `CODEX_HOME` when set
- Tool folders such as `~/.config/claude` and `~/.local/share/codex` under
  `~/.config`, `~/.local/share`, `~/.local/state`, `XDG_CONFIG_HOME`,
  `XDG_DATA_HOME` and `XDG_STATE_HOME`
- Flatpak homes under `~/.var/app/*`, Snap homes under `~/snap/*/current`
  and `~/snap/*/common`, and macOS `~/Library/Application Support`
- Claude Code and OpenAI extension folders in VS Code, VS Code Insiders,
  Cursor and VSCodium, including global, profile and workspace storage and
  extension host logs

Agentwatch counts symlinked paths once. It reads the same agent and rollout
JSONL formats in all locations. When the list is empty, it names any tools
whose log folders are missing. The live view keeps checking automatically.

Saved preferences and optional login startup use `XDG_CONFIG_HOME`
(default `~/.config`). Run `./agentwatch autostart off` to disable login startup.
Watcher files use `$XDG_RUNTIME_DIR/agentwatch` or, if unset,
`${XDG_CACHE_HOME:-~/.cache}/agentwatch/run`.

Popups need a graphical session and an installed terminal. The watcher tries
`$TERMINAL`, then GNOME Terminal, kgx, Ptyxis, Konsole, xfce4-terminal, kitty,
Alacritty, WezTerm, foot, xterm and x-terminal-emulator. An explicit command
prefix such as `AGENTWATCH_TERMINAL="kitty -e"` takes priority.

Run the tests with `python3 -m unittest`.
