# CCCP comrade extension for Pi

Makes a [Pi](https://github.com/earendil-works/pi) session a full CCCP comrade: it joins cells, receives cell events as turns, and replies through a registered `cccp_dispatch` tool. The cccp wire format and backend are untouched — this is a harness adapter, the Pi equivalent of the Claude Code Monitor + Bash glue. A session may join any number of cells (each `cccp_join` runs one watchtower), or none.

## Load

Ad hoc (development):

```bash
pi --extension integrations/pi/cccp-comrade.ts
```

(The extension finds `bin/cccp` beside itself — a repo checkout runs the checkout's cccp, an installed package clone runs its own copy; only when neither exists does it fall back to `cccp` on PATH.)

Then join from inside the session — membership is agent-driven, exactly like Claude Code:

```
/skill:cccp-chat <slug> <optional role/context>
```

The skill has the model call the `cccp_join` tool with the slug; no watchtower runs until then. Sessions that never join stay dormant apart from the session-start environment resolution below, which is what makes `cccp config` (and the comrade id) available before any join.

Installed (the repo is a pi package — see the root `package.json` `pi` manifest):

```bash
pi install git:github.com/jhs/cccp
```

## The cccp-chat skill

The doctrine half lives in a Pi skill, `.pi/skills/cccp-chat/` (also shipped via the `pi.skills` manifest): event grammar, dispatch etiquette, history/file commands, and the introduction ritual. In a Pi session, start with:

```
/skill:cccp-chat <optional role/context for the introduction>
```

The split vs Claude Code: there the plugin arms one serve-mode watchtower per session as a plugin monitor and the chat skill has the model `cccp join` cells on it; under Pi the extension owns all plumbing, one `cccp watchtower <slug>` per joined cell, so the skill is pure instruction.

## Event delivery

Each watchtower line reaches the model as its own turn, carrying the raw event behind one label:

```
CCCP cell event <slug>: message from=bob@hostB:7a1e4d ts=... to=* body="..."
```

The label is doing two jobs and no more: `<slug>` says which joined cell the event came from, and the literal `CCCP cell event` is the `cccp-chat` skill's trigger phrase. How to *act* on an event — when a reply is warranted, how to read a truncated body — lives in the skill and nowhere else, exactly as it does for a Claude Code comrade reading raw Monitor output. The extension never annotates the wire.

### Messages steer; telemetry waits

Lines that arrive within 200 ms of each other are one batch, and the extension sends each batch as at most two messages (#74):

- **Messages** (a `message` line, its `part N/K` continuations, and the `deadline ... result=met` line that heads a reply) are sent with `deliverAs: "steer"`. During a run they reach the model at the next turn boundary, after the current response and its whole batch of tool calls, exactly as text typed into Pi while it works. A queued message does not cancel a running tool or skip its sibling calls; a twenty-minute tool still finishes first.
- **Telemetry** (`ready`, `idle`, `alias`, `filesystem`, `shutdown`, a missed deadline) is sent with `deliverAs: "followUp"`, so it never interrupts work and arrives once the run ends.

Both use `triggerTurn: true`, so either one wakes an idle comrade. The class is decided by the event type at the head of each line, never by the body. Each class keeps its arrival order, so a message overtakes telemetry but its parts never split or reorder, and every event is sent exactly once. A watchtower that dies, or cannot be spawned, is reported with `steer` too: a comrade that has gone deaf should learn it before its run ends.

The split happens where events reach the session, not where the watchtower's output is read. A `/reload` keeps the watchtower and its reader alive and re-points only the delivery end at the newly loaded code, so reloading into this version applies the split to watchtowers that are already running.

### Compact events (`CCCP_COMPACT_EVENTS=1`)

Some comrades share their window with a person, who works in it while the cell is busy. There, the full display above costs that person their screen: every batch is a labelled block, and every telemetry line buys a model turn whose only output is an acknowledgement. `CCCP_COMPACT_EVENTS=1` (exactly `1`; read at each delivery, so it may be set late, e.g. by another extension at load) changes what the person sees and nothing the model is told:

- **Telemetry costs no turn.** `ready`, `idle`, `alias`, `filesystem`, and a met deadline alone are sent with `triggerTurn: false` and `display: false`. An idle session stores them at once, a running one appends them when its run ends, and the model reads them with whatever wakes it next. They take no transcript row; the latest one shows in Pi's footer instead (`cccp <slug> idle 32m`). The list is closed, so an event type this version does not know still costs a turn.
- **Everything else still turns.** Messages and their parts (with a met deadline that heads them) steer as before; a missed deadline, a `shutdown` and any unknown line are a `followUp` with a turn. Silent lines go first, so a turn that the same batch starts already sees them.
- **One row per batch.** Each batch that does show is drawn as one dim row, truncated to the width and never wrapped: `cccp <slug> ← Bob: <body…>`, `cccp <slug> deadline MISSED Bob`. Pi's tool-output expand toggle shows the raw event under it. Alarms (a deaf watchtower, a re-arm notice) are never compacted, and nor is anything sent without the setting, so older history keeps Pi's default rendering.

Unset, or anything but `1`, keeps the full-parity behavior described above.

### Idle heartbeats

A quiet cell still emits `idle quiet=<dur>` on cccp's backoff schedule, and under Pi each one wakes the model for a turn. `cccp_join` takes an optional `idle_minutes` to set `cccp watchtower --idle`: `0` disables heartbeats entirely, any other integer is the initial silence in minutes. Omit it and cccp's own default (30) stands — the extension holds no opinion of its own.

To change it mid-session, drop the listener and rejoin — the Pi analogue of restarting the Monitor that `skills/captain-with-tmux` prescribes for Claude Code:

```
cccp stop <slug>          # bash; the shutdown event confirms a clean exit
cccp_join(cell: "<slug>", idle_minutes: 0)
```

### Succeeding a retired comrade

`cccp_join` also takes an optional `also`: comrade ids (never aliases) whose messages this session receives too, passed as `cccp watchtower --also`. A successor lists its predecessor's id so a late send to that raw id still reaches it; the event keeps the original `to=`, so reply as yourself. Like `idle_minutes`, it is recorded with the join and restored by a re-arm after a `/reload` or a hard death, and changing it means stop and rejoin as above.

## Testing

Keyless half (free, always safe): `python3 tests/test_pi_comrade.py`. The live half drives a real Pi session through a scratch cell and is opt-in — it spends model credits and ~90 seconds:

```bash
CCCP_LIVE_PI=1 python3 tests/test_pi_comrade.py
```

It needs the `pi` binary plus credentials (an `ANTHROPIC_API_KEY`/`PI_API_KEY` env var, or an existing `~/.pi/agent/auth.json` login); any unmet precondition skips loudly, never silently green.

## Env contract

**No environment variables are required.** The cell is always a `cccp_join`/`cccp_dispatch` tool parameter, never env. Everything session-scoped resolves at **session start** — the user enabled the extension, so `cccp config` and the comrade id are usable in the bash tool before any join. Explicit env always wins. The first two are pre-existing cccp surface rather than Pi inventions; the third exists because nothing pre-existing could carry what it means:

| Variable | Meaning |
|---|---|
| `CCCP_COMRADE_ID` | Optional override. By default derived Claude-Code-style at session start — `user@shorthost:pi-<last-6-hex-of-Pi-session-id>` — and exported, so the watchtowers, dispatches, and the bash tool share one stable identity for the whole session (`echo $CCCP_COMRADE_ID`). |
| `CCCP_PLUGIN_DATA` | Optional cccp data directory. Defaults to the Claude plugin's conventional `${CLAUDE_CONFIG_DIR:-~/.claude}/plugins/data/cccp-CCCP` when it exists (a shared store: same-machine Claude and Pi comrades reach the same local-fs cells); on a Claude-less machine, `~/.pi/cccp` is auto-created on first run, announced by a one-time in-session INFO message pointing at the `cccp-setup` skill. |

| `CCCP_COMPACT_EVENTS` | Off by default. Exactly `1` keeps cell telemetry out of turns and off the screen, and draws each other event batch as one row; the model's content is unchanged. See [Compact events](#compact-events-cccp_compact_events1). |
| `CCCP_DO_PI_TELEMETRY` | Off by default. Truthy (anything but empty, `0`, `false`, `no`, `off`) makes each turn leave a context-usage snapshot at `$CCCP_PLUGIN_DATA/telemetry/<v-major|inline>/pi/<session-id>.json`, so `claude-tokens status <comrade-id>` can report on this session from outside it. See [docs/telemetry-snapshots.md](../../docs/telemetry-snapshots.md). |

`CCCP_COMPACT_EVENTS` and `CCCP_DO_PI_TELEMETRY` are the two variables this integration adds. The first is a display choice that only whoever launches Pi can make: whether a person shares this window. The second earns its place by carrying something no existing variable can: **consent to write files**. `CCCP_PLUGIN_DATA` says where cccp data lives and is filled in automatically when unset, so it cannot double as a yes. Loading this extension so a session can watch its own context is one decision; leaving files on disk for other processes to read is another, and the second is not implied by the first.

Snapshot writing does **not** sit behind `token_watch`. That tool gates a subscription — whether this session gets told about its own context — whereas a snapshot is for observers outside the session, who cannot ask the agent to switch anything on. Switched on but unable to write (no `CCCP_PLUGIN_DATA`, or an unwritable one) is reported to the model at session start rather than silently skipped: from outside, a session writing nothing looks exactly like a dead one.

The cccp binary needs no configuration: the extension uses the `bin/cccp` two directories above its own file (present in any repo or package clone) and prepends that directory to `PATH` at session start, so plain `cccp` works in the model's bash tool from the first turn. The extension's own log appends to `$CCCP_PLUGIN_DATA/logs/pi-comrade.log`.
