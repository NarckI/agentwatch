# agentwatch

A live terminal list of the subagents that Claude Code and Codex start: which tool, agent type/name, model, reasoning effort, running or done, time, tokens, what it is doing now and its task. A small background watcher opens a terminal with the list whenever a new subagent starts.

```
agentwatch                 # live list in this terminal (q quits, up/down select, h hide done)
agentwatch list            # print once
agentwatch start | stop | restart | status | log
agentwatch autostart on    # run the watcher at login (GNOME autostart)
```

Reads only local logs (`~/.claude/projects/*/*/subagents/`, `~/.codex/sessions/`). Python 3 stdlib, no dependencies. Tests: `python3 -m unittest`.
