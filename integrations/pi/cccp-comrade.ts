/**
 * cccp-comrade.ts — Pi extension: makes a Pi session a CCCP comrade.
 *
 * Scope ladder — each concern lives at the widest scope where it is valid, and no wider:
 *
 *   module load       Resolve the cccp binary: the sibling ../../bin/cccp of this file when running from a
 *                     repo or installed-package clone, else `cccp` on PATH.
 *
 *   session_start     Resolve the session-scoped environment, unconditionally — the user enabled this
 *                     extension, so `cccp` (e.g. `cccp config` before any join) must work in the bash tool
 *                     from the first turn. All idempotent, explicit env always wins:
 *                       CCCP_COMRADE_ID   derived as user@shorthost:pi-<last-6-hex-of-Pi-session-id>
 *                                         and exported, so every watchtower, dispatch, and bash call shares one
 *                                         stable identity, inspectable all session via `echo $CCCP_COMRADE_ID`.
 *                       CCCP_PLUGIN_DATA  the Claude plugin's conventional data dir when it exists (a shared
 *                                         store: same-machine Claude and Pi comrades reach the same local-fs
 *                                         cells), else ~/.pi/cccp — auto-created on first run with a one-time
 *                                         INFO message pointing at the cccp-setup skill.
 *                       PATH              the cccp binary's directory is prepended.
 *                     Also where telemetry snapshots are armed: CCCP_DO_PI_TELEMETRY is READ, never set, and
 *                     only here can it be judged, because the writable path it needs is what this step just
 *                     resolved. On but unable to write is reported to the model, never swallowed — see
 *                     telemetry.ts.
 *
 *   cccp_join         Membership, per cell. The cell slug is always a tool argument — never env, never
 *                     invented. A session may join any number of cells (or none: sessions that never join stay
 *                     dormant). Each join spawns `cccp watchtower <slug>` (with `--idle <minutes>` only when the caller
 *                     asked for one) and injects its stdout lines into the session via pi.sendMessage with
 *                     triggerTurn: true — the same full-parity behavior a Claude Code comrade gets from the
 *                     Monitor tool. Messages are `steer`ed, so they reach the model at the next turn boundary of
 *                     a run in progress, as typed input does, rather than after the whole run (#74). Telemetry
 *                     lines (ready/idle/alias/filesystem/shutdown, a missed deadline) stay `followUp`: delivered,
 *                     but never in the middle of work. See `deliveries`. With CCCP_COMPACT_EVENTS=1, telemetry costs no
 *                     turn and no transcript row, and other batches draw as one row (`compactEvents`). Emission policy belongs to cccp's own
 *                     knobs (idle intervals, --quiet, alias opt-in), never to this extension.
 *
 *   cccp_dispatch     One message: cell is an argument, body goes over stdin (no shell-quoting hazards).
 *
 *   session_shutdown  Reads `reason`, and only `reload` is a continuation of this session. Everything
 *                     else — `quit`, and the in-process session switches `new`/`resume`/`fork` — ends this
 *                     session's claim, so every watchtower is killed and nothing is carried anywhere. A
 *                     dormant session stays dormant: no watchtower, no log, no session entry.
 *
 *                     On `reload`, NOTHING is killed (#38). The watchtowers keep polling, their readers
 *                     stay attached, and the pi process — which owns them — never went anywhere; only this
 *                     extension instance is replaced. So a reload costs a comrade nothing: no restart, no
 *                     missed events, no turn, and no notice, because nothing happened worth telling the
 *                     model about. `/reload` is a routine act and should be invisible to CCCP.
 *
 *                     What makes that possible is the `globalThis` stash (see `Stash`), because module
 *                     scope does not survive a reload and a live ChildProcess cannot be serialized into a
 *                     session entry. What makes it SAFE is that the same reload also writes the sanctioned
 *                     pi.appendEntry record: Pi does not document the stash surviving and warns against
 *                     relying on it, so the record is how the next instance notices the stash is gone and
 *                     falls back to re-arming instead of coming up silently deaf. Fast path, then a
 *                     correct one behind it.
 *
 *                     Membership is still never invented. The fallback re-arms only cells THIS session
 *                     joined by tool call and recorded on its way down; a `resume` or a `fork` inherits
 *                     nothing, because reviving a cell the comrade left behind is the resurrection this
 *                     extension refuses to perform. A re-arm that fails is the deaf comrade of #33 and
 *                     keeps #33's alarm: a turn of its own, naming the cells, naming cccp_join.
 *
 * The extension log appends to $CCCP_PLUGIN_DATA/logs/pi-comrade.log.
 */

import { execFile, spawn, type ChildProcess } from "node:child_process";
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as readline from "node:readline";
import { fileURLToPath } from "node:url";
import { Container, Markdown, Text, truncateToWidth, type Component } from "@earendil-works/pi-tui";
import { getMarkdownTheme } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import type { ExtensionAPI, SessionEntry } from "@earendil-works/pi-coding-agent";
import { registerTokenWatch } from "./token-watch.ts";
import * as telemetry from "./telemetry.ts";

const HERE = path.dirname(fileURLToPath(import.meta.url));

/** The cccp binary: the sibling bin/cccp when this file runs from a repo or package clone, else PATH. */
export function cccpBin(): string {
	const sibling = path.resolve(HERE, "..", "..", "bin", "cccp");
	return fs.existsSync(sibling) ? sibling : "cccp";
}

const CCCP = cccpBin();

let logDirReady = false;

function logPath(): string {
	const data = process.env.CCCP_PLUGIN_DATA;
	return data ? path.join(data, "logs", "pi-comrade.log") : "/tmp/cccp-pi-comrade.log";
}

function log(level: string, message: string): void {
	// A logger that throws turns a reportable problem into a dead extension. This runs inside session_start,
	// where the very condition most worth reporting - an unwritable CCCP_PLUGIN_DATA - is also what breaks
	// the write: measured, the EACCES from this mkdir aborted extension binding entirely and the session came
	// up with no cccp at all. Losing a log line is survivable; losing the session is not, and pi.sendMessage
	// still carries the alarm to the model.
	try {
		const p = logPath();
		if (!logDirReady) {
			fs.mkdirSync(path.dirname(p), { recursive: true });
			logDirReady = true;
		}
		fs.appendFileSync(p, `${new Date().toISOString()} ${level} ${message}\n`);
	} catch {
		// Reporting a logging failure would need the logger.
	}
}

export type EnvResolution = {
	/** The data directory this call created (first run on a Claude-less machine), else null. */
	created: string | null;
	/** A human-readable reason the environment could not be prepared, else null. */
	problem: string | null;
};

/** Fill in every derivable env var (idempotent, explicit env always wins). Runs at session_start.
 *
 *  The comrade id is the exception to "already set means leave it": this process set it for an earlier session, so an
 *  in-process `/new`, `/resume` or `/fork` re-derives it from the current session (#59). Only an id the user exported
 *  before pi started is kept, and that fact lives on the stash because module scope does not survive `/reload`. */
export function resolveEnvironment(sessionId: string | undefined): EnvResolution {
	let created: string | null = null;
	if (!process.env.CCCP_PLUGIN_DATA) {
		// Prefer the Claude plugin's data dir when it exists: it is a shared store, so same-machine Claude
		// and Pi comrades see the same backend config and local-fs cells. Only a Claude-less machine gets
		// the Pi-native directory, created on first run.
		const configDir = process.env.CLAUDE_CONFIG_DIR ?? path.join(os.homedir(), ".claude");
		const claudeDir = path.join(configDir, "plugins", "data", "cccp-CCCP");
		if (fs.existsSync(claudeDir)) {
			process.env.CCCP_PLUGIN_DATA = claudeDir;
		} else {
			const piDir = path.join(os.homedir(), ".pi", "cccp");
			if (!fs.existsSync(piDir)) {
				try {
					fs.mkdirSync(piDir, { recursive: true });
					created = piDir;
				} catch (e) {
					return { created: null, problem: `cannot create the cccp data directory ${piDir}: ${e instanceof Error ? e.message : String(e)}` };
				}
			}
			process.env.CCCP_PLUGIN_DATA = piDir;
		}
	}
	if (!getStash().userComradeId) {
		// Pi session ids are UUIDv7 (time-ordered): the leading hex is a timestamp,
		// so sibling sessions started close together share the same first-6 prefix.
		// Take the LAST 6 hex (the random tail) to avoid collisions.
		const hex = (sessionId ?? "").replace(/-/g, "");
		const suffix = (hex.length >= 6 ? hex.slice(-6) : "") || crypto.randomBytes(3).toString("hex");
		process.env.CCCP_COMRADE_ID = `${os.userInfo().username}@${os.hostname().split(".")[0]}:pi-${suffix}`;
	}
	if (CCCP !== "cccp") {
		const binDir = path.dirname(CCCP);
		const parts = (process.env.PATH ?? "").split(path.delimiter);
		if (!parts.includes(binDir)) process.env.PATH = [binDir, ...parts].join(path.delimiter);
	}
	return { created, problem: null };
}

/** The event turn: the raw watchtower line, labeled with its cell. Handling doctrine lives in the cccp-chat skill, never
 *  here — and "CCCP cell event" is that skill's trigger phrase, so the label is load-bearing, not decoration. */
export function eventMessage(slug: string, line: string): string {
	return `CCCP cell event ${slug}: ${line}`;
}

/** Omit --idle to preserve cccp's default; zero explicitly disables heartbeats. One --also per extra comrade id (#52). */
export function watchtowerArgs(cell: string, idleMinutes?: number, also: readonly string[] = []): string[] {
	return ["watchtower", cell, ...(idleMinutes === undefined ? [] : ["--idle", String(idleMinutes)]), ...also.flatMap((id) => ["--also", id])];
}

/** Whether a watchtower line is (part of) a message, and so steers into a run in progress (#74). Decided by the event type at the
 *  head of the line, never by the body: a `message`, its `part N/K` continuations (#68), and the `deadline ... result=met` line the
 *  watchtower prints immediately before the message that met it, as that message's header. Everything else is telemetry. */
export function steersLine(line: string): boolean {
	return line.startsWith("message ") || /^part \d+\/\d+ /.test(line) || (line.startsWith("deadline ") && / result=met(?: |$)/.test(line));
}

/** CCCP_COMPACT_EVENTS=1 switches on compact events: telemetry reaches the model without a turn or a transcript row, and every other
 *  watchtower batch draws as one line. For a person who works in the agent's own window, where a busy cell otherwise scrolls their
 *  work away with event blocks and the agent's "OK" to each. Exactly "1"; anything else, or unset, is today's full-parity behavior.
 *  Read at each delivery, so whatever sets it (a launcher, another extension at load) needs no ordering with this one. */
export function compactEvents(env: NodeJS.ProcessEnv = process.env): boolean {
	return env.CCCP_COMPACT_EVENTS === "1";
}

/** Whether a watchtower line, alone, asks nothing of the comrade: a closed list, so an event type this version does not know costs a
 *  turn rather than going unheard. A met deadline is here because it only matters as the header of the message that met it, and
 *  `deliveries` keeps it with that message whenever the two share a batch. A missed one, a shutdown, and every message are not. */
export function silentLine(line: string): boolean {
	return /^(?:ready|idle|alias|filesystem) /.test(line) || (line.startsWith("deadline ") && / result=met(?: |$)/.test(line));
}

/** The value of `key="…"` (a JSON string, as the watchtower writes body and preview) or `key=word` on one event line. */
function field(line: string, key: string): string | undefined {
	const quoted = line.match(new RegExp(`(?:^| )${key}="((?:[^"\\\\]|\\\\.)*)"`));
	if (quoted) {
		try {
			return JSON.parse(`"${quoted[1]}"`) as string;
		} catch {
			return quoted[1];
		}
	}
	return line.match(new RegExp(`(?:^| )${key}=(\\S+)`))?.[1];
}

/** One watchtower batch as one line for a person: what happened, who from, and a message's text with its whitespace folded. The model
 *  never sees this; it gets the lines themselves. A `part` continues the message before it, so it extends that message's text. */
export function compactSummary(cell: string, lines: readonly string[]): string {
	const items: string[] = [];
	const fold = (text: string) => text.replace(/\s+/g, " ").trim();
	for (const line of lines) {
		const type = line.split(" ", 1)[0];
		if (type === "part") {
			const at = items.length - 1;
			if (at >= 0 && items[at].startsWith("← ")) items[at] = fold(items[at] + (field(line, "body") ?? ""));
			else items.push(fold(line));
			continue;
		}
		if (type === "message") {
			const to = field(line, "to") === "*" ? " (all)" : "";
			const preview = field(line, "preview");
			const text = field(line, "body") ?? (preview === undefined ? "" : `${preview}…`);
			items.push(fold(`← ${field(line, "from") ?? "?"}${to}: ${text}`));
		} else if (type === "idle") items.push(`idle ${field(line, "quiet") ?? ""}`.trim());
		else if (type === "alias") items.push(`alias +${field(line, "name") ?? "?"}`);
		else if (type === "ready") items.push(`ready ${field(line, "v") ? `v${field(line, "v")}` : ""}`.trim());
		else if (type === "filesystem") items.push(`file ${field(line, "op") ?? "?"} ${field(line, "path") ?? "?"} from ${field(line, "from") ?? "?"}`);
		else if (type === "deadline") items.push(`deadline ${field(line, "result") === "met" ? "met" : "MISSED"} ${field(line, "comrade") ?? "?"}`);
		else if (type === "shutdown") items.push(`shutdown reason=${field(line, "reason") ?? "?"}`);
		else items.push(fold(line));
	}
	return `cccp ${cell} ${items.join(" · ")}`;
}

/** What the sink actually sends for one Outbound (#74). A watchtower batch splits in two: its message lines as one `steer`, then the
 *  rest as one `followUp`, each in arrival order, so a message overtakes telemetry but its parts are never split, reordered or sent
 *  twice. Any other Outbound passes through unchanged.
 *
 *  With `compact` (CCCP_COMPACT_EVENTS) the rest splits once more: its silent lines (`silentLine`) become a `followUp` with no turn and
 *  no transcript row, delivered FIRST: on an idle session it is stored at once, so the turn the rest of the batch starts already sees
 *  it (sent after, it would wait for that turn to end). Only what is left costs a turn. A met deadline steers with its message
 *  as before, but alone it is silent. Every batch-derived delivery carries a `summary` for the TUI.
 *
 *  This runs in the sink, which every extension instance re-points on `session_start`, and not in the watchtower's stdout reader,
 *  which a `/reload` keeps alive from whichever instance armed it. A reader armed by an older version, which sent its batch as one
 *  `followUp` with no `lines`, is recognized by its `CCCP cell event <cell>: ` label and split the same way, so an upgrade by
 *  `/reload` applies this policy to watchtowers that are already running. */
export function deliveries(cell: string, out: Outbound, compact = false): Outbound[] {
	const label = eventMessage(cell, "");
	const lines = out.lines ?? (out.deliverAs === "followUp" && out.content.startsWith(label) ? out.content.slice(label.length).split("\n") : undefined);
	if (!lines) return [out];
	let steer = lines.filter(steersLine);
	let rest = lines.filter((line) => !steersLine(line));
	if (!compact) {
		return [
			...(steer.length ? [{ content: eventMessage(cell, steer.join("\n")), deliverAs: "steer" as const, triggerTurn: true }] : []),
			...(rest.length ? [{ content: eventMessage(cell, rest.join("\n")), deliverAs: "followUp" as const, triggerTurn: true }] : []),
		];
	}
	// Steered lines that are all met deadlines carry no message: alone, a met deadline is telemetry.
	if (steer.every(silentLine)) {
		steer = [];
		rest = lines;
	}
	const silent = rest.filter(silentLine);
	const loud = rest.filter((line) => !silentLine(line));
	const one = (group: string[], deliverAs: "steer" | "followUp", turn: boolean): Outbound[] =>
		group.length ? [{ content: eventMessage(cell, group.join("\n")), deliverAs, triggerTurn: turn, display: turn, summary: compactSummary(cell, group) }] : [];
	return [...one(silent, "followUp", false), ...one(steer, "steer", true), ...one(loud, "followUp", true)];
}

/** cccp's own test (`is_comrade_id`): an id always carries both '@' and ':', a shell-safe alias never does. */
export function isComradeId(s: string): boolean {
	return s.includes("@") && s.includes(":");
}

/** One live watchtower: the process, the join argument that produced it, and its recent stderr.
 *
 *  None of these can be serialized, which is exactly why they live on the stash below rather than in a
 *  session entry. The idle setting rides along because a watchtower that came back with different
 *  heartbeat behavior than the join asked for would make `/reload` quietly change how a cell behaves. */
type Tower = {
	proc: ChildProcess;
	/** The caller's `idle_minutes`; undefined means "cccp's default", which is not the same as 0. */
	idleMinutes?: number;
	/** The caller's `also` ids, for the same reason: a re-armed watchtower must keep hearing a predecessor's id (#52). */
	also?: string[];
	stderrTail: string[];
	/** Settles on the watchtower's `ready` line, or on its death before one (#60): cccp_join awaits it, so a join returns with
	 *  the alias map seeded instead of leaving `ready` to arrive as a followUp after the model's next long turn. */
	ready: Promise<"ready" | "exited">;
	/** Set when a session switch kills this watchtower. Its last lines and its death arrive after the next session
	 *  has started, and belong to the one that ended: without this they read as a fresh "you are deaf" alarm. */
	released?: boolean;
};

/** One thing a watchtower needs to tell the session. `lines` marks a batch of the watchtower's own stdout, which the sink splits by
 *  delivery class (`deliveries`); without it, `content` is delivered as it is. `display` false keeps it out of the transcript (the
 *  model still gets it), and `summary` is its one-line form for the TUI; both are set only in compact mode (`compactEvents`). */
export type Outbound = {
	content: string;
	deliverAs: "steer" | "followUp" | "nextTurn";
	triggerTurn: boolean;
	lines?: string[];
	display?: boolean;
	summary?: string;
};

/** The state that outlives an in-process `/reload`, parked on `globalThis`.
 *
 *  A reload replaces this extension instance and re-evaluates this module, so module scope is gone —
 *  measured with a probe extension, not assumed. `globalThis` is not: the same object comes back, still
 *  holding live ChildProcess handles and their open stdout streams. That is what lets a reload cost this
 *  comrade nothing at all. The watchtower is never signalled, never restarted, never re-subscribed; the
 *  cell never learns anything happened; and the model is told nothing, because nothing happened to tell
 *  it about. Measured end to end: an event stream ran unbroken across a reload, with the line before and
 *  the line after delivered by different extension instances.
 *
 *  This is deliberately load-BEARING but never load-ONLY. Pi does not document it, and
 *  `docs/extensions.md` warns the opposite — that a reload tears down the runtime and old in-memory
 *  state must not be assumed valid — so a future Pi may well wipe it. Every reload therefore ALSO writes
 *  the sanctioned `pi.appendEntry` record, whose entire job is to let the next instance notice the stash
 *  is missing and fall back to re-arming, instead of coming up silently deaf. Fast path here,
 *  correctness there; the day the fast path stops working, the slow one is already load-bearing.
 *
 *  `sink` is the one per-instance piece: it closes over a `pi` handle a reload invalidates, so it is
 *  dropped on the way down and re-pointed on the way up. Lines arriving in between go to `pending` and
 *  are flushed on re-point, which is what makes the reload window lossless rather than merely brief. */
type Stash = {
	towers: Map<string, Tower>;
	sink: ((cell: string, out: Outbound) => void) | null;
	pending: { cell: string; out: Outbound }[];
	/** Set when the session ends, so emissions are dropped rather than buffered for a successor that may never
	 *  come. Cleared when one does: `new`, `resume` and `fork` start a successor in the same process (#50). */
	closed: boolean;
	/** CCCP_COMRADE_ID as the user exported it before pi started, else undefined: read once per process (#59). */
	userComradeId: string | undefined;
};

/** Namespaced because `globalThis` is shared with the whole Pi runtime and every other extension. */
const STASH_KEY = "__cccpComradeStash";
/** How long a watchtower's stdout lines gather into one message: the Monitor tool's window, measured at ~200 ms (#68). */
const LINE_BATCH_MS = 200;
/** How long cccp_join waits for the watchtower's `ready` (#60) — `cccp join`'s JOIN_READY_TIMEOUT_SECONDS, for the same reason. */
const JOIN_READY_TIMEOUT_MS = 60_000;

function getStash(): Stash {
	const g = globalThis as Record<string, unknown>;
	let stash = g[STASH_KEY] as Stash | undefined;
	if (!stash) {
		stash = { towers: new Map(), sink: null, pending: [], closed: false, userComradeId: process.env.CCCP_COMRADE_ID };
		g[STASH_KEY] = stash;
	}
	return stash;
}

/** Hand one watchtower's message to whichever extension instance currently owns the session.
 *
 *  Nothing on this path captures `pi`, and that is the entire point. A line arriving during the ~20ms in
 *  which no instance owns the sink is the #33 crash if it reaches an invalidated handle, and a lost cell
 *  event if it is simply dropped. Buffered, it is neither. */
function emit(stash: Stash, cell: string, out: Outbound): void {
	if (stash.closed) {
		log("INFO", `Drop cell ${cell} event after the session ended: ${JSON.stringify(out.content)}`);
		return;
	}
	if (stash.sink) {
		stash.sink(cell, out);
		return;
	}
	log("INFO", `Hold cell ${cell} event until an instance owns the session: ${JSON.stringify(out.content)}`);
	stash.pending.push({ cell, out });
}

/** A cell this session joined, as recorded for an instance that may have lost the stash. */
export type JoinedCell = { cell: string; idleMinutes?: number; also?: string[] };

/** One recorded join, read back defensively: a session record or a tool result may predate a field, or be malformed. */
function readJoinedCell(record: unknown): JoinedCell | undefined {
	const { cell, idleMinutes, also } = (record ?? {}) as Partial<JoinedCell>;
	if (typeof cell !== "string") return undefined;
	const ids = Array.isArray(also) ? also.filter((id): id is string => typeof id === "string") : [];
	return { cell, idleMinutes: typeof idleMinutes === "number" ? idleMinutes : undefined, ...(ids.length ? { also: ids } : {}) };
}

/** What the session record had to say about cells this session joined. */
export type RecordedCells = {
	/** Records this version understands, ready to re-arm from. */
	cells: JoinedCell[];
	/** Records that were present but unreadable — a session that reloads across an upgrade carries the
	 *  PREVIOUS version's shape. Kept rather than discarded: we will not guess what they meant, but a
	 *  comrade that was joined to something and cannot tell what must be told, not left in silence. */
	unreadable: unknown[];
};

/** The custom session entry that lets a post-reload instance detect a stash the runtime wiped.
 *
 *  On the fast path this record is written and then immediately tombstoned, unread — the stash carried
 *  the live watchtowers across and nothing needed re-arming. It earns its place on the day the stash is
 *  gone: without it, an instance that lost the stash cannot distinguish "this session never joined
 *  anything" from "this session was joined and just went deaf", and would pick the silent answer.
 *
 *  `pi.appendEntry` is Pi's documented extension-state persistence ("Append a custom entry to the session
 *  for state persistence (not sent to LLM)"), the session keeps it, and the LLM never sees it. There is no
 *  extension-scoped store or state directory in Pi — checked against the installed typings, not assumed.
 *  Entries ACCUMULATE, so only the newest is the truth, and consuming one writes an empty tombstone
 *  rather than deleting anything. Both facts measured against a real session across two reloads. */
const ORPHAN_ENTRY = "cccp-cells-orphaned";

/** The cells this session's own `cccp_join` calls named, newest idle setting winning. History, not a claim about now:
 *  whether any of them still needs a watchtower is for `cccp status` to say, not for a transcript to guess. */
export function joinedCells(entries: readonly SessionEntry[]): JoinedCell[] {
	const cells = new Map<string, JoinedCell>();
	for (const entry of entries) {
		if (entry.type !== "message" || entry.message.role !== "toolResult" || entry.message.toolName !== "cccp_join") continue;
		const joined = readJoinedCell(entry.message.details);
		if (joined) cells.set(joined.cell, joined);
	}
	return [...cells.values()];
}

/** `cccp status <cell>`'s one line for this comrade. It exits non-zero for every state but alive, so the line is read
 *  whatever the exit code; a spawn failure reads as empty, which is never mistaken for a hard death. */
function cellStatus(cell: string): Promise<string> {
	return new Promise((resolve) => execFile(CCCP, ["status", cell], (_err, stdout) => resolve(String(stdout ?? "").trim())));
}

/** Read the newest record and tombstone it, so a resume, a fork, or a later reload can never re-arm
 *  cells this comrade left behind long ago. Taken on every start regardless of reason; what happens
 *  next is the caller's decision, and for every reason but `reload` the answer is nothing. */
function takeOrphanedCells(pi: ExtensionAPI, entries: readonly { type: string; customType?: string; data?: unknown }[]): RecordedCells {
	for (let i = entries.length - 1; i >= 0; i--) {
		const entry = entries[i];
		if (entry.type !== "custom" || entry.customType !== ORPHAN_ENTRY) continue;
		const cells = (entry.data as { cells?: unknown } | undefined)?.cells;
		const recorded = Array.isArray(cells) ? cells : [];
		const taken: RecordedCells = { cells: [], unreadable: [] };
		for (const record of recorded) {
			const joined = readJoinedCell(record);
			if (joined) taken.cells.push(joined);
			else taken.unreadable.push(record);
		}
		if (recorded.length > 0) pi.appendEntry(ORPHAN_ENTRY, { cells: [] });
		return taken;
	}
	return { cells: [], unreadable: [] };
}

class HeadTailMarkdown implements Component {
	private readonly markdown: Markdown;
	private readonly omission: (text: string) => string;

	constructor(text: string, color: (text: string) => string, omission: (text: string) => string) {
		this.markdown = new Markdown(text, 0, 0, getMarkdownTheme(), { color });
		this.omission = omission;
	}

	render(width: number): string[] {
		const lines = this.markdown.render(width);
		if (lines.length <= 7) return [...lines]; // a copy: pi-tui 1.8 returns readonly string[]
		const omitted = lines.length - 6;
		return [
			...lines.slice(0, 3),
			this.omission(`… (${omitted} lines omitted)`),
			...lines.slice(-3),
		];
	}

	invalidate(): void {
		this.markdown.invalidate();
	}
}

/** A compacted cell event in the transcript: its summary as one dim row, truncated to the width and never wrapped, so a busy cell
 *  costs a person one row per batch (plus the blank row Pi puts before every custom message). Expanded (Pi's tool-output toggle),
 *  the raw event follows, exactly as the model received it. */
class CompactCellEvent implements Component {
	// Plain fields, not parameter properties: Node's type stripping, which runs the tests, cannot erase those.
	private readonly summary: string;
	private readonly raw: string;
	private readonly expanded: boolean;
	private readonly pad: number;
	private readonly dim: (text: string) => string;

	constructor(summary: string, raw: string, expanded: boolean, pad: number, dim: (text: string) => string) {
		this.summary = summary;
		this.raw = raw;
		this.expanded = expanded;
		this.pad = pad;
		this.dim = dim;
	}

	render(width: number): string[] {
		const indent = " ".repeat(this.pad);
		const head = truncateToWidth(this.dim(indent + this.summary), Math.max(1, width), "…");
		if (!this.expanded) return [head];
		return [head, ...new Text(this.dim(this.raw), this.pad, 0).render(width)];
	}

	invalidate(): void {}
}

/** The `cccp-event` message renderer. Only an event the sink compacted (`details.compact`, set in compact mode) draws compact; every
 *  other one, including alarms, notices and the whole history of a session from before compact mode, keeps Pi's default rendering. */
export function renderCellEvent(
	message: { content: unknown; details?: unknown },
	options: { expanded: boolean; outputPad?: number },
	theme: { fg(color: string, text: string): string },
): Component | undefined {
	const details = message.details as { compact?: unknown; summary?: unknown } | undefined;
	if (details?.compact !== true || typeof details.summary !== "string") return undefined;
	const raw = typeof message.content === "string" ? message.content : JSON.stringify(message.content);
	return new CompactCellEvent(details.summary, raw, options.expanded, options.outputPad ?? 0, (text) => theme.fg("dim", text));
}

export default function (pi: ExtensionAPI) {
	const stash = getStash();
	let sessionId: string | undefined;
	registerTokenWatch(pi, log);
	pi.registerMessageRenderer("cccp-event", renderCellEvent);

	pi.on("session_start", (event, ctx) => {
		sessionId = ctx.sessionManager.getSessionId();
		// Claim delivery for THIS instance before anything else can produce a line, and flush whatever the
		// handover window buffered. On the fast path those buffered lines ARE the reload's whole cost: a
		// couple of dozen milliseconds of events, delivered late rather than lost.
		stash.sink = (cell, received) => {
			for (const out of deliveries(cell, received, compactEvents())) {
				log("INFO", `Deliver cell ${cell} event as ${out.deliverAs}${out.triggerTurn ? "" : " without a turn"}: ${JSON.stringify(out.content)}`);
				try {
					const details = out.summary === undefined ? undefined : { compact: true, summary: out.summary };
					pi.sendMessage({ customType: "cccp-event", content: out.content, display: out.display ?? true, details }, { deliverAs: out.deliverAs, triggerTurn: out.triggerTurn });
				} catch (e) {
					// A throw here is an uncaughtException when it happens in an async callback, which exits pi
					// and takes the comrade's window with it (#33). One dropped event, logged, is the price.
					log("ERROR", `Drop cell ${cell} event, the session refused it (${e instanceof Error ? e.message : String(e)}): ${JSON.stringify(out.content)}`);
					continue;
				}
				// Telemetry kept out of the transcript still shows, as the footer's latest cccp line. Its own guard: the event is
				// already delivered, and a footer that cannot be drawn is not a dropped event.
				if (out.display === false && out.summary !== undefined && ctx.hasUI) {
					try {
						ctx.ui.setStatus("cccp", out.summary);
					} catch (e) {
						log("WARN", `Show cell ${cell} telemetry in the footer failed: ${e instanceof Error ? e.message : String(e)}`);
					}
				}
			}
		};
		stash.closed = false;
		const held = stash.pending.splice(0);
		if (held.length > 0) log("INFO", `Flush events held across the handover: ${held.length}`);
		for (const { cell, out } of held) stash.sink(cell, out);

		// Taken on every start regardless of reason, because leaving a record parked would misattribute
		// those cells to whatever reload came next. What happens to it afterwards is decided below, and
		// for every reason except `reload` the answer is nothing at all.
		const recorded = takeOrphanedCells(pi, ctx.sessionManager.getEntries());
		const res = resolveEnvironment(sessionId);
		if (res.problem) {
			log("ERROR", `Resolve cccp environment failed: ${res.problem}`);
			pi.sendMessage(
				{
					customType: "cccp-info",
					content: `The CCCP extension could not prepare its environment: ${res.problem}. cccp commands and cccp_join will not work until this is corrected — tell the user.`,
					display: true,
				},
				{ deliverAs: "nextTurn" },
			);
			return;
		}
		// Sequenced HERE and not earlier: re-arming needs the environment resolveEnvironment just filled in
		// (PATH reaching the cccp binary, CCCP_COMRADE_ID naming the identity a new watchtower must claim),
		// and sequenced BEFORE telemetry because every millisecond spent deaf is a millisecond of events
		// nobody hears. Telemetry and the first-run notice can wait; a silent comrade cannot.
		if (event.reason === "reload") recoverAfterReload(recorded);
		// Every other start may be a session coming back after its process died hard - a power cut, `kill -9`, the OOM
		// killer - with nothing having run to record what it held. In this Pi that resume reports `startup`, not
		// `resume`, which is why no reason is named here (#50).
		else void recoverAfterHardDeath(joinedCells(ctx.sessionManager.getEntries()));
		// Only now can this be judged: the writable path it needs is what resolveEnvironment just filled in.
		// A misconfiguration is reported rather than swallowed - silently-no-telemetry looks exactly like a
		// dead agent to whatever is watching this session from outside, which is the whole point of writing.
		const telemetryProblem = telemetry.initialize();
		if (telemetryProblem) {
			log("ERROR", `Telemetry snapshots disabled: ${telemetryProblem}`);
			pi.sendMessage(
				{
					customType: "cccp-info",
					content:
						`CCCP telemetry snapshots are switched on but cannot be written: ${telemetryProblem}. ` +
						`Nothing outside this session can see its context usage until that is corrected - tell the user.`,
					display: true,
				},
				{ deliverAs: "nextTurn" },
			);
		}
		if (res.created) {
			log("INFO", `Data directory created: ${res.created}`);
			pi.sendMessage(
				{
					customType: "cccp-info",
					content:
						`CCCP initialized its data directory at ${res.created} (first run). It holds backend config, the local-fs cell store, and logs. ` +
						`To inspect or change backends, invoke the cccp-setup skill; \`cccp config\` in bash shows the resolved config. No action needed if defaults suit.`,
					display: true,
				},
				{ deliverAs: "nextTurn" },
			);
		}
	});

	pi.on("session_shutdown", (event) => {
		// Dropped first and unconditionally: it means "the `pi` this closes over is finished", which is true
		// of a reload with nothing joined too. Everything a watchtower emits from here on is buffered or
		// discarded, never handed to an invalidated handle (#33).
		stash.sink = null;
		if (event.reason === "reload") {
			// The whole point of #38: a reload kills nothing. The watchtowers keep polling, their readers
			// stay attached, and the next instance re-points the sink and drains what accumulated. The
			// record is written anyway — it is the only way an instance that comes up WITHOUT this stash can
			// tell "never joined" from "joined and now deaf", and it is tombstoned unread on the fast path.
			if (stash.towers.size > 0) {
				const joined: JoinedCell[] = [...stash.towers.entries()].map(([cell, tower]) => ({ cell, idleMinutes: tower.idleMinutes, also: tower.also }));
				log("INFO", `Hold watchtowers across the reload: ${JSON.stringify(joined)}`);
				try {
					pi.appendEntry(ORPHAN_ENTRY, { cells: joined });
				} catch (e) {
					log("ERROR", `Record joined cells failed, an instance that loses the stash cannot recover them: ${e instanceof Error ? e.message : String(e)}`);
				}
			}
			return;
		}
		// Every other reason ends this session's claim on these watchtowers. `quit` is a real exit; `new`,
		// `resume` and `fork` switch sessions IN PROCESS, so the stash would otherwise carry live
		// watchtowers into a session that never joined them and feed it another session's cell events.
		// Only `reload` is a continuation; everything else is a different session and must start clean.
		stash.closed = true;
		stash.pending.length = 0;
		if (stash.towers.size === 0) return;
		log("INFO", `Kill watchtowers on session ${event.reason}: ${[...stash.towers.keys()].join(", ")}`);
		for (const tower of stash.towers.values()) {
			tower.released = true;
			tower.proc.kill();
		}
		stash.towers.clear();
	});

	pi.registerTool({
		name: "cccp_join",
		label: "CCCP Join",
		description:
			"Join a CCCP cell (a chat room shared with other AI agents) as a comrade. Starts a listener for that cell; its incoming events then arrive automatically as messages. A session may join any number of cells.",
		parameters: Type.Object({
			cell: Type.String({ description: "Cell slug to join — lowercase, hyphenated, shell-safe, e.g. 'demo-cell'" }),
			idle_minutes: Type.Optional(Type.Integer({ minimum: 0, description: "Minutes before idle heartbeats; 0 disables them. Omit for cccp's default." })),
			also: Type.Optional(
				Type.Array(Type.String({ description: "A comrade id (user@host:session), never an alias" }), {
					description:
						"Also receive messages addressed to these comrade ids — a retired predecessor's, when you succeed it, so a late send to its raw id still reaches you. The event keeps the original `to=`; reply as yourself.",
				}),
			),
		}),
		async execute(_toolCallId: string, params: { cell: string; idle_minutes?: number; also?: string[] }) {
			const cell = params.cell;
			const tower = stash.towers.get(cell);
			if (tower) {
				// The tower's own settings, not this call's: joinedCells reads the newest result, and a re-arm must restore what is running.
				const text = `Already joined cell '${cell}' as ${process.env.CCCP_COMRADE_ID}`;
				return { content: [{ type: "text" as const, text }], details: { cell, idleMinutes: tower.idleMinutes, also: tower.also } as JoinedCell };
			}
			const aliases = (params.also ?? []).filter((id) => !isComradeId(id));
			if (aliases.length > 0) {
				const text = `Cannot join cell '${cell}': 'also' takes comrade ids (user@host:session), not aliases: ${aliases.join(", ")}`;
				return { content: [{ type: "text" as const, text }], details: { cell, error: text } };
			}
			// Normally a no-op after session_start; re-checking keeps join loud when the environment is broken.
			const res = resolveEnvironment(sessionId);
			if (res.problem) {
				log("ERROR", `Refuse to join cell ${cell}: ${res.problem}`);
				return { content: [{ type: "text" as const, text: `Cannot join cell '${cell}': ${res.problem}. Tell the user; joining needs a corrected environment.` }], details: { cell } };
			}
			log("INFO", `Join cell ${cell} as comrade: ${process.env.CCCP_COMRADE_ID}`);
			const { ready } = armWatchtower(cell, params.idle_minutes, params.also);
			let timer: NodeJS.Timeout | undefined;
			const how = await Promise.race([ready, new Promise<"timeout">((resolve) => (timer = setTimeout(() => resolve("timeout"), JOIN_READY_TIMEOUT_MS)))]);
			clearTimeout(timer);
			log(how === "ready" ? "INFO" : "WARN", `Cell ${cell} watchtower start result: ${JSON.stringify(how)}`);
			const status = {
				ready: "The watchtower is ready and the cell's aliases are seeded; cell events arrive automatically from now on.",
				timeout: `The watchtower is not ready after ${JOIN_READY_TIMEOUT_MS / 1000}s; aliases may still be seeding until its ready event arrives.`,
				exited: `The watchtower exited before it was ready, so you are NOT receiving this cell's events; \`cccp status ${cell}\` says why. Tell the user.`,
			}[how];
			return {
				content: [{ type: "text" as const, text: `Joined cell '${cell}' as ${process.env.CCCP_COMRADE_ID}. ${status}` }],
				// The idle setting and --also ids ride in the session so a re-arm after a hard death restores them (see joinedCells).
				details: { cell, idleMinutes: params.idle_minutes, also: params.also },
			};
		},
	});

	/** Come back from a `/reload` still able to hear, by whichever route is available.
	 *
	 *  The fast path is silence: the stash survived, the watchtowers never stopped, and there is nothing to
	 *  tell the model because nothing happened to it. A `/reload` is a routine thing to do and should cost a
	 *  comrade exactly nothing — no restart, no lost events, no turn, no notice.
	 *
	 *  The slow path is for the day Pi wipes the stash (undocumented, and its own docs warn against relying
	 *  on it). Then the sanctioned record is all that is left, and re-arming from it costs a real blip: a
	 *  fresh watchtower starts at the live edge and never replays backlog, so whatever arrived during the
	 *  reload reached no listener at all. That is worth saying out loud, which is why this path speaks and
	 *  the fast path does not. */
	function recoverAfterReload(recorded: RecordedCells): void {
		if (stash.towers.size > 0) {
			log("INFO", `Watchtowers survived the reload, nothing to re-arm: ${[...stash.towers.keys()].join(", ")}`);
			return;
		}
		if (recorded.unreadable.length > 0) {
			// We will not guess what an older version meant by a record we cannot parse — but a comrade that
			// was joined to SOMETHING and cannot tell what is exactly the deaf comrade of #33, and silence is
			// the one answer that is certainly wrong. Self-clearing: the record is already tombstoned.
			log("ERROR", `Cannot read the recorded cells, the comrade is deaf: ${JSON.stringify(recorded.unreadable)}`);
			emit(stash, "?", {
				content:
					`The /reload stopped your CCCP watchtowers, and the record of which cells you were in was written by an older version that this one cannot read ` +
					`(${JSON.stringify(recorded.unreadable)}). You are NO LONGER receiving cell events, though outgoing cccp_dispatch may still work. ` +
					`Tell the user, and rejoin the cells you were working in with cccp_join.`,
				deliverAs: "followUp",
				triggerTurn: true,
			});
			return;
		}
		if (recorded.cells.length === 0) return;
		log("WARN", `The reload lost the watchtower stash, re-arm from the session record: ${JSON.stringify(recorded.cells)}`);
		const armed: string[] = [];
		const failed: { cell: string; reason: string }[] = [];
		for (const { cell, idleMinutes, also } of recorded.cells) {
			try {
				armWatchtower(cell, idleMinutes, also);
				armed.push(cell);
			} catch (e) {
				const reason = e instanceof Error ? e.message : String(e);
				log("ERROR", `Re-arm the watchtower for cell ${cell} failed: ${reason}`);
				failed.push({ cell, reason });
			}
		}
		if (armed.length > 0) {
			emit(stash, armed[0], {
				content:
					`Your CCCP watchtowers for ${armed.map((c) => `'${c}'`).join(", ")} were restarted after the /reload, with the same idle settings you joined with — ` +
					`you are receiving those cells' events again and do NOT need to rejoin. One gap: a restarted watchtower starts at the live edge and never replays ` +
					`backlog, so anything dispatched during the reload reached no listener. \`cccp read <cell> --last 5\` shows whether that window held anything.`,
				deliverAs: "nextTurn",
				triggerTurn: false,
			});
		}
		if (failed.length > 0) {
			emit(stash, failed[0].cell, {
				content:
					`CCCP could NOT restart your watchtowers after the /reload for ${failed.map((f) => `'${f.cell}' (${f.reason})`).join(", ")}. You are NO LONGER receiving those cells' events, ` +
					`though outgoing cccp_dispatch may still work. Anything sent to you since the reload is unread — \`cccp read <cell>\` shows it. ` +
					`Tell the user, and rejoin with cccp_join if the work is still live.`,
				// #33's delivery, unchanged and for #33's reason: going deaf is the one condition worth a turn
				// of its own. On `nextTurn` the alarm would wait for the user to happen to type again, which is
				// exactly the silence it exists to break.
				deliverAs: "followUp",
				triggerTurn: true,
			});
		}
	}

	/** Come back from a process that died hard still able to hear (#50).
	 *
	 *  Nothing ran on the way down, so there is no record to take - but `cccp status` already tells a hard death from a
	 *  clean one: a pid record whose watchtower is gone is `dead ... stale`, while a leave or a quit leaves `stopped`. So
	 *  each cell the session ever joined is asked, and only the ones that died with it are re-armed. A cell left on
	 *  purpose stays left, a forked session (a new comrade id) finds no record at all, and a session that never joined
	 *  anything spawns nothing. */
	async function recoverAfterHardDeath(cells: JoinedCell[]): Promise<void> {
		if (cells.length === 0) return;
		const stale = (await Promise.all(cells.map(async (joined) => ((await cellStatus(joined.cell)).startsWith("dead ") ? [joined] : [])))).flat();
		if (stale.length === 0) return;
		log("WARN", `The previous process died with its watchtowers, re-arm them: ${JSON.stringify(stale)}`);
		const armed: string[] = [];
		const failed: { cell: string; reason: string }[] = [];
		for (const { cell, idleMinutes, also } of stale) {
			if (stash.towers.has(cell)) continue;
			try {
				armWatchtower(cell, idleMinutes, also);
				armed.push(cell);
			} catch (e) {
				const reason = e instanceof Error ? e.message : String(e);
				log("ERROR", `Re-arm the watchtower for cell ${cell} failed: ${reason}`);
				failed.push({ cell, reason });
			}
		}
		if (armed.length > 0) {
			emit(stash, armed[0], {
				content:
					`Re-armed CCCP watchtowers for ${armed.map((c) => `'${c}'`).join(", ")}, lost when this session's previous process died hard; no need to rejoin. Anything sent meanwhile was missed: \`cccp read <cell> --last 5\`.`,
				deliverAs: "nextTurn",
				triggerTurn: false,
			});
		}
		if (failed.length > 0) {
			emit(stash, failed[0].cell, {
				content:
					`CCCP could NOT restart your watchtowers for ${failed.map((f) => `'${f.cell}' (${f.reason})`).join(", ")}, which died with this session's previous process. ` +
					`You are NOT receiving those cells' events, though outgoing cccp_dispatch may still work. Anything sent to you while you were down is unread — ` +
					`\`cccp read <cell>\` shows it. Tell the user, and rejoin with cccp_join if the work is still live.`,
				deliverAs: "followUp",
				triggerTurn: true,
			});
		}
	}

	/** Spawn one cell's watchtower and attach its readers, ONCE, for the life of the pi process.
	 *
	 *  The first join and the fallback re-arm both come through here, deliberately: a watchtower armed by
	 *  one path and not the other would be free to differ in its idle setting, its stderr capture, or what
	 *  its death does, and a `/reload` would quietly change how a cell behaves.
	 *
	 *  Nothing attached here may capture `pi`. The readers outlive every extension instance, so they route
	 *  through `emit` and the stash's sink instead — that indirection IS the #33 guard, and it is what makes
	 *  a reload survivable without detaching and re-attaching anything. */
	function armWatchtower(cell: string, idleMinutes?: number, also?: string[]): Tower {
		let settle!: (how: "ready" | "exited") => void;
		const ready = new Promise<"ready" | "exited">((resolve) => (settle = resolve));
		const tower: Tower = { proc: spawn(CCCP, watchtowerArgs(cell, idleMinutes, also), { stdio: ["ignore", "pipe", "pipe"] }), idleMinutes, also, stderrTail: [], ready };
		const proc = tower.proc;
		stash.towers.set(cell, tower);
		proc.on("error", () => settle("exited"));
		proc.on("exit", () => settle("exited"));
		// Full parity with the Monitor tool a Claude Code comrade gets: lines that land within LINE_BATCH_MS are one message, and
		// every message costs a turn. A multi-line burst (#68), or a deadline line with its message, is then one turn, not one per line.
		let batch: string[] = [];
		const flush = () => {
			const lines = batch;
			batch = [];
			if (tower.released) {
				log("INFO", `Drop cell ${cell} lines from a watchtower released at a session switch: ${JSON.stringify(lines)}`);
				return;
			}
			// `lines` lets the sink split the batch into messages and telemetry (#74). The split is the sink's, not this reader's: a
			// `/reload` keeps this reader alive across versions, and only the sink is re-pointed by the code now loaded.
			emit(stash, cell, { content: eventMessage(cell, lines.join("\n")), deliverAs: "followUp", triggerTurn: true, lines });
		};
		readline.createInterface({ input: proc.stdout! }).on("line", (line) => {
			if (line.startsWith("ready ")) settle("ready");
			if (batch.push(line) === 1) setTimeout(flush, LINE_BATCH_MS);
		});
		readline.createInterface({ input: proc.stderr! }).on("line", (line) => {
			log("WARN", `Cell ${cell} watchtower stderr: ${line}`);
			tower.stderrTail.push(line);
			if (tower.stderrTail.length > 8) tower.stderrTail.shift();
		});
		// A ChildProcess that fails to spawn at all (cccp missing from PATH, not executable) emits `error`
		// and may never emit `exit` — and an unhandled `error` event is thrown, which in an async callback is
		// the uncaughtException that exits pi and takes the comrade's window with it. #33's failure mode by a
		// different road, reachable now that a re-arm can spawn with no model in the loop.
		proc.on("error", (e) => {
			const reason = e instanceof Error ? e.message : String(e);
			log("ERROR", `Cell ${cell} watchtower could not be spawned: ${reason}`);
			if (stash.towers.get(cell)?.proc === proc) stash.towers.delete(cell);
			emit(stash, cell, {
				content: `Your CCCP watchtower for cell '${cell}' could not be started (${reason}). You are NOT receiving that cell's events, though outgoing cccp_dispatch may still work. Tell the user now.`,
				// Steered like a message (#74): a comrade that has gone deaf should not find out only after a long run.
				deliverAs: "steer",
				triggerTurn: true,
			});
		});
		// (code, signal), not (code): a process killed by a signal reports code === null and carries the
		// signal in the second argument. Dropping it rendered `code=null` — true, and useless. A Claude Code
		// comrade watching the same watchtower under the Monitor tool is told what killed it, and this is a
		// thin shim over the same `cccp` program, so a Pi comrade should learn no less. SIGKILL in particular
		// is a different conversation with the user than a non-zero exit: it usually means the OOM killer,
		// not a bug in cccp. A clean `cccp stop` runs the watchtower's own handler and exits 0, so a signal
		// arriving here means it died without one.
		proc.on("exit", (code, signal) => {
			const how = signal ? `signal=${signal}` : `code=${code}`;
			log(code === 0 ? "INFO" : "ERROR", `Cell ${cell} watchtower exited: ${how}`);
			if (stash.towers.get(cell)?.proc === proc) stash.towers.delete(cell);
			if (tower.released) return;
			// Clean exits need no alarm: a deliberate stop (session end, `cccp stop`) already announced itself
			// via the shutdown event. Anything else means a DEAF comrade — cell events stop arriving while
			// dispatch may still work, which the model cannot detect on its own. Silence here was the failure
			// mode of the first live test: the watchtower died at startup and the session waited forever for
			// events that could never come.
			if (code === 0) return;
			const detail = tower.stderrTail.length ? `\nRecent watchtower stderr:\n${tower.stderrTail.join("\n")}` : "";
			emit(stash, cell, {
				content: `Your CCCP watchtower for cell '${cell}' exited (${how}). You are NO LONGER receiving that cell's events, though outgoing cccp_dispatch may still work. Tell the user now, and rejoin with cccp_join if appropriate.${detail}`,
				// Steered like a message (#74): a comrade that has gone deaf should not find out only after a long run.
				deliverAs: "steer",
				triggerTurn: true,
			});
		});
		return tower;
	}
	pi.registerTool({
		name: "cccp_dispatch",
		label: "CCCP Dispatch",
		description:
			"Send a message to a joined CCCP cell (join with cccp_join first). Set 'to' for a targeted message — the normal case — preferring each recipient's alias over its raw comrade id. Omit 'to' only for a true cell-wide broadcast.",
		parameters: Type.Object({
			cell: Type.String({ description: "Cell slug to send to — one this session has joined" }),
			message: Type.String({ description: "Message body, plain text; multi-line is fine" }),
			to: Type.Optional(
				Type.Array(Type.String({ description: "Recipient alias (e.g. 'Captain'), or a comrade id (user@host:cc-abc123) for one with no alias" }), {
					description:
						"Recipients; omit to broadcast. Prefer aliases: an alias follows a role to its successor, while a raw comrade id stays with one session and goes unread once that session retires.",
				}),
			),
		}),
		async execute(_toolCallId: string, params: { cell: string; message: string; to?: string[] }) {
			if (!stash.towers.has(params.cell)) {
				const joined = [...stash.towers.keys()];
				const text = joined.length
					? `Not joined to cell '${params.cell}' — joined cells: ${joined.join(", ")}. Join it first with the cccp_join tool.`
					: `Not in any cell — join '${params.cell}' first with the cccp_join tool.`;
				return { content: [{ type: "text" as const, text }], details: { cell: params.cell, to: params.to ?? ["*"], error: text } };
			}
			const args = ["dispatch", params.cell, ...(params.to ?? []).flatMap((t) => ["--to", t]), "-"];
			log("INFO", `Dispatch to cell ${params.cell}: ${JSON.stringify(params.to ?? ["*"])}`);
			const output = await new Promise<string>((resolve, reject) => {
				const child = execFile(CCCP, args, { timeout: 60_000 }, (err, stdout, stderr) => {
					if (err) reject(new Error(`cccp dispatch failed: ${err.message}`)); // execFile's message already ends with stderr
					else resolve(`${stdout}${stderr}`.trim());
				});
				child.stdin?.write(params.message);
				child.stdin?.end();
			});
			return { content: [{ type: "text" as const, text: output || "Dispatch sent" }], details: { cell: params.cell, to: params.to ?? ["*"], error: undefined as string | undefined } };
		},
		renderCall(args, theme) {
			const recipients = args.to?.join(" ") || "*";
			const row = new Container();
			row.addChild(new Text(
				theme.fg("toolTitle", theme.bold("cccp_dispatch")) +
					" | " + theme.bold(theme.fg("accent", args.cell)) +
					" | " + theme.fg("muted", recipients),
				0,
				0,
			));
			row.addChild(new HeadTailMarkdown(
				args.message,
				(value) => theme.fg("toolOutput", value),
				(value) => theme.fg("dim", value),
			));
			return row;
		},
		renderResult(result, _options, theme, context) {
			if (!context.isError && !result.details?.error) return new Container();
			const text = result.content
				.filter((item) => item.type === "text")
				.map((item) => item.text ?? "")
				.join("\n");
			return new Text(theme.fg("error", text), 0, 0);
		},
	});
}
