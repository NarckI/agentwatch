# agentwatch

A live terminal list of the subagents that Claude Code and Codex start: which tool, agent type/name, model, reasoning effort, running or done, time, tokens, what it is doing now and its task. A small background watcher opens a terminal with the list whenever a new subagent starts. Top-level `codex exec` runs (Codex started from a script or by another agent) are listed too, as `delegated`.

```
agentwatch                 # live list in this terminal (q quits, up/down select, h hide done,
                           #   v cycles table → cards → compact, t changes theme, both save)
agentwatch layout compact  # save the layout in ~/.config/agentwatch/config.json
agentwatch theme ocean     # default, ocean, forest, sunset, mono, contrast
agentwatch --compact       # one run only, also --table or --cards
agentwatch list            # print once
agentwatch start | stop | restart | status | log
agentwatch autostart on    # run the watcher at login (GNOME autostart)
```

Compact shows one agent per line. Tree guides show nesting, and ✻ marks Claude while ◇ marks Codex
(`*` and `o` without UTF-8). Each row shows the agent, model, effort, status, elapsed time,
output/context tokens and the current tool call or task. Long text is clipped to fit.

With compact saved, new GNOME Terminal popups open at 100×12, enough for ten agents
between the header and footer. Table and cards use 124×26. Below 20 terminal rows,
cards use a single glyph and one line of task text.

Watcher popups close 30 seconds after the last running agent finishes. Change the
delay with `agentwatch start --linger N`. Press **Space** or **Enter** to keep a
popup open. Using `h`, `v`, `t` or `r` also keeps it open. Arrows, `j`/`k`, scrolling
and focus changes leave the countdown alone. Press `q` to quit a popup. A manually
opened view stays open.

A new running agent cancels the countdown. Done and stale rows never delay closing.
When a log has no completion signal, a popup stops waiting after two minutes
without a log write, then starts the countdown. A long silent tool call can
therefore outlast its popup. Regular views use ten minutes for stale status.

Reads only local logs (`~/.claude/projects/*/*/subagents/`, `~/.codex/sessions/`). Python 3 stdlib, no dependencies. Tests: `python3 -m unittest`.
