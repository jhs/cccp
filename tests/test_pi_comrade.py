#!/usr/bin/env python3
"""Tests for the Pi comrade extension, in two halves (issue #22).

Run (keyless half only):        python3 tests/test_pi_comrade.py
Run everything, incl. live:     CCCP_LIVE_PI=1 python3 tests/test_pi_comrade.py

Keyless half — no model calls. Covers what must hold before any live Pi session
is worth launching: the extension ships at its agreed path, the pi-package
manifest points at it, the version stays in lockstep with the plugin manifest
and bin/cccp, the TypeScript typechecks, and a Pi session that never joins stays
completely dormant (no watchtower, no log). Tests needing the pi binary or
node_modules skip LOUDLY — a skip must never read as a pass.

Live half — a real Pi session joins a real (scratch) cell, so it spends model
credits and ~90s of wall clock. Its gate is a TRIPLE, all three required:
  1. CCCP_LIVE_PI=1            explicit opt-in; off by default
  2. `pi` on PATH
  3. credentials: ANTHROPIC_API_KEY or PI_API_KEY or ~/.pi/agent/auth.json
The auth.json arm is deliberate and NOT an oversight: issue #22 said "skips
without ANTHROPIC_API_KEY", but a subscription install of Pi authenticates from
its own auth store with no such variable in env (measured), so an env-key-only
gate would skip on every developer machine that can actually run the test. Do
not "fix" it back. Every unmet precondition skips LOUDLY.
"""
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EXTENSION = REPO / "integrations" / "pi" / "cccp-comrade.ts"
TOKEN_WATCH = REPO / "integrations" / "pi" / "token-watch.ts"
TELEMETRY = REPO / "integrations" / "pi" / "telemetry.ts"
SKILL = REPO / ".pi" / "skills" / "cccp-chat" / "SKILL.md"
TOKEN_SKILL = REPO / ".pi" / "skills" / "token-aware" / "SKILL.md"
PI_SETTINGS = REPO / ".pi" / "settings.json"
CCCP = REPO / "bin" / "cccp"
ALIAS_TRIGGER = "Comrade Introduction:"


class PackageManifest(unittest.TestCase):
    def setUp(self):
        self.pkg = json.loads((REPO / "package.json").read_text())

    def test_extensions_exist_at_agreed_paths(self):
        for extension in (EXTENSION, TOKEN_WATCH):
            self.assertTrue(extension.is_file(), f"missing: {extension}")

    def test_pi_manifest_names_the_single_extension_entrypoint(self):
        configured = {(REPO / path).resolve() for path in self.pkg["pi"]["extensions"]}
        self.assertEqual(configured, {EXTENSION.resolve()})

    def test_pi_package_keyword_present(self):
        self.assertIn("pi-package", self.pkg["keywords"])

    def test_checkout_settings_load_the_single_extension_entrypoint(self):
        settings = json.loads(PI_SETTINGS.read_text())
        configured = {(PI_SETTINGS.parent / path).resolve()
                      for path in settings["extensions"]}
        self.assertEqual(configured, {EXTENSION.resolve()})

    def test_version_lockstep_with_plugin(self):
        plugin = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text())
        self.assertEqual(self.pkg["version"], plugin["version"],
                         "package.json and .claude-plugin/plugin.json versions "
                         "must be bumped together (see CLAUDE.md)")

    def test_version_is_dry_no_hardcoded_constant(self):
        # v3.4.0: bin/cccp reads its version from plugin.json at runtime via
        # cccp_version(), so there is no CCCP_VERSION constant to drift.
        src = (REPO / "bin" / "cccp").read_text()
        self.assertNotIn('CCCP_VERSION', src,
                         "bin/cccp should read the version from plugin.json, "
                         "not carry a hardcoded CCCP_VERSION constant")


class ChatSkill(unittest.TestCase):
    SKILL = REPO / ".pi" / "skills" / "cccp-chat" / "SKILL.md"

    def setUp(self):
        self.text = self.SKILL.read_text()

    def test_skill_exists_with_frontmatter(self):
        head, sep, _body = self.text.partition("\n---\n")
        self.assertTrue(head.startswith("---\n") and sep,
                        "SKILL.md must open with a --- frontmatter block")
        self.assertIn("name: cccp-chat", head)
        self.assertIn("description:", head)

    def test_pi_manifest_covers_skill_dir(self):
        pkg = json.loads((REPO / "package.json").read_text())
        dirs = [(REPO / d).resolve() for d in pkg["pi"]["skills"]]
        self.assertTrue(any(str(self.SKILL).startswith(str(d) + os.sep) for d in dirs),
                        f"pi.skills does not cover {self.SKILL}")

    def test_skill_teaches_the_essentials(self):
        for needle in ("cccp_join", "cccp_dispatch", "truncated=true",
                       "CCCP_COMRADE_ID", "never start one"):
            self.assertIn(needle, self.text)


class TokenAwareSkill(unittest.TestCase):
    def setUp(self):
        self.text = TOKEN_SKILL.read_text()

    def test_skill_exists_with_frontmatter(self):
        head, sep, _body = self.text.partition("\n---\n")
        self.assertTrue(head.startswith("---\n") and sep)
        self.assertIn("name: token-aware", head)
        self.assertIn("description:", head)

    def test_pi_manifest_covers_skill_dir(self):
        pkg = json.loads((REPO / "package.json").read_text())
        dirs = [(REPO / d).resolve() for d in pkg["pi"]["skills"]]
        self.assertTrue(any(str(TOKEN_SKILL).startswith(str(d) + os.sep) for d in dirs),
                        f"pi.skills does not cover {TOKEN_SKILL}")

    def test_skill_teaches_status_and_opt_in_watch(self):
        for needle in ("token_status", "token_watch", "inert until", "enabled: false"):
            self.assertIn(needle, self.text)


class SetupSkill(unittest.TestCase):
    SKILL = REPO / ".pi" / "skills" / "cccp-setup" / "SKILL.md"

    def setUp(self):
        self.text = self.SKILL.read_text()

    def test_skill_exists_with_frontmatter(self):
        head, sep, _body = self.text.partition("\n---\n")
        self.assertTrue(head.startswith("---\n") and sep,
                        "SKILL.md must open with a --- frontmatter block")
        self.assertIn("name: cccp-setup", head)
        self.assertIn("description:", head)

    def test_pi_manifest_covers_skill_dir(self):
        pkg = json.loads((REPO / "package.json").read_text())
        dirs = [(REPO / d).resolve() for d in pkg["pi"]["skills"]]
        self.assertTrue(any(str(self.SKILL).startswith(str(d) + os.sep) for d in dirs),
                        f"pi.skills does not cover {self.SKILL}")

    def test_skill_teaches_the_essentials(self):
        for needle in ("cccp config", "cccp backend", "local-fs", "azure-blob",
                       "never read, echo", "CCCP_PLUGIN_DATA"):
            self.assertIn(needle, self.text)


class TeamSkill(unittest.TestCase):
    SKILL = REPO / ".pi" / "skills" / "cccp-team" / "SKILL.md"

    def setUp(self):
        self.text = self.SKILL.read_text()

    def test_skill_exists_with_frontmatter(self):
        head, sep, _body = self.text.partition("\n---\n")
        self.assertTrue(head.startswith("---\n") and sep)
        self.assertIn("name: cccp-team", head)
        self.assertIn("description:", head)

    def test_doctrine_headings_stay_in_sync(self):
        # Self-contained by design: a skill must NOT initialize an agent by
        # sending it into repo source files, so the Pi team skill carries an
        # adapted copy of the Claude team doctrine. This guard forces a manual
        # re-sync whenever the canonical doctrine restructures.
        doctrine = (REPO / "skills" / "team" / "body.template.md").read_text()
        for heading in re.findall(r"^## .+$", doctrine, re.MULTILINE):
            self.assertIn(heading, self.text,
                          f"doctrine heading {heading!r} missing from the Pi "
                          f"team skill - re-sync the adapted copy")
        self.assertIn("../cccp-chat/SKILL.md", self.text)

    def test_trigger_is_read_from_config_never_set(self):
        # #51: config is the alias trigger's one source. The skill teaches how to
        # read it and never pins one, so a Pi seat parses intros like the rest.
        self.assertIn("cccp config CCCP_ALIAS_TRIGGER", self.text)
        self.assertNotIn("CCCP_ALIAS_TRIGGER=", self.text)


class EnvSurface(unittest.TestCase):
    """The extension invents NO env vars: cell is a tool parameter, the binary
    self-locates, the log path is fixed. Only pre-existing cccp surface
    (CCCP_COMRADE_ID, CCCP_PLUGIN_DATA) may appear, resolved at session start
    so identity and `cccp config` work before any join."""

    def test_retired_env_vars_stay_gone(self):
        src = EXTENSION.read_text()
        for retired in ("CCCP_CELL", "CCCP_BIN", "CCCP_PI_LOG"):
            self.assertNotIn(retired, src,
                             f"{retired} was deliberately removed; do not reintroduce")

    def test_bin_resolution_id_derivation_and_path_prepend(self):
        """Import the extension with Node's native type stripping and exercise
        the exported resolvers: cccp resolves to this repo's bin/cccp, the
        comrade id derives from the session id, and PATH gains the bin dir."""
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            '  const bin = m.cccpBin();'
            '  const res = m.resolveEnvironment("abcdef99-1111-2222-3333-444444444444");'
            '  console.log(JSON.stringify({bin, problem: res.problem, created: res.created,'
            '    id: process.env.CCCP_COMRADE_ID,'
            '    pathHead: process.env.PATH.split(":")[0]}));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            env = {k: v for k, v in os.environ.items() if k != "CCCP_COMRADE_ID"}
            env["CCCP_PLUGIN_DATA"] = td
            # Run from a PATH that does NOT already contain the repo's bin dir:
            # inside a Pi comrade session it does (the extension prepended it),
            # which would make the prepend assertion below vacuously pass or
            # fail depending on who ran the suite.
            binstr = str(REPO / "bin")
            env["PATH"] = os.pathsep.join(
                p for p in env.get("PATH", "").split(os.pathsep)
                if p and os.path.abspath(p) != binstr)
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO,
                               env=env, capture_output=True, text=True, timeout=60)
        if r.returncode != 0 and "Unknown file extension" in r.stderr + r.stdout:
            self.skipTest("SKIPPED LOUDLY: this node cannot import TypeScript "
                          "natively (needs Node >= 23) - resolver test not run")
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out["bin"], str(REPO / "bin" / "cccp"))
        self.assertIsNone(out["problem"])
        self.assertIsNone(out["created"])
        self.assertRegex(out["id"], r"^[^@\s]+@[^:\s]+:pi-444444$")
        self.assertEqual(out["pathHead"], str(REPO / "bin"))

    def _ids_across_sessions(self, preset):
        """The comrade id after each of two session starts in ONE process: an in-process /new, /resume or /fork (#59)."""
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            '  m.resolveEnvironment("abcdef99-1111-2222-3333-444444444444"); const first = process.env.CCCP_COMRADE_ID;'
            '  m.resolveEnvironment("abcdef99-1111-2222-3333-555555555555"); const second = process.env.CCCP_COMRADE_ID;'
            '  console.log(JSON.stringify({first, second}));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            env = {k: v for k, v in os.environ.items() if k != "CCCP_COMRADE_ID"}
            env["CCCP_PLUGIN_DATA"] = td
            if preset:
                env["CCCP_COMRADE_ID"] = preset
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_a_new_session_in_the_same_process_gets_its_own_id(self):
        out = self._ids_across_sessions(None)
        self.assertRegex(out["first"], r":pi-444444$")
        self.assertRegex(out["second"], r":pi-555555$", "a session switch must not keep the previous session's identity")

    def test_an_id_the_user_exported_is_kept_across_sessions(self):
        out = self._ids_across_sessions("me@box:pinned")
        self.assertEqual(out, {"first": "me@box:pinned", "second": "me@box:pinned"})

    def test_data_dir_auto_creation_on_claude_less_machine(self):
        """No CCCP_PLUGIN_DATA, no Claude plugin data dir => resolveEnvironment
        creates ~/.pi/cccp (HOME-scoped), exports it, and reports the creation
        exactly once — the signal for the one-time first-run INFO message."""
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            '  const first = m.resolveEnvironment("abcdef99-1111-2222-3333-444444444444");'
            '  const second = m.resolveEnvironment("abcdef99-1111-2222-3333-444444444444");'
            '  console.log(JSON.stringify({first, second, data: process.env.CCCP_PLUGIN_DATA}));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            env = {k: v for k, v in os.environ.items()
                   if k not in ("CCCP_COMRADE_ID", "CCCP_PLUGIN_DATA", "CLAUDE_CONFIG_DIR")}
            env["HOME"] = td
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO,
                               env=env, capture_output=True, text=True, timeout=60)
            if r.returncode != 0 and "Unknown file extension" in r.stderr + r.stdout:
                self.skipTest("SKIPPED LOUDLY: this node cannot import TypeScript "
                              "natively (needs Node >= 23) - creation test not run")
            self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
            out = json.loads(r.stdout.strip().splitlines()[-1])
            expected = os.path.join(td, ".pi", "cccp")
            self.assertEqual(out["first"], {"created": expected, "problem": None})
            self.assertEqual(out["second"], {"created": None, "problem": None},
                             "second resolution must not re-report creation")
            self.assertEqual(out["data"], expected)
            self.assertTrue(os.path.isdir(expected), f"not created: {expected}")

    def test_existing_claude_data_dir_is_preferred(self):
        """When the Claude plugin's data dir exists, Pi shares it (same-machine
        Claude and Pi comrades must reach the same local-fs cells) and creates
        nothing under ~/.pi."""
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            '  const res = m.resolveEnvironment(undefined);'
            '  console.log(JSON.stringify({res, data: process.env.CCCP_PLUGIN_DATA}));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            claude = Path(td) / "cfg" / "plugins" / "data" / "cccp-CCCP"
            claude.mkdir(parents=True)
            env = {k: v for k, v in os.environ.items()
                   if k not in ("CCCP_COMRADE_ID", "CCCP_PLUGIN_DATA")}
            env["HOME"] = td
            env["CLAUDE_CONFIG_DIR"] = str(Path(td) / "cfg")
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO,
                               env=env, capture_output=True, text=True, timeout=60)
            if r.returncode != 0 and "Unknown file extension" in r.stderr + r.stdout:
                self.skipTest("SKIPPED LOUDLY: this node cannot import TypeScript "
                              "natively (needs Node >= 23) - preference test not run")
            self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
            out = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertEqual(out["res"], {"created": None, "problem": None})
            self.assertEqual(out["data"], str(claude))
            self.assertFalse((Path(td) / ".pi" / "cccp").exists(),
                             "must not create ~/.pi/cccp when the Claude dir exists")


class Delivery(unittest.TestCase):
    """Messages steer into a run in progress; telemetry waits for the run to end (#74). The split is by the event type that heads each
    watchtower line, and happens in the sink, so a watchtower reader armed by an older version is split the same way after a reload."""

    CELL = "c1"
    READY = "ready me@h:pi-aaaaaa slug=c1 v=4.1.4 store=local-fs:/x gazettes=1"
    MET = "deadline comrade=Bob id=bob@h:cc-bbbbbb result=met ts=2026-12-06T00:00:00Z limit=5m took=6s early=4m54s"
    MISSED = "deadline comrade=Bob id=bob@h:cc-bbbbbb result=missed ts=2026-12-06T00:00:00Z limit=5m"
    MSG = 'message from=bob@h:cc-bbbbbb ts=2026-12-06T00:00:01Z to=you chars=900 parts=2 body="first half"'
    PART = 'part 2/2 ts=2026-12-06T00:00:01Z body="second half"'
    IDLE = "idle quiet=30m"
    ALIAS = "alias name=Bob id=bob@h:cc-bbbbbb kind=new"
    FS = "filesystem from=bob@h:cc-bbbbbb op=publish path=files/message part 2/3 result=met local=/x"

    def _run(self, calls):
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            f'  const calls = {json.dumps(calls)};'
            '  console.log(JSON.stringify(calls.map(([cell, out]) => m.deliveries(cell, out))));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, CCCP_PLUGIN_DATA=td)
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        if r.returncode != 0 and "Unknown file extension" in r.stderr + r.stdout:
            self.skipTest("SKIPPED LOUDLY: this node cannot import TypeScript natively (needs Node >= 23) - delivery test not run")
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def _batch(self, lines):
        return [self.CELL, {"content": f"CCCP cell event {self.CELL}: " + "\n".join(lines), "deliverAs": "followUp", "triggerTurn": True, "lines": lines}]

    def _sent(self, lines):
        return f"CCCP cell event {self.CELL}: " + "\n".join(lines)

    def test_telemetry_alone_stays_one_follow_up(self):
        [got] = self._run([self._batch([self.READY, self.ALIAS, self.IDLE, self.MISSED, self.FS])])
        self.assertEqual(got, [{"content": self._sent([self.READY, self.ALIAS, self.IDLE, self.MISSED, self.FS]), "deliverAs": "followUp", "triggerTurn": True}])

    def test_a_message_alone_steers(self):
        [got] = self._run([self._batch([self.MSG, self.PART])])
        self.assertEqual(got, [{"content": self._sent([self.MSG, self.PART]), "deliverAs": "steer", "triggerTurn": True}])

    def test_a_mixed_burst_splits_by_class_and_keeps_each_class_in_order(self):
        [got] = self._run([self._batch([self.READY, self.MET, self.MSG, self.ALIAS, self.PART, self.IDLE])])
        self.assertEqual(got, [
            {"content": self._sent([self.MET, self.MSG, self.PART]), "deliverAs": "steer", "triggerTurn": True},
            {"content": self._sent([self.READY, self.ALIAS, self.IDLE]), "deliverAs": "followUp", "triggerTurn": True},
        ])

    def test_a_continuation_split_from_its_message_by_the_batch_window_still_steers(self):
        [got] = self._run([self._batch([self.PART, self.IDLE])])
        self.assertEqual([d["deliverAs"] for d in got], ["steer", "followUp"])
        self.assertEqual(got[0]["content"], self._sent([self.PART]))

    def test_the_body_never_decides_the_class(self):
        tricky = 'message from=bob@h:cc-bbbbbb ts=2026-12-06T00:00:02Z to=* body="idle quiet=30m\\nready x result=missed"'
        [got] = self._run([self._batch([tricky, self.FS])])
        self.assertEqual(got, [
            {"content": self._sent([tricky]), "deliverAs": "steer", "triggerTurn": True},
            {"content": self._sent([self.FS]), "deliverAs": "followUp", "triggerTurn": True},
        ])

    def test_a_batch_from_an_older_reader_is_split_the_same_way(self):
        # A reader armed before this version survives /reload and sends its batch as one followUp with no `lines`.
        lines = [self.READY, self.MET, self.MSG, self.PART, self.IDLE]
        legacy = [self.CELL, {"content": self._sent(lines), "deliverAs": "followUp", "triggerTurn": True}]
        [got] = self._run([legacy])
        self.assertEqual(got, [
            {"content": self._sent([self.MET, self.MSG, self.PART]), "deliverAs": "steer", "triggerTurn": True},
            {"content": self._sent([self.READY, self.IDLE]), "deliverAs": "followUp", "triggerTurn": True},
        ])

    def test_anything_else_passes_through_unchanged(self):
        alarm = {"content": "Your CCCP watchtower for cell 'c1' exited (code=1).", "deliverAs": "steer", "triggerTurn": True}
        notice = {"content": "CCCP cell event c1: message from=x@h:cc-cccccc", "deliverAs": "nextTurn", "triggerTurn": False}
        other_cell = {"content": "CCCP cell event c2: " + self.MSG, "deliverAs": "followUp", "triggerTurn": True}
        got = self._run([[self.CELL, alarm], [self.CELL, notice], [self.CELL, other_cell]])
        self.assertEqual(got, [[alarm], [notice], [other_cell]])


class CompactDelivery(Delivery):
    """CCCP_COMPACT_EVENTS=1: telemetry reaches the model with no turn and no transcript row; everything that may need the
    comrade still costs a turn, and each event batch carries a one-line summary for the TUI. Off, nothing changes (Delivery)."""

    SHUTDOWN = "shutdown me@h:pi-aaaaaa slug=c1 reason=signal"
    UNKNOWN = "weather today=sunny"
    BCAST = 'message from=Bob ts=2026-12-06T00:00:03Z to=* body="all hands:\\n  read this"'
    LONG = 'message from=Bob ts=2026-12-06T00:00:04Z to=you chars=5320 truncated=true preview="full design doc"'

    def _compact(self, calls):
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            f'  const calls = {json.dumps(calls)};'
            '  console.log(JSON.stringify(calls.map(([cell, out]) => m.deliveries(cell, out, true))));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, CCCP_PLUGIN_DATA=td)
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def _js(self, expr, env_extra=None):
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            f'  console.log(JSON.stringify({expr}));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, CCCP_PLUGIN_DATA=td, **(env_extra or {}))
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_the_setting_is_exactly_one(self):
        got = self._js('["1", "0", "", "true", undefined].map(v => m.compactEvents(v === undefined ? {} : { CCCP_COMPACT_EVENTS: v }))')
        self.assertEqual(got, [True, False, False, False, False])

    def test_telemetry_is_silent_with_no_turn_and_no_row(self):
        [got] = self._compact([self._batch([self.READY, self.ALIAS, self.IDLE, self.FS])])
        self.assertEqual(got, [{
            "content": self._sent([self.READY, self.ALIAS, self.IDLE, self.FS]), "deliverAs": "followUp", "triggerTurn": False, "display": False,
            "summary": "cccp c1 ready v4.1.4 · alias +Bob · idle 30m · file publish files/message from bob@h:cc-bbbbbb",
        }])

    def test_a_met_deadline_alone_is_telemetry(self):
        [got] = self._compact([self._batch([self.MET])])
        self.assertEqual([(d["triggerTurn"], d["display"]) for d in got], [(False, False)])

    def test_a_message_still_steers_a_turn_with_a_summary(self):
        [got] = self._compact([self._batch([self.MET, self.MSG, self.PART])])
        self.assertEqual(got, [{
            "content": self._sent([self.MET, self.MSG, self.PART]), "deliverAs": "steer", "triggerTurn": True, "display": True,
            "summary": "cccp c1 deadline met Bob · ← bob@h:cc-bbbbbb: first halfsecond half",
        }])

    def test_whatever_may_need_the_comrade_still_costs_a_turn(self):
        [got] = self._compact([self._batch([self.IDLE, self.MISSED, self.SHUTDOWN, self.UNKNOWN, self.ALIAS])])
        self.assertEqual(got, [
            {"content": self._sent([self.IDLE, self.ALIAS]), "deliverAs": "followUp", "triggerTurn": False, "display": False,
             "summary": "cccp c1 idle 30m · alias +Bob"},
            {"content": self._sent([self.MISSED, self.SHUTDOWN, self.UNKNOWN]), "deliverAs": "followUp", "triggerTurn": True, "display": True,
             "summary": "cccp c1 deadline MISSED Bob · shutdown reason=signal · weather today=sunny"},
        ])

    def test_a_mixed_burst_keeps_every_line_exactly_once(self):
        lines = [self.READY, self.MET, self.MSG, self.ALIAS, self.PART, self.MISSED, self.IDLE]
        [got] = self._compact([self._batch(lines)])
        self.assertEqual([(d["deliverAs"], d["triggerTurn"]) for d in got], [("followUp", False), ("steer", True), ("followUp", True)])
        sent = [l for d in got for l in d["content"].removeprefix(f"CCCP cell event {self.CELL}: ").split("\n")]
        self.assertEqual(sorted(sent), sorted(lines))

    def test_broadcast_and_truncated_bodies_summarise_on_one_line(self):
        [[b], [t]] = self._compact([self._batch([self.BCAST]), self._batch([self.LONG])])
        self.assertEqual(b["summary"], "cccp c1 ← Bob (all): all hands: read this")
        self.assertEqual(t["summary"], "cccp c1 ← Bob: full design doc…")

    def test_alarms_and_notices_pass_through_uncompacted(self):
        alarm = {"content": "Your CCCP watchtower for cell 'c1' exited (code=1).", "deliverAs": "steer", "triggerTurn": True}
        notice = {"content": "Re-armed CCCP watchtowers for 'c1'.", "deliverAs": "nextTurn", "triggerTurn": False}
        self.assertEqual(self._compact([[self.CELL, alarm], [self.CELL, notice]]), [[alarm], [notice]])

    def test_the_renderer_draws_one_line_only_for_compacted_events(self):
        theme = '{ fg: (c, s) => `<${c}>${s}</${c}>` }'
        opts = '(e) => ({ expanded: e, outputPad: 1 })'
        got = self._js(
            f'(() => {{ const t = {theme}, o = {opts};'
            '  const compact = { role: "custom", customType: "cccp-event", content: "CCCP cell event c1: message from=Bob", display: true, details: { compact: true, summary: "cccp c1 ← Bob: hi" } };'
            '  const legacy = { ...compact, details: undefined };'
            '  return { collapsed: m.renderCellEvent(compact, o(false), t).render(200),'
            '           narrow: m.renderCellEvent(compact, o(false), t).render(12),'
            '           expanded: m.renderCellEvent(compact, o(true), t).render(200).length > 1,'
            '           legacy: m.renderCellEvent(legacy, o(false), t) ?? null }; })()'
        )
        self.assertEqual(len(got["collapsed"]), 1)
        self.assertIn("cccp c1 ← Bob: hi", got["collapsed"][0])
        self.assertIn("<dim>", got["collapsed"][0])
        self.assertEqual(len(got["narrow"]), 1, "one row at any width: truncated, never wrapped")
        self.assertTrue(got["expanded"], "the expand toggle shows the raw event")
        self.assertIsNone(got["legacy"], "an uncompacted event keeps Pi's default rendering")


class EventSurface(unittest.TestCase):
    """A joined Pi comrade gets concise event turns and an explicit idle knob."""

    def _extension_values(self):
        script = (
            'import("./integrations/pi/cccp-comrade.ts").then(m => {'
            '  console.log(JSON.stringify({'
            '    event: m.eventMessage("second-cell", "idle quiet=30m"),'
            '    defaultArgs: m.watchtowerArgs("second-cell"),'
            '    disabledArgs: m.watchtowerArgs("second-cell", 0),'
            '    alsoArgs: m.watchtowerArgs("second-cell", undefined, ["me@h:pi-aaaaaa", "me@h:pi-bbbbbb"])'
            '  }));'
            '}, e => { console.error(e.message); process.exit(1); });'
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, CCCP_PLUGIN_DATA=td)
            r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=REPO,
                               env=env, capture_output=True, text=True, timeout=60)
        if r.returncode != 0 and "Unknown file extension" in r.stderr + r.stdout:
            self.skipTest("SKIPPED LOUDLY: this node cannot import TypeScript "
                          "natively (needs Node >= 23) - event-surface test not run")
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_event_turn_is_the_raw_line_behind_one_label(self):
        out = self._extension_values()
        self.assertEqual(out["event"], "CCCP cell event second-cell: idle quiet=30m",
                         "an event turn is the label, the slug, and the untouched watchtower line")
        for doctrine in ("cccp_dispatch", "JSON-encoded", "cccp read"):
            self.assertNotIn(doctrine, out["event"],
                             f"{doctrine!r} is skill doctrine; it must not ride along on every event")

    def test_event_label_still_matches_the_skill_trigger(self):
        """The skill's frontmatter triggers on the literal label, so the two move together."""
        out = self._extension_values()
        trigger = re.search(r'"([^"]*cell event[^"]*)"', SKILL.read_text(), re.IGNORECASE)
        self.assertIsNotNone(trigger, "cccp-chat's description no longer quotes an event-label trigger")
        self.assertIn(trigger.group(1), out["event"],
                      "every event must contain the phrase the cccp-chat skill triggers on")

    def test_idle_zero_reaches_watchtower_and_default_stays_unchanged(self):
        out = self._extension_values()
        self.assertEqual(out["defaultArgs"], ["watchtower", "second-cell"],
                         "omitting idle_minutes must leave cccp's own default in force")
        self.assertEqual(out["disabledArgs"], ["watchtower", "second-cell", "--idle", "0"])

    def test_also_ids_reach_the_watchtower_one_flag_each(self):
        """#52: a successor hears messages still sent to its predecessor's raw id."""
        out = self._extension_values()
        self.assertEqual(out["alsoArgs"], ["watchtower", "second-cell", "--also", "me@h:pi-aaaaaa", "--also", "me@h:pi-bbbbbb"])


class ReloadSurvival(unittest.TestCase):
    """Pi's `/reload` must not kill a joined comrade (#33).

    Reload is in-process: pi emits session_shutdown, then invalidates the `pi` handle every
    extension captured at load time, so any later call on it throws. The extension's own
    session_shutdown handler kills its watchtowers - and that kill is what produces the last
    stdout line, because `cccp watchtower` signs off with a `shutdown` event on SIGTERM. That
    line then lands in the readline callback holding the now-stale handle. Unguarded, the throw
    escapes an async callback as an uncaughtException and pi exits, taking the comrade's window
    with it. Both halves are pinned here: the sign-off that creates the hazard, and the guard.
    """

    def test_sigterm_makes_the_watchtower_sign_off_on_stdout(self):
        """The hazard itself: killing a watchtower yields one MORE line, it does not just stop."""
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, CCCP_PLUGIN_DATA=td, CCCP_COMRADE_ID="dev@test:cc-reload")
            env.pop("CCCP_ACTIVE_BACKEND", None)
            tower = subprocess.Popen([str(CCCP), "watchtower", f"reload-probe-{uuid.uuid4().hex[:6]}", "--idle", "0"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
            try:
                lines: queue.Queue = queue.Queue()
                threading.Thread(target=lambda: [lines.put(x) for x in tower.stdout], daemon=True).start()
                try:
                    ready = lines.get(timeout=30)
                except queue.Empty:
                    self.skipTest("SKIPPED LOUDLY: the watchtower never reached `ready` - backend unreachable?")
                self.assertTrue(ready.startswith("ready "), f"expected a ready line, got: {ready!r}")
                # SIGTERM is armed only after `ready`, which is exactly when a join has a live tower.
                tower.terminate()
                try:
                    farewell = lines.get(timeout=15)
                except queue.Empty:
                    self.fail("the watchtower stopped emitting on SIGTERM - if this is now true by design, "
                              "#33's guard is still required for lines already in the pipe, so keep it")
                self.assertTrue(farewell.startswith("shutdown "),
                                f"expected a shutdown sign-off after SIGTERM, got: {farewell!r}")
            finally:
                tower.kill()
                tower.wait(timeout=10)

    def test_no_watchtower_reader_can_ever_reach_pi_directly(self):
        """The guard, restated for the design that replaced the kill.

        #33's crash was a watchtower line reaching a `pi` handle a reload had invalidated. The old fix
        dropped such lines; this one removes the coupling entirely. The readers are attached ONCE and
        outlive every extension instance, so they must not close over `pi` at all - they hand lines to
        `emit`, which routes to whichever instance currently owns the session or buffers until one does.
        """
        src = EXTENSION.read_text()
        arm = re.search(r'function armWatchtower.*?\n\t\}', src, re.DOTALL)
        self.assertIsNotNone(arm, "armWatchtower moved; re-point this test")
        self.assertNotIn("pi.sendMessage", arm.group(0),
                         "the readers outlive the instance that created them, so nothing attached in "
                         "armWatchtower may capture `pi` - route through emit() and the stash sink (#33)")
        shutdown = re.search(r'pi\.on\("session_shutdown".*?\n\t\}\);', src, re.DOTALL)
        self.assertIsNotNone(shutdown, "the session_shutdown handler moved; re-point this test")
        self.assertRegex(shutdown.group(0).split("event.reason")[0], r'stash\.sink = null;',
                         "session_shutdown must drop the sink BEFORE any branch or early return, or a "
                         "line arriving mid-reload reaches a `pi` that is already invalid")
        start = re.search(r'pi\.on\("session_start".*?\n\t\}\);', src, re.DOTALL)
        sink = start.group(0).split("stash.sink =")[1].split("const held")[0]
        self.assertTrue(re.search(r'try\s*\{.*?pi\.sendMessage.*?\}\s*catch', sink, re.DOTALL),
                        "the sink's sendMessage must sit in a try/catch: a throw here is an "
                        "uncaughtException in an async callback, which exits pi outright (#33)")


class SurviveReload(unittest.TestCase):
    """A `/reload` must cost a CCCP comrade nothing at all (#38).

    The watchtower was never killed BY the reload - this extension killed it, in session_shutdown, and
    then #33 told the model it had gone deaf. Neither was necessary. The pi process owns the watchtower
    and survives a reload intact; only the extension instance is replaced. So on `reason === "reload"`
    nothing is signalled, nothing restarts, and the model is told nothing, because nothing happened to
    tell it about.

    Measured in a live pi 0.84.2 TUI before any of this was written: an event stream ran unbroken across
    a reload, the line before and the line after delivered by different extension instances, and the
    child process kept the same pid throughout.

    Two things carry state across, for two different jobs. The `globalThis` stash carries the LIVE
    objects (ChildProcess handles, open streams) that no session entry could hold. The sanctioned
    `pi.appendEntry` record carries the serializable facts, and exists so that an instance which comes up
    WITHOUT the stash can tell "never joined" from "joined and now deaf". Pi does not document the stash
    surviving - `docs/extensions.md` warns the opposite - so the record is not redundancy, it is the
    thing that stops a future Pi from turning this into silence.
    """

    def setUp(self):
        self.src = EXTENSION.read_text()

    def _shutdown(self):
        m = re.search(r'pi\.on\("session_shutdown".*?\n\t\}\);', self.src, re.DOTALL)
        self.assertIsNotNone(m, "the session_shutdown handler moved; re-point this test")
        return m.group(0)

    def _start(self):
        m = re.search(r'pi\.on\("session_start".*?\n\t\}\);', self.src, re.DOTALL)
        self.assertIsNotNone(m, "the session_start handler moved; re-point this test")
        return m.group(0)

    def _recover(self):
        m = re.search(r'function recoverAfterReload.*?\n\t\}', self.src, re.DOTALL)
        self.assertIsNotNone(m, "recoverAfterReload moved or was renamed; re-point this test")
        return m.group(0)

    # ---- the fast path: a reload changes nothing ----

    def test_a_reload_kills_nothing(self):
        reload_branch = self._shutdown().split('event.reason === "reload"')[1].split("return;")[0]
        self.assertNotIn(".kill()", reload_branch,
                         "a reload must not kill a watchtower - that kill IS the bug in #38, and it was "
                         "never something pi did to us")

    def test_only_a_reload_is_treated_as_a_continuation(self):
        """`new`, `resume` and `fork` switch sessions IN PROCESS. Carrying live watchtowers into one of
        those would feed a session another session's cell events - so the test is that the gate names
        reload positively, never that it merely excludes `quit`."""
        shutdown = self._shutdown()
        self.assertIn('event.reason === "reload"', shutdown,
                      "the keep-alive gate must name reload positively")
        self.assertNotIn('!== "quit"', shutdown,
                         "excluding only `quit` would carry live watchtowers into a resumed or forked "
                         "session, which never joined those cells")

    def test_every_other_reason_kills_and_clears(self):
        shutdown = self._shutdown()
        after = shutdown[shutdown.index("stash.closed = true"):]
        self.assertIn(".kill()", after, "a real exit or a session switch must still kill every watchtower")
        self.assertIn("stash.pending.length = 0", after,
                      "buffered events belong to the session that is ending; a resumed session must not "
                      "be handed them")
        self.assertIn("stash.closed = true", after,
                      "with no successor coming, later emissions must be dropped rather than buffered "
                      "forever")

    def test_the_fast_path_tells_the_model_nothing(self):
        """The whole point. A reload is routine; a comrade that announces one has merely traded a
        failure for a notification."""
        recover = self._recover()
        survived = recover.split("stash.towers.size > 0")[1].split("recorded.unreadable")[0]
        self.assertNotIn("emit(", survived,
                         "when the watchtowers survived there is nothing to report - saying so would "
                         "make /reload visible to the agent again, which is exactly what #38 removes")
        self.assertIn("return", survived, "the fast path returns without touching the fallback")

    def test_handover_events_are_buffered_not_dropped(self):
        """The reload window is ~20ms of real time in which no instance owns the sink. Dropping those
        lines would make the reload lossy in a way no one could see; buffering makes it merely late."""
        emit = re.search(r'function emit\(.*?\n\}', self.src, re.DOTALL)
        self.assertIsNotNone(emit, "emit() moved; re-point this test")
        self.assertIn("stash.pending.push", emit.group(0),
                      "an event arriving while no instance owns the sink must be held, not dropped")
        start = self._start()
        self.assertIn("stash.pending.splice(0)", start,
                      "the new instance must drain what the handover buffered, or the buffer is a "
                      "slower way of losing the same events")
        self.assertLess(start.index("stash.sink ="), start.index("takeOrphanedCells"),
                        "claim the sink before anything else can produce a line")

    # ---- the record: how a lost stash is noticed ----

    def test_the_record_is_written_even_when_the_stash_survived(self):
        """It is tombstoned unread on the fast path, and that is fine - it costs one entry and it is the
        only thing standing between a future Pi teardown and silent deafness."""
        reload_branch = self._shutdown().split('event.reason === "reload"')[1].split("return;")[0]
        self.assertIn("pi.appendEntry", reload_branch,
                      "every reload must record the joined cells, because this instance cannot know "
                      "whether the NEXT one will still have the stash")

    def test_nothing_is_recorded_when_nothing_was_joined(self):
        """The dormancy contract: a session that never joined leaves no trace, entries included."""
        reload_branch = self._shutdown().split('event.reason === "reload"')[1].split("return;")[0]
        self.assertLess(reload_branch.index("stash.towers.size > 0"), reload_branch.index("pi.appendEntry"),
                        "the emptiness check must come BEFORE the entry is written, or a never-joined "
                        "session starts leaving session entries behind")

    def test_the_record_carries_the_join_config_not_just_the_slug(self):
        reload_branch = self._shutdown().split('event.reason === "reload"')[1].split("return;")[0]
        self.assertIn("idleMinutes", reload_branch,
                      "the record must carry each cell's idle setting, or a fallback re-arm silently "
                      "restores heartbeats the comrade had disabled (#38)")
        self.assertIn("also", reload_branch, "and its --also ids, or a fallback re-arm stops hearing the predecessor's id (#52)")

    def test_the_record_is_taken_on_every_start_whatever_the_reason(self):
        start = self._start()
        take = re.search(r'const recorded = takeOrphanedCells\(.*?\);', start, re.DOTALL)
        self.assertIsNotNone(take, "takeOrphanedCells moved; re-point this test")
        self.assertNotIn("event.reason", take.group(0),
                         "the TAKE must stay unconditional - gating it parks the record and lets a "
                         "later reload re-arm cells this comrade left behind long ago")

    # ---- the fallback: what happens the day the stash is gone ----

    def test_a_lost_stash_falls_back_to_rearming(self):
        recover = self._recover()
        self.assertIn("armWatchtower", recover,
                      "with the stash gone, the recorded cells are all that is left and must be re-armed")
        self.assertIn("recorded.cells", recover, "the fallback re-arms from the sanctioned record")

    def test_an_unreadable_record_alarms_rather_than_guessing(self):
        """A session that reloads across an upgrade carries the PREVIOUS version's record shape. We will
        not guess what it meant - but a comrade that was joined to SOMETHING and cannot tell what is
        #33's deaf comrade, and silence is the one answer that is certainly wrong."""
        recover = self._recover()
        unreadable = recover.split("recorded.unreadable.length > 0")[1].split("return;")[0]
        self.assertIn("triggerTurn: true", unreadable,
                      "an unreadable record means deaf-and-cannot-say-which-cells, which is worth a turn")
        self.assertIn("cccp_join", unreadable, "the alarm must name the tool the model rejoins with")
        self.assertNotIn("armWatchtower", unreadable,
                         "we do not guess what an older version's record meant; we report it")

    def test_a_failed_rearm_still_costs_a_turn_like_every_other_deaf_alarm(self):
        """`nextTurn` would sit unread until the user happened to type again - that is the silence #33
        exists to break, and a failed re-arm is exactly #33's deaf comrade."""
        failure = self._recover().split("failed.length > 0")[1]
        self.assertIn("triggerTurn: true", failure, "a failed re-arm IS the deaf comrade")
        self.assertIn("cccp_join", failure, "the failure notice must name the tool the model rejoins with")

    def test_a_successful_fallback_rearm_does_not_cost_a_turn(self):
        success = self._recover().split("armed.length > 0")[1].split("failed.length > 0")[0]
        self.assertIn('deliverAs: "nextTurn"', success,
                      "a recovered comrade is not deaf; only going deaf earns a turn of its own")
        self.assertNotIn("triggerTurn: true", success,
                         "recovering from a reload must not trigger a turn just to say it worked")

    def test_the_fallback_notice_admits_the_gap_the_fast_path_does_not_have(self):
        """A RESTARTED watchtower starts at the live edge and never replays backlog (bin/cccp's
        initial_scan fast-forwards past everything already written), so the fallback really did miss the
        reload window. The fast path never stopped polling and has no such gap - which is why only this
        notice mentions one."""
        success = self._recover().split("armed.length > 0")[1].split("failed.length > 0")[0]
        self.assertIn("cccp read", success,
                      "the fallback must point at the one command that shows what the window swallowed")

    def test_rearm_waits_for_the_resolved_environment(self):
        """Spawning needs PATH pointing at the cccp binary and CCCP_COMRADE_ID naming the identity the
        new watchtower claims; both are resolveEnvironment's output."""
        start = self._start()
        self.assertLess(start.index("resolveEnvironment"), start.index("recoverAfterReload"),
                        "recovery must be sequenced AFTER resolveEnvironment")
        self.assertLess(start.index("recoverAfterReload"), start.index("telemetry.initialize"),
                        "and BEFORE telemetry, which can wait while a deaf comrade cannot")

    # ---- structure ----

    def test_the_stash_is_namespaced_and_lives_on_globalThis(self):
        """Module scope does not survive a reload; globalThis does. It is shared with the whole Pi
        runtime and every other extension, so the key must not be a common word."""
        self.assertIn("globalThis", self.src, "the live handles have nowhere else to survive a reload")
        key = re.search(r'const STASH_KEY = "([^"]+)"', self.src)
        self.assertIsNotNone(key, "STASH_KEY moved; re-point this test")
        self.assertIn("cccp", key.group(1).lower(),
                      "a globalThis key shared with the whole runtime must be namespaced to cccp")

    def test_the_undocumented_mechanism_is_never_the_only_mechanism(self):
        """Pi does not document globalThis surviving a reload and warns against assuming in-memory state
        does. Relying on it alone would mean a future Pi silently reintroduces the deaf comrade."""
        recover = self._recover()
        self.assertIn("recorded.cells", recover,
                      "there must be a sanctioned fallback behind the globalThis fast path")
        self.assertIn("globalThis", self.src)

    def test_join_and_rearm_cannot_drift_apart(self):
        """One spawn site. A re-arm that built its own would be free to diverge from a join - different
        idle handling, no stderr tail, no death alarm - and nothing here would notice.

        This test also exists because its predecessor did not catch a change of exactly this kind: the
        old doctrine was pinned by asserting `spawn(` did not appear in the session_start body, and
        extracting the spawn into a helper satisfied that assertion while reversing the rule it
        protected. Structure, not proximity."""
        self.assertEqual(self.src.count("spawn(CCCP"), 1,
                         "exactly one place may spawn a watchtower, so join and re-arm cannot disagree")
        arm = re.search(r'function armWatchtower.*?\n\t\}', self.src, re.DOTALL).group(0)
        self.assertIn("watchtowerArgs(cell, idleMinutes, also)", arm,
                      "the shared spawn must pass the recorded idle setting and --also ids through")

    def test_a_watchtower_that_cannot_spawn_is_never_an_uncaught_error(self):
        """An unhandled `error` event on a ChildProcess is thrown, and a throw in an async callback is
        the uncaughtException that exits pi outright - #33's failure mode by a different road, reachable
        now that a fallback re-arm can spawn with no model in the loop."""
        arm = re.search(r'function armWatchtower.*?\n\t\}', self.src, re.DOTALL).group(0)
        self.assertIn('proc.on("error"', arm,
                      "a spawn failure must be reported as one dead cell, not kill the whole comrade")

class SurviveHardDeath(unittest.TestCase):
    """A session resumed after its process died hard must come back hearing, and a session switch must not go deaf (#50).

    Measured in a live pi 0.85.1 TUI: `pi --session <id>` in a fresh process reports `startup`, not `resume`, so a gate
    naming `resume` would never fire for the case it exists for. And `/new` left `stash.closed` set for the rest of the
    process, dropping every event - a rejoin's `ready` line and dispatches included - while the watchtower ran fine.
    """

    def setUp(self):
        self.src = EXTENSION.read_text()

    def _start(self):
        m = re.search(r'pi\.on\("session_start".*?\n\t\}\);', self.src, re.DOTALL)
        self.assertIsNotNone(m, "the session_start handler moved; re-point this test")
        return m.group(0)

    def _recover(self):
        m = re.search(r'async function recoverAfterHardDeath.*?\n\t\}', self.src, re.DOTALL)
        self.assertIsNotNone(m, "recoverAfterHardDeath moved or was renamed; re-point this test")
        return m.group(0)

    def test_joined_cells_come_from_the_sessions_own_join_results(self):
        script = (
            'import { joinedCells } from "./integrations/pi/cccp-comrade.ts";'
            'const tr = (toolName, details) => ({ type: "message", message: { role: "toolResult", toolName, details } });'
            'console.log(JSON.stringify(joinedCells(['
            '  tr("cccp_join", { cell: "a" }), tr("cccp_dispatch", { cell: "x" }), { type: "custom", customType: "cccp-cells-orphaned" },'
            '  tr("cccp_join", { cell: "a", idleMinutes: 0 }), tr("cccp_join", { cell: "b" }), tr("cccp_join", {}),'
            '  tr("cccp_join", { cell: "c", also: ["me@h:pi-aaaaaa", 7] })])));'
        )
        r = subprocess.run(["node", "--no-warnings", "--input-type=module", "-e", script], cwd=REPO, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [{"cell": "a", "idleMinutes": 0}, {"cell": "b"}, {"cell": "c", "also": ["me@h:pi-aaaaaa"]}],
                         "one entry per cell, the newest idle setting winning, and nothing from other tools")

    def test_join_records_its_idle_setting_in_the_session(self):
        self.assertIn("details: { cell, idleMinutes: params.idle_minutes, also: params.also }", self.src,
                      "a re-arm after a hard death can only restore the idle setting and --also ids the join recorded")

    def test_an_already_joined_result_records_what_the_tower_holds(self):
        """joinedCells takes the NEWEST cccp_join result per cell, so an `Already joined` result with a bare cell
        would make a later re-arm forget the idle setting and --also ids the tower was armed with."""
        self.assertRegex(self.src, r"(?s)Already joined cell.{0,300}?details: \{ cell, idleMinutes: tower\.idleMinutes, also: tower\.also \}")

    def test_join_refuses_an_alias_as_also(self):
        m = re.search(r'name: "cccp_join".*?\n\t\}\);', self.src, re.DOTALL)
        self.assertIsNotNone(m, "the cccp_join tool moved; re-point this test")
        self.assertIn("isComradeId", m.group(0), "an alias in `also` must be refused at the join, not by a watchtower that then dies")

    def test_dispatch_prefers_aliases_over_raw_ids(self):
        """#52: every traced late misroute addressed a retired seat's raw id; an alias follows the seat."""
        m = re.search(r'name: "cccp_dispatch".*?parameters: Type\.Object\(\{.*?\}\),', self.src, re.DOTALL)
        self.assertIsNotNone(m, "the cccp_dispatch tool moved; re-point this test")
        self.assertRegex(m.group(0), r"(?i)prefer[^.]*alias", "the `to` schema must steer the model to aliases first")

    def test_every_start_but_a_reload_checks_for_a_hard_death(self):
        start = self._start()
        self.assertRegex(start, r'if \(event\.reason === "reload"\) recoverAfterReload\(recorded\);\s*(//.*\n\s*)*else void recoverAfterHardDeath\(',
                         "the hard-death path must cover every non-reload reason: a fresh-process resume reports `startup`")
        self.assertLess(start.index("resolveEnvironment"), start.index("recoverAfterHardDeath"),
                        "re-arming needs the resolved environment, as the reload path does")

    def test_only_a_hard_death_is_rearmed(self):
        """`cccp status` already tells a hard death (`dead ... stale`) from a leave or a quit (`stopped`); a cell left
        on purpose must stay left."""
        recover = self._recover()
        self.assertIn('startsWith("dead ")', recover, "only a stale pid record means the watchtower died with the process")
        self.assertIn("armWatchtower", recover, "and that is re-armed through the one shared spawn site")

    def test_a_successful_rearm_is_a_quiet_note_and_a_failure_an_alarm(self):
        recover = self._recover()
        success = recover.split("armed.length > 0")[1].split("failed.length > 0")[0]
        self.assertIn('deliverAs: "nextTurn"', success, "a recovered comrade is not deaf; the note waits for the next turn")
        self.assertNotIn("triggerTurn: true", success)
        self.assertIn("cccp read", success, "the note must point at the backlog the restart cannot replay")
        failure = recover.split("failed.length > 0")[1]
        self.assertIn("triggerTurn: true", failure, "a failed re-arm IS the deaf comrade")
        self.assertIn("cccp_join", failure)

    def test_a_new_session_reopens_the_stash(self):
        start = self._start()
        self.assertIn("stash.closed = false", start, "`new`, `resume` and `fork` start a successor in the same process")
        self.assertLess(start.index("stash.closed = false"), start.index("stash.pending.splice(0)"))

    def test_a_watchtower_killed_at_a_session_switch_never_speaks_into_the_next(self):
        shutdown = re.search(r'pi\.on\("session_shutdown".*?\n\t\}\);', self.src, re.DOTALL).group(0)
        kill = shutdown[shutdown.index("stash.closed = true"):]
        self.assertLess(kill.index("tower.released = true"), kill.index("tower.proc.kill()"),
                        "mark it released before the kill, or its shutdown line can beat the mark")
        arm = re.search(r'function armWatchtower.*?\n\t\}', self.src, re.DOTALL).group(0)
        # Checked where the stdout lines are delivered: flush, which batches them as the Monitor does (#68).
        reader = arm.split("const flush")[1].split("input: proc.stderr!")[0]
        self.assertIn("tower.released", reader, "a released watchtower's last lines belong to the session that ended")
        exit_handler = arm.split('proc.on("exit"')[1]
        self.assertLess(exit_handler.index("tower.released"), exit_handler.index("emit("),
                        "a released watchtower's death is not this session's deaf alarm")


class WatchtowerDeath(unittest.TestCase):
    """How a watchtower died must reach the comrade, not just that it died.

    A Claude Code comrade watches the same `cccp watchtower` under the Monitor tool and is told what
    killed it. This extension is a thin shim over the same program, so a Pi comrade should learn no
    less - and a signal death is the case that used to arrive as `code=null`, which is true and
    useless. SIGKILL is a different conversation with the user than a non-zero exit: it usually means
    the OOM killer rather than a bug in cccp."""

    def setUp(self):
        self.src = EXTENSION.read_text()

    def _arm(self):
        m = re.search(r"function armWatchtower.*?\n\t\}", self.src, re.DOTALL)
        self.assertIsNotNone(m, "armWatchtower moved or was renamed; re-point this test")
        return m.group(0)

    def test_the_exit_handler_takes_the_signal_node_hands_it(self):
        """Node's `exit` is (code, signal). Taking only the first argument silently discards the one
        fact that matters when a process is killed rather than exiting."""
        self.assertRegex(self._arm(), r'\.on\("exit",\s*\(code,\s*signal\)',
                         "the exit handler must accept the signal argument, not just the code")

    def test_a_signal_death_is_reported_as_a_signal_not_as_code_null(self):
        arm = self._arm()
        self.assertIn("signal ?", arm,
                      "a signal death must render the signal; code is null in that case")
        self.assertNotIn("(code=${code})", arm,
                         "the alarm must not hardcode code=, which prints `code=null` on a signal death")

    def test_both_the_log_and_the_alarm_say_how_it_died(self):
        """The log serves whoever reads pi-comrade.log afterwards; the alarm serves the agent in the
        moment. Fixing one and not the other leaves the two disagreeing about the same death."""
        arm = self._arm()
        self.assertEqual(arm.count("${how}"), 2,
                         "both the log line and the emitted alarm must carry how the watchtower died")

    def test_node_really_does_hand_over_the_signal(self):
        """Guards the assumption the fix rests on, rather than trusting the docs: a killed child
        reports code=None and names the signal."""
        # `exec` so the signal reaches the sleep itself: without it, killing the sh leaves an orphaned
        # sleep holding the inherited stdio pipes open, and node waits out the full sleep before
        # exiting - which cost this one test 30 seconds. Explicit exit for the same reason.
        script = (
            'const { spawn } = require("node:child_process");'
            'const p = spawn("sh", ["-c", "exec sleep 30"], { stdio: ["ignore", "pipe", "pipe"] });'
            'p.on("exit", (code, signal) => {'
            '  console.log(JSON.stringify({ code, signal }));'
            '  process.exit(0);'
            '});'
            'setTimeout(() => p.kill("SIGKILL"), 100);'
        )
        r = subprocess.run(["node", "--no-warnings", "-e", script],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertIsNone(out["code"], "a signal death carries no exit code")
        self.assertEqual(out["signal"], "SIGKILL", "the signal is what there is to report")


class TypeCheck(unittest.TestCase):
    def test_extension_typechecks(self):
        if not (REPO / "node_modules" / ".bin" / "tsc").exists():
            self.skipTest("SKIPPED LOUDLY: node_modules absent - run `npm install` "
                          "to enable the typecheck test")
        r = subprocess.run(["npm", "run", "typecheck"], cwd=REPO,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, f"tsc failed:\n{r.stdout}\n{r.stderr}")


class Dormancy(unittest.TestCase):
    """No cccp_join call => a plain pi run is completely unaffected."""

    def test_no_watchtower_and_no_log_without_join(self):
        if shutil.which("pi") is None:
            self.skipTest("SKIPPED LOUDLY: pi binary not on PATH - "
                          "`npm install -g @earendil-works/pi-coding-agent` "
                          "to enable the dormancy test")
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "logs" / "pi-comrade.log"
            env = dict(os.environ)
            env["CCCP_PLUGIN_DATA"] = td
            r = subprocess.run(
                ["pi", "--mode", "rpc", "--no-skills",
                 "--extension", str(EXTENSION)],
                cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0,
                             f"pi exited {r.returncode}:\n{r.stderr[-2000:]}")
            self.assertFalse(log.exists(),
                             f"dormant extension wrote a log: {log.read_text() if log.exists() else ''}")


# --------------------------------------------------------------------------
# Live half - a real Pi session joins a real cell. Opt-in, credentialed, slow.
# --------------------------------------------------------------------------


def _live_skip_reason():
    """Why the live half cannot run, or None. Never returns None optimistically:
    a live test that quietly turns green without ever reaching a model would be
    worse than no test at all."""
    if os.environ.get("CCCP_LIVE_PI") != "1":
        return ("CCCP_LIVE_PI is not 1 - the live half spends model credits and "
                "~1 minute of wall clock, so it is opt-in. Run with "
                "CCCP_LIVE_PI=1 to exercise a real Pi comrade.")
    if shutil.which("pi") is None:
        return ("pi binary not on PATH - `npm install -g "
                "@earendil-works/pi-coding-agent` to enable the live half")
    # Pi authenticates from an API key in env OR from its own auth store; the
    # issue text named ANTHROPIC_API_KEY alone, which is not how a subscription
    # install actually authenticates.
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("PI_API_KEY")
            or (Path.home() / ".pi" / "agent" / "auth.json").exists()):
        return ("no Pi credentials found (ANTHROPIC_API_KEY / PI_API_KEY / "
                "~/.pi/agent/auth.json) - the live half cannot reach a model")
    return None


class _Observer:
    """A plain `cccp watchtower` on the scratch cell, standing in for a peer
    comrade: everything the Pi comrade does must be visible HERE, in the wire
    format, not merely inside Pi's own transcript."""

    def __init__(self, slug, env):
        self.lines = []
        self._q = queue.Queue()
        self.proc = subprocess.Popen(
            [str(CCCP), "watchtower", slug], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self._q.put(line.rstrip("\n"))

    def await_line(self, predicate, timeout, what):
        """Block until a watchtower line satisfies predicate; return it."""
        deadline = time.monotonic() + timeout
        while True:
            for line in self.lines:
                if predicate(line):
                    return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"timed out after {timeout}s waiting for {what}.\n"
                    f"Observer saw:\n" + ("\n".join(self.lines) or "  (nothing)"))
            try:
                self.lines.append(self._q.get(timeout=min(remaining, 1.0)))
            except queue.Empty:
                pass

    def drain(self):
        while True:
            try:
                self.lines.append(self._q.get_nowait())
            except queue.Empty:
                return list(self.lines)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
        for pipe in (self.proc.stdout, self.proc.stderr):
            if pipe:
                pipe.close()


class _LiveHarness:
    """Scratch cell + peer observer watchtower + a Pi session over RPC.
    Mixed into the TestCases below; not collected on its own."""

    JOIN_TIMEOUT = 120
    REPLY_TIMEOUT = 120

    def setUp(self):
        reason = _live_skip_reason()
        if reason:
            self.skipTest("SKIPPED LOUDLY: " + reason)
        self.slug = f"pitest-{uuid.uuid4().hex[:8]}"
        self._td = tempfile.TemporaryDirectory()
        data = Path(self._td.name)
        # Scratch data dir + explicit local-fs backend: the live test must never
        # touch the developer's real cells or a shared remote backend.
        self.env = dict(os.environ)
        self.env.update(
            CCCP_PLUGIN_DATA=str(data),
            CCCP_ACTIVE_BACKEND="local-fs",
            CCCP_LOCAL_FS_ROOT=str(data / "backend" / "local-fs"),
            CCCP_ALIAS_TRIGGER=ALIAS_TRIGGER,
            # Strip the repo's bin dir from PATH: with the extension the join
            # puts it back (that is the extension's job), and without it the
            # control below is only honest if the session truly has no route to
            # the cell - no cccp tool AND no cccp binary.
            PATH=os.pathsep.join(
                p for p in os.environ.get("PATH", "").split(os.pathsep)
                if p and os.path.abspath(p) != str(REPO / "bin")),
        )
        self.observer_id = "observer@pitest:obs001"
        obs_env = dict(self.env, CCCP_COMRADE_ID=self.observer_id)
        self.observer = _Observer(self.slug, obs_env)
        self.observer.await_line(lambda l: l.startswith("ready "), 30,
                                 "the observer watchtower's own ready event")
        self.pi = None
        self.addCleanup(self._teardown)

    def _teardown(self):
        if self.pi:
            if self.pi.poll() is None:
                self.pi.kill()
                self.pi.wait(timeout=15)
            for pipe in (self.pi.stdin, self.pi.stdout, self.pi.stderr):
                if pipe and not pipe.closed:
                    pipe.close()
        self.observer.stop()
        self._sweep_scratch_processes()
        subprocess.run([str(CCCP), "rm", self.slug, "--yes"], env=self.env,
                       capture_output=True, text=True)
        self._td.cleanup()

    def _sweep_scratch_processes(self):
        """Kill anything still mentioning this run's slug. The model under test
        holds a real bash tool and WILL improvise: an early draft of this test
        (cwd=repo) had it nohup its own `./bin/cccp watchtower <slug>`, which
        then outlived the Pi session as an orphan polling a deleted cell. The
        neutral cwd and scrubbed PATH make that route impossible now; this sweep
        is the belt to that suspenders, because a leaked watchtower is exactly
        the #12 nuisance these tests exist to prevent."""
        r = subprocess.run(["pgrep", "-f", self.slug],
                           capture_output=True, text=True)
        for pid in (int(p) for p in r.stdout.split()):
            if pid == os.getpid():
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    # -- Pi RPC plumbing ---------------------------------------------------

    def _launch_pi(self, with_extension=True):
        """Start `pi --mode rpc`, with or without the cccp extension. RPC mode
        is strict JSONL over stdin/stdout: commands in, events out."""
        argv = ["pi", "--mode", "rpc", "--no-session", "--no-extensions",
                "--no-skills", "--no-prompt-templates", "--no-context-files"]
        if with_extension:
            argv += ["--extension", str(EXTENSION),
                     "--tools", "bash,cccp_join,cccp_dispatch"]
        else:
            argv += ["--tools", "bash"]
        # Neutral cwd, never the repo: from a checkout the model could reach the
        # cell by shelling out to ./bin/cccp, which would make the control below
        # meaningless (measured: it does exactly that). It also proves the
        # extension self-locates its binary rather than relying on cwd.
        self.pi = subprocess.Popen(
            argv, cwd=self._td.name,
            env=dict(self.env, CCCP_COMRADE_ID=self.pi_id),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        self._events = queue.Queue()
        threading.Thread(target=self._pump_pi, daemon=True).start()
        return self.pi

    def _pump_pi(self):
        for line in self.pi.stdout:
            line = line.strip("\r\n")
            if not line:
                continue
            try:
                self._events.put(json.loads(line))
            except json.JSONDecodeError:
                pass

    def _prompt(self, message):
        self.pi.stdin.write(json.dumps(
            {"type": "prompt", "message": message,
             "streamingBehavior": "followUp"}) + "\n")
        self.pi.stdin.flush()

    @property
    def pi_id(self):
        return "pi@pitest:pilive"

    def _from_pi(self, line):
        """A message event sent by the Pi comrade. An armed watchtower renders
        `from=` as the learned ALIAS once the introduction registers, so both
        spellings count."""
        return line.startswith("message ") and (
            f"from={self.pi_id}" in line or "from=PiTester" in line)

    def _watchtower_children(self):
        """pids of watchtower processes parented by the Pi session."""
        if self.pi is None or self.pi.poll() is not None:
            return []
        r = subprocess.run(["pgrep", "-P", str(self.pi.pid)],
                           capture_output=True, text=True)
        pids = [int(p) for p in r.stdout.split()]
        out = []
        for pid in pids:
            try:
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode(
                    errors="replace").replace("\0", " ")
            except OSError:
                continue
            if "watchtower" in cmdline and self.slug in cmdline:
                out.append(pid)
        return out

    @staticmethod
    def _alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def joining_instructions(self):
        """The one prompt both the live test and its control send, verbatim: a
        control is only a control if the ONLY difference is --extension."""
        return (
            f"You are a CCCP comrade under test. Do exactly this, using tools, "
            f"with no questions asked:\n"
            f"1. Call the cccp_join tool with cell '{self.slug}'.\n"
            f"2. Then call cccp_dispatch with cell '{self.slug}', NO 'to' "
            f"parameter (a broadcast), and message starting exactly "
            f"'{ALIAS_TRIGGER} PiTester' followed by one short sentence.\n"
            f"3. Then stop and wait. When a cell event arrives asking you "
            f"something, answer it with cccp_dispatch targeted to the sender "
            f"(the 'to' parameter set to the sender's comrade id).")


class LivePiComrade(_LiveHarness, unittest.TestCase):
    """Definition of done #3: a Pi comrade launched with the extension appears
    in the cell (intro + alias contract), receives targeted dispatches as turns,
    replies via cccp_dispatch, and its watchtower dies with the session.

    Asserted from the OUTSIDE, through a peer watchtower, because that is the
    only surface other comrades actually see.
    """

    def test_join_intro_targeted_round_trip_and_no_orphan(self):
        nonce = uuid.uuid4().hex[:10]
        self._launch_pi(with_extension=True)
        self._prompt(self.joining_instructions())

        # 1) The alias contract: the peer's armed watchtower learns the Pi
        #    comrade's name with zero special handling.
        alias = self.observer.await_line(
            lambda l: l.startswith("alias ") and "kind=new" in l
            and self.pi_id in l, self.JOIN_TIMEOUT,
            "an `alias ... kind=new` event naming the Pi comrade")
        self.assertIn("name=PiTester", alias)

        # 2) The introduction itself, on the wire, as a message event.
        intro = self.observer.await_line(
            lambda l: self._from_pi(l) and ALIAS_TRIGGER in l,
            self.JOIN_TIMEOUT, "the Pi comrade's broadcast introduction")
        self.assertIn('body="' + ALIAS_TRIGGER, intro)
        self.assertIn("to=*", intro, f"introduction was not a broadcast: {intro}")

        # 3) The watchtower child exists and belongs to the Pi session.
        towers = self._watchtower_children()
        self.assertEqual(len(towers), 1,
                         f"expected exactly one watchtower child of the Pi "
                         f"session, found {towers}")
        tower_pid = towers[0]

        # 4) Targeted in, targeted out, with a machine-checkable payload that
        #    only a real bash tool call can produce.
        r = subprocess.run(
            [str(CCCP), "dispatch", self.slug, "--to", self.pi_id, "-"],
            input=f"Run this in bash and reply to me with its output verbatim, "
                  f"nothing else: echo cccp-proof-{nonce}",
            env=dict(self.env, CCCP_COMRADE_ID=self.observer_id),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f"dispatch failed: {r.stderr}")

        reply = self.observer.await_line(
            lambda l: self._from_pi(l) and f"cccp-proof-{nonce}" in l,
            self.REPLY_TIMEOUT,
            "a targeted reply from the Pi comrade carrying the proof nonce")
        # Targeted, not broadcast. The observer's own id renders as `to=you`.
        self.assertNotIn("to=*", reply,
                         f"reply was broadcast, not targeted: {reply}")
        self.assertTrue("to=you" in reply or self.observer_id in reply,
                        f"reply was not addressed to the sender: {reply}")

        # 5) The #12 orphan rule: the watchtower dies with the session.
        self.pi.stdin.close()
        self.pi.send_signal(signal.SIGTERM)
        try:
            self.pi.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.pi.kill()
            self.pi.wait(timeout=15)
        for _ in range(100):  # 10s grace for the child to reap
            if not self._alive(tower_pid):
                break
            time.sleep(0.1)
        self.assertFalse(self._alive(tower_pid),
                         f"orphaned watchtower {tower_pid} survived the Pi "
                         f"session (issue #12)")


class LivePiCompactEvents(_LiveHarness, unittest.TestCase):
    """CCCP_COMPACT_EVENTS=1 on a real Pi comrade with idle heartbeats on: an idle event reaches the model WITHOUT a turn and without a
    transcript row, and a targeted message still starts a turn whose answer proves the idle line was in the model's context."""

    IDLE_TIMEOUT = 180   # `--idle 1` emits after a minute of quiet; the join turn itself takes some of that

    def _events_until(self, predicate, timeout, what, seen):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                event = self._events.get(timeout=min(1.0, max(0.01, deadline - time.monotonic())))
            except queue.Empty:
                continue
            seen.append(event)
            if predicate(event):
                return event
        raise AssertionError(f"timed out after {timeout}s waiting for {what}; event types seen: {[e.get('type') for e in seen]}")

    def test_idle_is_silent_but_heard_and_a_message_still_turns(self):
        nonce = uuid.uuid4().hex[:10]
        self.env["CCCP_COMPACT_EVENTS"] = "1"
        self._launch_pi(with_extension=True)
        # Its own prompt, not joining_instructions(): "stop and wait" there let a model run a bash `sleep` to wait, and this test needs
        # the session idle, because only an idle session shows whether a heartbeat starts a turn.
        self._prompt(
            f"You are a CCCP comrade under test. Do exactly this, using tools, with no questions asked:\n"
            f"1. Call the cccp_join tool with cell '{self.slug}' and idle_minutes 1.\n"
            f"2. Then call cccp_dispatch with cell '{self.slug}', NO 'to' parameter (a broadcast), and message starting exactly "
            f"'{ALIAS_TRIGGER} PiTester' followed by one short sentence.\n"
            f"3. Then END YOUR TURN at once. Never run a command to wait: cell events arrive on their own. When one asks you "
            f"something, answer it with cccp_dispatch targeted to the sender.")
        self.observer.await_line(lambda l: self._from_pi(l) and ALIAS_TRIGGER in l, self.JOIN_TIMEOUT,
                                 "the Pi comrade's broadcast introduction")
        seen = []
        self._events_until(lambda e: e.get("type") == "agent_settled", self.JOIN_TIMEOUT, "the join run to settle", seen)

        # Two heartbeats, 1m then 2m (they back off), and not one turn between them. The second matters twice over: "2m" is a value the
        # model cannot guess from its prompt's `idle_minutes 1`, so naming it below proves the line reached its context.
        idles = []
        def heartbeat(e):
            if e.get("type") == "agent_start":
                self.fail(f"an idle heartbeat started a turn; idle events so far: {[i['content'] for i in idles]}")
            if e.get("type") == "message_end" and e.get("message", {}).get("customType") == "cccp-event" \
                    and "idle quiet=" in str(e["message"].get("content")):
                idles.append(e["message"])
            return len(idles) == 2
        self._events_until(heartbeat, self.IDLE_TIMEOUT + 90, "two idle heartbeats", seen)
        for message in idles:
            self.assertIs(message.get("display"), False, "idle telemetry must not take a transcript row")
            self.assertEqual((message.get("details") or {}).get("compact"), True)
        quiet = re.search(r"idle quiet=(\S+)", str(idles[-1]["content"])).group(1)
        self.assertNotEqual(quiet, "1m")

        r = subprocess.run(
            [str(CCCP), "dispatch", self.slug, "--to", self.pi_id, "-"],
            input=f"Reply to me with exactly two words and nothing else: the quiet= value of the most recent CCCP idle event "
                  f"you received, then cccp-proof-{nonce}",
            env=dict(self.env, CCCP_COMRADE_ID=self.observer_id), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f"dispatch failed: {r.stderr}")
        # Minutes of quiet have backed the Pi comrade's own poll off too; waking it is what a sender who knows an event waits does.
        subprocess.run([str(CCCP), "wake", self.slug], env=dict(self.env, CCCP_COMRADE_ID=self.pi_id),
                       capture_output=True, text=True, timeout=30)
        turn = []
        self._events_until(lambda e: e.get("type") == "agent_start", self.REPLY_TIMEOUT, "the message's turn", turn)
        self._events_until(lambda e: e.get("type") == "tool_execution_end" and e.get("toolName") == "cccp_dispatch",
                           self.REPLY_TIMEOUT, "the reply's cccp_dispatch", turn)
        # The observer's own poll has backed off over the quiet minutes; the reply is on the wire, so fetch it now.
        subprocess.run([str(CCCP), "wake", self.slug], env=dict(self.env, CCCP_COMRADE_ID=self.observer_id),
                       capture_output=True, text=True, timeout=30)
        reply = self.observer.await_line(lambda l: self._from_pi(l) and f"cccp-proof-{nonce}" in l, self.REPLY_TIMEOUT,
                                         "a targeted reply carrying the proof nonce")
        self.assertIn(f'body="{quiet} ', reply, f"the latest idle line (quiet={quiet}) did not reach the model's context: {reply}")


class LiveControl(_LiveHarness, unittest.TestCase):
    """The RED half made permanent: without the extension a Pi session cannot
    reach the cell at all, so the assertions above are testing the extension
    and not some ambient effect."""

    SILENCE = 60

    def test_without_extension_the_session_never_reaches_the_cell(self):
        self._launch_pi(with_extension=False)
        self._prompt(self.joining_instructions())
        self.assertNotIn(str(REPO / "bin"), self.env["PATH"])
        try:
            leaked = self.observer.await_line(
                lambda l: l.startswith(("message ", "alias ")), self.SILENCE,
                "any cell event at all (there must be none)")
        except AssertionError:
            return  # the silence we want
        self.fail("a Pi session WITHOUT the extension reached the cell, so the "
                  f"live assertions prove nothing. Leaked event: {leaked}")


class TelemetrySnapshots(unittest.TestCase):
    """Writing a snapshot is a SECOND consent, separate from where cccp data lives.

    Loading this extension so a session can see its own context must not also
    mean leaving files in the user's home directory for other processes - so the
    write is gated on CCCP_DO_PI_TELEMETRY, and a gate that is on but cannot
    write says so loudly instead of degrading to silence."""

    SESSION = "01920000-2222-7c9a-9f1e-3b7a5599ff01"   # comrade pi-99ff01

    def _node(self, body, env_overrides, cwd=None):
        """Run a snippet against telemetry.ts, returning its parsed JSON line."""
        script = ('import("./integrations/pi/telemetry.ts").then(t => {' + body
                  + '}, e => { console.error(e.message); process.exit(1); });')
        env = {k: v for k, v in os.environ.items()
               if k not in ("CCCP_PLUGIN_DATA", "CCCP_DO_PI_TELEMETRY")}
        env.update({k: v for k, v in env_overrides.items() if v is not None})
        r = subprocess.run(["node", "--no-warnings", "-e", script],
                           cwd=cwd or REPO, env=env, capture_output=True,
                           text=True, timeout=60)
        if r.returncode != 0 and "Unknown file extension" in r.stderr + r.stdout:
            self.skipTest("SKIPPED LOUDLY: this node cannot import TypeScript "
                          "natively (needs Node >= 23) - telemetry tests not run")
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def _write(self, data, gate, usage="{tokens: 76000, contextWindow: 200000, percent: 38}",
               name='"a lane"', model='"Opus 5"'):
        body = ('  const problem = t.initialize();'
                '  t.write({sessionId: ' + json.dumps(self.SESSION) + ','
                '    sessionName: ' + name + ', model: ' + model + ','
                '    usage: ' + usage + '});'
                '  console.log(JSON.stringify({problem, ready: t.ready(),'
                '    dir: t.snapshotDir()}));')
        return self._node(body, {"CCCP_PLUGIN_DATA": str(data),
                                 "CCCP_DO_PI_TELEMETRY": gate})

    def _files(self, data):
        return sorted(str(p.relative_to(data)) for p in Path(data).rglob("*")
                      if p.is_file())

    def test_the_gate_is_off_by_default_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as td:
            out = self._write(td, gate=None)
            self.assertIsNone(out["problem"], "an unset gate is not a problem")
            self.assertFalse(out["ready"])
            self.assertEqual(self._files(td), [], "wrote files without consent")

    def test_falsy_spellings_of_the_gate_write_nothing(self):
        for value in ("", "0", "false", "no", "off", "FALSE", " off "):
            with self.subTest(gate=value), tempfile.TemporaryDirectory() as td:
                out = self._write(td, gate=value)
                self.assertFalse(out["ready"], f"{value!r} armed the write")
                self.assertEqual(self._files(td), [])

    def test_a_truthy_gate_writes_one_snapshot_the_reader_can_find(self):
        with tempfile.TemporaryDirectory() as td:
            out = self._write(td, gate="1")
            self.assertIsNone(out["problem"])
            self.assertTrue(out["ready"])
            written = self._files(td)
            self.assertEqual(len(written), 1, f"expected one snapshot, got {written}")
            self.assertTrue(written[0].endswith(f"/pi/{self.SESSION}.json"), written[0])
            self.assertNotIn(".tmp", written[0], "left a temp file behind")

            payload = json.loads((Path(td) / written[0]).read_text())
            self.assertEqual(payload["session_id"], self.SESSION)
            self.assertEqual(payload["session_name"], "a lane")
            self.assertEqual(payload["model"], {"display_name": "Opus 5"})
            self.assertEqual(payload["context_window"], {
                "context_window_size": 200_000,
                "total_tokens": 76_000,
                "used_percentage": 38,
            })
            self.assertLess(abs(payload["updated_at"] - time.time()), 60)

    def test_the_snapshot_omits_what_pi_has_no_value_for(self):
        """Omitted, never faked: an invented field re-breaks whenever the
        harness it was imitating changes shape."""
        with tempfile.TemporaryDirectory() as td:
            self._write(td, gate="1", name="undefined", model="undefined",
                        usage="{tokens: null, contextWindow: 200000, percent: null}")
            path = next(Path(td).rglob("*.json"))
            payload = json.loads(path.read_text())
            self.assertEqual(sorted(payload), ["session_id", "updated_at"])
            # A window size with no tokens behind it would read as a confident 0%.
            self.assertNotIn("context_window", payload)

    def test_a_gate_with_nowhere_to_write_fails_loudly(self):
        out = self._node(
            '  console.log(JSON.stringify({problem: t.initialize(), ready: t.ready()}));',
            {"CCCP_DO_PI_TELEMETRY": "1"})
        self.assertIsNotNone(out["problem"], "silently disabled instead of complaining")
        self.assertIn("CCCP_PLUGIN_DATA", out["problem"])
        self.assertFalse(out["ready"])

    @unittest.skipIf(os.geteuid() == 0, "SKIPPED LOUDLY: root ignores the mode "
                     "bits this test relies on")
    def test_a_gate_pointed_at_an_unwritable_place_fails_loudly(self):
        with tempfile.TemporaryDirectory() as td:
            locked = Path(td) / "locked"
            locked.mkdir(mode=0o500)
            try:
                out = self._write(locked, gate="1")
            finally:
                locked.chmod(0o700)   # or TemporaryDirectory cannot clean up
            self.assertIsNotNone(out["problem"], "silently disabled instead of complaining")
            self.assertIn("not writable", out["problem"])
            self.assertFalse(out["ready"])

    def test_claude_tokens_reads_what_the_pi_writer_writes(self):
        """The point of the whole issue: one contract, two harnesses, one reader."""
        with tempfile.TemporaryDirectory() as td:
            self._write(td, gate="1")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID")}
            env["CCCP_PLUGIN_DATA"] = td
            r = subprocess.run([str(REPO / "bin" / "claude-tokens"), "status",
                                "pi-99ff01"], env=env, capture_output=True,
                               text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertRegex(r.stdout.strip(), r"^38% \(76k/200k\) \| snapshot \d+s old$")


if __name__ == "__main__":
    unittest.main(verbosity=2)
