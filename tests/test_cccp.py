#!/usr/bin/env python3
"""Unit tests for cccp's preview/continuation split (stdlib only).

Run: python3 tests/test_cccp.py   (or: -m unittest -v)

Covers the invariants that would silently corrupt a read if they drift: the
watchtower preview and the `read` continuation must split the body at the SAME
byte, the truncated event must fit the Monitor envelope, and escapes must never
be split. cccp is an executable script (no .py), so load it by path.
"""
import argparse
import contextlib
import glob
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock


def _find_cccp():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, os.pardir, "bin", "cccp")


# cccp is an extensionless executable script; load it by path via an explicit
# source loader (spec_from_file_location can't infer a loader without a suffix).
_loader = SourceFileLoader("cccp_mod", _find_cccp())
_spec = importlib.util.spec_from_loader("cccp_mod", _loader)
cccp = importlib.util.module_from_spec(_spec)
_loader.exec_module(cccp)


def msg(body, frm="alice@hostA:aaaaaa", ts="2026-06-11T17:00:00.000000Z", to=None):
    if to is None:
        to = ["alice@hostA:bbbbbb"]
    return {"type": "message", "from": frm, "ts": ts, "to": to, "body": body}


class PreviewSplit(unittest.TestCase):
    def test_split_is_byte_exact_and_escape_safe(self):
        body = 'line one with "quotes"\nline two\twith tabs\n' + "x" * 600
        budget = cccp.preview_budget("alice@hostA:aaaaaa", "2026-06-11T17:00:00Z",
                                     "alice@hostA:bbbbbb", len(body))
        inner, n = cccp.preview_split(body, budget)
        # inner is a valid JSON string-inner that decodes to exactly body[:n]
        self.assertEqual(json.loads(f'"{inner}"'), body[:n])
        # the preview never overflows the budget
        self.assertLessEqual(len(inner), budget)

    def test_short_body_renders_full_no_truncation(self):
        d = msg("just a short note")
        line = cccp.render_message_event(d)
        self.assertIn("body=", line)
        self.assertNotIn("truncated=true", line)
        self.assertLessEqual(len(line), cccp.TRUNCATE_THRESHOLD)


class TruncatedEvent(unittest.TestCase):
    def setUp(self):
        self.body = "DECISION: " + "alpha bravo charlie delta " * 60  # ~1500 chars
        self.d = msg(self.body)
        self.line = cccp.render_message_event(self.d, budget=0)   # the one-line fallback: no burst budget left (#68)

    def test_truncated_line_fits_monitor_envelope(self):
        self.assertIn("truncated=true", self.line)
        self.assertLessEqual(len(self.line), cccp.TRUNCATE_THRESHOLD)

    def test_preview_fills_available_budget(self):
        preview = self.line.split('preview="', 1)[1].rsplit('"', 1)[0]
        self.assertGreater(len(preview), 150)


class HugeHeader(unittest.TestCase):
    """Edge cases when the to-list is so long the header dominates the line."""

    def test_truncated_line_fits_with_large_to(self):
        """Many recipients still produce a line within the threshold."""
        body = "important " * 80
        to_list = [f"comrade{i}@host{i}:{'a' * 6}" for i in range(12)]
        d = msg(body, to=to_list)
        for line in cccp.render_message_event(d).split("\n"):
            self.assertLessEqual(len(line), cccp.TRUNCATE_THRESHOLD)

    def test_short_body_huge_header_prefers_full_form(self):
        """When truncation syntax costs more bytes than the full body, use full."""
        body = "hi"
        to_list = [f"comrade{i}@host{i}:{'a' * 6}" for i in range(14)]
        d = msg(body, to=to_list)
        line = cccp.render_message_event(d)
        self.assertIn("body=", line)
        self.assertNotIn("truncated=true", line)
        self.assertLessEqual(len(line), cccp.TRUNCATE_THRESHOLD)


class Overflow(unittest.TestCase):
    """When even the header exceeds the threshold, the overflow form kicks in."""

    def _overflow_msg(self, n_recipients=30, body="hello world"):
        to_list = [f"comrade{i}@host{i}:{'a' * 6}" for i in range(n_recipients)]
        return msg(body, to=to_list)

    def test_overflow_always_fits_threshold(self):
        d = self._overflow_msg(n_recipients=50, body="x" * 1000)
        line = cccp.render_message_event(d)
        self.assertLessEqual(len(line), cccp.TRUNCATE_THRESHOLD)

    def test_overflow_has_marker(self):
        d = self._overflow_msg()
        line = cccp.render_message_event(d)
        self.assertIn("overflow=true", line)

    def test_overflow_has_recipient_count(self):
        d = self._overflow_msg(n_recipients=30)
        line = cccp.render_message_event(d)
        self.assertIn("recipients=30", line)

    def test_overflow_preserves_from_and_ts(self):
        d = self._overflow_msg()
        line = cccp.render_message_event(d)
        self.assertIn(f"from={d['from']}", line)
        self.assertIn(f"ts={d['ts']}", line)

    def test_overflow_has_chars(self):
        d = self._overflow_msg(body="x" * 200)
        line = cccp.render_message_event(d)
        self.assertIn("chars=200", line)

    def test_overflow_read_returns_full_body(self):
        """message_read_output on an overflow message returns the full body."""
        d = self._overflow_msg(body="the full text here")
        out = cccp.message_read_output(d, full=False)
        self.assertEqual(out, "the full text here")

    def test_guarantee_no_message_ever_exceeds_threshold(self):
        """Sweep across a range of recipient counts and body sizes. Every
        rendered message line must fit within TRUNCATE_THRESHOLD."""
        for n_recip in (1, 5, 10, 20, 50, 100):
            for body_len in (0, 2, 100, 500, 2000):
                to_list = [f"c{i}@h{i}:{'a'*6}" for i in range(n_recip)]
                d = msg("x" * body_len, to=to_list)
                for line in cccp.render_message_event(d).split("\n"):   # every line of a burst (#68)
                    self.assertLessEqual(
                        len(line), cccp.TRUNCATE_THRESHOLD,
                        f"recipients={n_recip} body={body_len} len={len(line)}")

    def test_guarantee_no_filesystem_event_ever_exceeds_threshold(self):
        """Sweep across recipient counts and path lengths. Every rendered
        filesystem line must fit within TRUNCATE_THRESHOLD."""
        for n_recip in (1, 10, 50):
            for path_len in (20, 200, 600):
                to_list = [f"c{i}@h{i}:{'a'*6}" for i in range(n_recip)]
                d = {"type": "filesystem", "from": "alice@boxA:abc123",
                     "op": "publish", "path": "x" * path_len,
                     "size": 1234, "to": to_list}
                line = cccp.render_filesystem_event(d)
                self.assertLessEqual(
                    len(line), cccp.TRUNCATE_THRESHOLD,
                    f"recipients={n_recip} path={path_len} len={len(line)}")


class MessageBursts(unittest.TestCase):
    """#68: a body too long for one line arrives whole, as one burst of lines the Monitor delivers as one notification, when the
    burst fits what is left of the poll's BURST_BUDGET; otherwise it falls back to the one-line preview plus `cccp read --ts`."""

    BODIES = {
        "ascii": "DECISION: " + "alpha bravo charlie delta " * 60,
        "escapes": ('line "one"\nline\ttwo \\ back\\slash ' * 40),
        "emoji": "status 😀 ok 🚀 go " * 35,
        "zwj": "family 👨‍👩‍👧‍👦 and 🏳️‍🌈 here " * 15,
        "flags": "🇯🇵🇺🇸🇫🇷 " * 20,
        "cjk": "決定事項は次のとおりです。" * 20,
        "unbroken": "x" * 2000,
    }

    @staticmethod
    def _units(line):
        return len(line.encode("utf-16-le")) // 2

    @staticmethod
    def _body(line):
        return json.loads(re.search(r' body=(".*")$', line).group(1))

    def test_every_burst_rejoins_to_the_exact_body(self):
        for name, body in self.BODIES.items():
            with self.subTest(name):
                lines = cccp.render_message_event(msg(body)).split("\n")
                self.assertGreater(len(lines), 1, "fits the burst budget, so it must arrive as a burst")
                self.assertRegex(lines[0], rf"^message from=\S+ ts=\S+ to=\S+ chars={len(body)} parts={len(lines)} body=")
                for i, line in enumerate(lines[1:], 2):
                    self.assertTrue(line.startswith(f"part {i}/{len(lines)} ts={msg(body)['ts']} body="), line[:60])
                self.assertEqual("".join(self._body(line) for line in lines), body)

    def test_no_line_exceeds_the_threshold_in_utf16_units(self):
        for name, body in self.BODIES.items():
            with self.subTest(name):
                out = cccp.render_message_event(msg(body))
                self.assertTrue(out.isascii(), "ensure_ascii keeps chars equal to the Monitor's UTF-16 units")
                self.assertLessEqual(max(self._units(line) for line in out.split("\n")), cccp.TRUNCATE_THRESHOLD)
                self.assertLessEqual(sum(self._units(line) + 1 for line in out.split("\n")), cccp.BURST_BUDGET)

    def test_parts_prefer_to_end_at_whitespace(self):
        lines = cccp.render_message_event(msg(self.BODIES["ascii"])).split("\n")
        self.assertTrue(all(self._body(line).endswith(" ") for line in lines[:-1]))

    def test_a_short_body_keeps_its_single_line_shape(self):
        d = msg("just a short note")
        self.assertEqual(cccp.render_message_event(d), f"message from={d['from']} ts={d['ts']} to={d['to'][0]} body=\"just a short note\"")

    def test_a_body_over_the_budget_falls_back_to_the_preview(self):
        out = cccp.render_message_event(msg("word " * 1000))
        self.assertNotIn("\n", out)
        self.assertIn("truncated=true", out)
        self.assertEqual(out, cccp.preview_layout(msg("word " * 1000))[0])

    def test_read_ts_continues_from_the_preview_cut_either_way(self):
        d = msg(self.BODIES["ascii"])
        line, n = cccp.preview_layout(d)
        self.assertEqual(cccp.message_read_output(d), f"[…from char {n}]\n{d['body'][n:]}")
        self.assertEqual(cccp.message_read_output(d, full=True), d["body"])

    def test_emit_event_writes_a_burst_at_once_and_caps_each_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertTrue(cccp.emit_event("short\n" + "y" * 600, lambda m: None))
        first, second = out.getvalue().rstrip("\n").split("\n")
        self.assertEqual(first, "short")
        self.assertEqual(len(second), cccp.TRUNCATE_THRESHOLD)
        self.assertTrue(second.endswith(" overflow=true"))


class PollBurstBudget(unittest.TestCase):
    """#68: everything one poll prints lands in one Monitor notification, so the poll's messages share BURST_BUDGET. A second
    long message that no longer fits takes the one-line preview instead of pushing the notification past the Monitor's cut."""

    ME = "me@h:cc-aaaaaa"
    A = "a@h:cc-111111"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data, CCCP_COMRADE_ID=self.ME)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.client = cccp.make_backend(cccp.resolve_config())

    def test_two_long_messages_in_one_poll_share_the_budget(self):
        wt = cccp.Watchtower(self.client, "", "demo", self.ME, 0)
        wt.initial_scan()
        out = []
        wt._emit = out.append
        for i, word in enumerate(("first", "second")):
            rec = {"type": "message", "from": self.A, "ts": cccp.now_iso(), "to": [self.ME], "body": f"{word} " * 300}
            self.client.append_block(cccp.gazette_path("", "demo", self.A), (json.dumps(rec) + "\n").encode())
        wt._poll_once()
        self.assertEqual(len(out), 2)
        self.assertIn("parts=", out[0], "the first long message fits, and arrives whole")
        self.assertIn("truncated=true", out[1], "the second would push the poll past the budget, so it falls back")
        self.assertLessEqual(sum(len(line) + 1 for event in out for line in event.split("\n")), cccp.BURST_BUDGET)


class Continuation(unittest.TestCase):
    def setUp(self):
        self.body = "RULING: " + "one two three four five six seven " * 50
        self.d = msg(self.body)

    def test_continuation_plus_preview_reconstructs_body(self):
        budget = cccp.preview_budget(self.d["from"], self.d["ts"],
                                     "alice@hostA:bbbbbb", len(self.body))
        _, n = cccp.preview_split(self.body, budget)
        out = cccp.message_read_output(self.d, full=False)
        marker, _, remainder = out.partition("\n")
        self.assertTrue(marker.startswith("[…from char"))
        self.assertEqual(remainder, self.body[n:])
        self.assertEqual(self.body[:n] + remainder, self.body)  # nothing lost/dup

    def test_full_returns_whole_body(self):
        self.assertEqual(cccp.message_read_output(self.d, full=True), self.body)

    def test_untruncated_message_has_no_marker(self):
        short = msg("short enough to arrive whole")
        out = cccp.message_read_output(short, full=False)
        self.assertEqual(out, "short enough to arrive whole")
        self.assertNotIn("…from char", out)


class ComradeId(unittest.TestCase):
    """Identity is a pure local function - no network, no cell, no claim."""

    def test_env_override_wins(self):
        with mock.patch.dict(os.environ, {"CCCP_COMRADE_ID": "custom@id:xyz"}):
            self.assertEqual(cccp.comrade_id(), "custom@id:xyz")

    def test_format_is_user_at_host_colon_cc_six_hex(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "abcdef1234567890"}):
            os.environ.pop("CCCP_COMRADE_ID", None)   # ensure override is off
            cid = cccp.comrade_id()
        self.assertRegex(cid, r"^[^@]+@[^:]+:cc-abcdef$")


class SkillRender(unittest.TestCase):
    """render_skill_body must resolve every @@token@@ and touch nothing else - its
    output is spliced verbatim into Claude's view and is NOT re-rendered, so a
    leftover token would reach the reader literally. The cell slug is deliberately
    a literal <slug> placeholder the reader fills from its args, NOT a token."""

    TEMPLATE = (
        "run: cccp watchtower <slug>\n"
        "You are `@@COMRADE_ID@@`.\n"
        "still you: `@@COMRADE_ID@@`\n"
        "shell note: `$vars` and `{\"json\": 1}` stay literal; email a@b unchanged\n"
    )

    def _render(self):
        return cccp.render_skill_body(self.TEMPLATE, {"COMRADE_ID": "alice@hostA:aaaaaa"})

    def test_all_tokens_resolved(self):
        self.assertNotIn("@@", self._render())  # no token delimiter survives

    def test_values_substituted(self):
        self.assertIn("You are `alice@hostA:aaaaaa`.", self._render())

    def test_bare_cccp_command_untouched(self):
        """`cccp` is a bare $PATH command now, not a token - it passes through
        verbatim with no path injected."""
        self.assertIn("run: cccp watchtower <slug>", self._render())

    def test_non_token_content_untouched(self):
        """Shell `$vars`, JSON braces, bare single-@ emails, and the <slug>
        placeholder must all pass through unchanged - only @@...@@ is a token."""
        out = self._render()
        self.assertIn('`$vars` and `{"json": 1}` stay literal', out)
        self.assertIn("email a@b unchanged", out)
        self.assertIn("<slug>", out)

    def test_repeated_token_all_occurrences(self):
        """@@COMRADE_ID@@ appears 2x in the template; every one is replaced."""
        self.assertEqual(self._render().count("alice@hostA:aaaaaa"), 2)

    def test_multiple_tokens_from_dict(self):
        """Every token in the subs dict is substituted (COMRADE_ID and BACKEND)."""
        out = cccp.render_skill_body(
            "id=@@COMRADE_ID@@ backend=@@BACKEND@@",
            {"COMRADE_ID": "u@h:aaa", "BACKEND": "local-fs is active"})
        self.assertEqual(out, "id=u@h:aaa backend=local-fs is active")


class SkillTemplateFile(unittest.TestCase):
    """The shipped cccp skill template must render with no leftover tokens and must
    not smuggle in a substitution Claude would choke on (it is not re-rendered)."""

    def _template(self):
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, os.pardir, "skills", "chat", "body.template.md")
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_ships_and_renders_clean(self):
        rendered = cccp.render_skill_body(
            self._template(),
            {"COMRADE_ID": "bob@hostB:1a2b3c", "BACKEND": "backend info"})
        self.assertNotIn("@@", rendered)                     # no unresolved token
        self.assertNotIn("${CLAUDE_PLUGIN_ROOT}", rendered)  # no path token in body
        self.assertNotIn("$ARGUMENTS", rendered)             # args come from SKILL.md
        self.assertIn("bob@hostB:1a2b3c", rendered)
        self.assertIn("backend info", rendered)              # @@BACKEND@@ substituted
        self.assertIn("cccp join <slug>", rendered)          # bare command, no path
        self.assertIn("<slug>", rendered)                    # slug stays a placeholder

    def test_template_declares_backend_token(self):
        """The shipped chat template carries the @@BACKEND@@ variable that
        compose_skill fills with the live backend-status section body."""
        self.assertIn("@@BACKEND@@", self._template())


class SkillHeadings(unittest.TestCase):
    """Skill headings are addressable, so they are closer to code than to prose.

    Developer docs cite a section instead of copying it - the duplication is what let the
    send-keys guidance drift into contradicting itself - and the citation is an awk pattern
    anchored on the heading text. That makes two properties load-bearing across every skill
    body, not just the ones cited today."""

    def _bodies(self):
        here = os.path.dirname(os.path.abspath(__file__))
        pattern = os.path.join(here, os.pardir, "skills", "*", "body.template.md")
        paths = sorted(glob.glob(pattern))
        self.assertTrue(paths, "no skill bodies found - re-point this test")
        return [(os.path.basename(os.path.dirname(p)), open(p, encoding="utf-8").read()) for p in paths]

    def test_no_apostrophes_in_headings(self):
        """An apostrophe cannot survive a single-quoted awk/sed pattern: the shell dies with
        `unexpected EOF while looking for matching '`. Possessive phrasing is never worth that."""
        for skill, body in self._bodies():
            for heading in re.findall(r"^#+ .*$", body, re.MULTILINE):
                for quote in ("'", "’"):
                    self.assertNotIn(quote, heading,
                                     f"{skill}: heading {heading!r} contains an apostrophe, which breaks "
                                     f"the quoted patterns that cite it - reword it possessive-free")

    def test_headings_are_unique_across_every_skill(self):
        """Skills compose, so a citation must resolve to one section in the stack, not two."""
        seen = {}
        for skill, body in self._bodies():
            for heading in re.findall(r"^#+ .*$", body, re.MULTILINE):
                self.assertNotIn(heading, seen,
                                 f"{skill}: heading {heading!r} already used by {seen.get(heading)!r} - "
                                 f"a citation could not tell them apart")
                seen[heading] = skill


class TmuxSkillSendKeys(unittest.TestCase):
    """Driving a comrade's TUI has two traps, both measured against a live Claude Code TUI,
    and both invisible to whoever falls into them - which is why the skill must keep warning
    about them. Bundling the Enter into the text works for short input and silently stops
    working as the input grows (paste detection eats the trailing Enter, and the message sits
    unsent). And the input line renders an LLM auto-suggestion as ghost text, so a pane read
    back to 'confirm' delivery can show a sentence nobody typed."""

    def _body(self):
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, os.pardir, "skills", "captain-with-tmux", "body.template.md")
        with open(path, encoding="utf-8") as f:
            return f.read()

    def _send_keys_section(self):
        body = self._body()
        start = body.index("## Driving a comrade TUI")
        rest = body.index("\n## ", start + 1)
        return body[start:rest]

    def test_the_prescribed_form_sends_text_alone_first(self):
        section = self._send_keys_section()
        self.assertIn("tmux send-keys -t <Name> 'your text here'\n", section,
                      "the first call must carry the text with NO trailing Enter")
        self.assertNotIn("tmux send-keys -t <Name> 'your text here' Enter\n", section,
                         "bundling the Enter is length-dependent: short input submits, longer "
                         "input trips paste detection and the message never goes")

    def test_the_length_dependence_is_explained_not_just_asserted(self):
        section = self._send_keys_section()
        self.assertIn("paste detection", section,
                      "say WHY bundling fails, or the next reader will 'simplify' it back")

    def test_ghost_text_is_flagged(self):
        section = self._send_keys_section()
        for cue in ("auto-suggest", "ghost text"):
            self.assertIn(cue, section,
                          f"the input line's {cue} makes capture-pane unreliable for confirming delivery")
        self.assertIn("transcript", section, "the reader needs the alternative, not just the warning")


class SkillCompose(unittest.TestCase):
    """compose_skill stacks a skill's templates base-first and appends the shared
    args outro exactly once, with every token resolved."""

    def test_team_is_chat_then_team_then_outro(self):
        with mock.patch.dict(os.environ, {"CCCP_COMRADE_ID": "x@y:zzzzzz"}):
            out = cccp.compose_skill("team")
        self.assertNotIn("@@", out)                     # every token resolved
        i_chat = out.index("# CCCP")                    # chat base
        i_team = out.index("Team norms")                # team layer
        i_args = out.index("Your instructions")         # shared outro
        self.assertLess(i_chat, i_team)                 # base before layer
        self.assertLess(i_team, i_args)                 # outro last
        self.assertEqual(out.count("## Your instructions"), 1)  # outro exactly once

    def test_chat_is_chat_plus_outro_only(self):
        with mock.patch.dict(os.environ, {"CCCP_COMRADE_ID": "x@y:zzzzzz"}):
            out = cccp.compose_skill("chat")
        self.assertIn("# CCCP", out)
        self.assertNotIn("Team norms", out)             # no team layer for plain chat
        self.assertIn("## Your instructions", out)      # outro still appended

    def test_captain_is_three_layer_stack(self):
        """captain = [chat, team, captain] - transitive composition, base-first,
        outro still exactly once."""
        with mock.patch.dict(os.environ, {"CCCP_COMRADE_ID": "x@y:zzzzzz"}):
            out = cccp.compose_skill("captain")
        self.assertNotIn("@@", out)
        i_chat = out.index("# CCCP")
        i_team = out.index("Team norms")
        i_fore = out.index("owning cell coordination")
        i_args = out.index("Your instructions")
        self.assertTrue(i_chat < i_team < i_fore < i_args)   # base → L1 → L2 → outro
        self.assertEqual(out.count("## Your instructions"), 1)

    def test_unknown_skill_exits(self):
        with self.assertRaises(SystemExit):
            cccp.compose_skill("nope")

    def test_chat_renders_backend_section(self):
        """The chat base's 'CCCP Data Backend' section is present with @@BACKEND@@
        resolved to the live status (both healthy and not-ready forms name
        `cccp backend`), and the outro is still rendered as the implied last part."""
        with tempfile.TemporaryDirectory() as d, \
                _isolated_env(d, CCCP_COMRADE_ID="x@y:zzzzzz"):
            out = cccp.compose_skill("chat")
        self.assertIn("## CCCP Data Backend", out)   # header from the template
        self.assertNotIn("@@BACKEND@@", out)          # token resolved
        self.assertNotIn("@@", out)                   # nothing left unresolved
        self.assertIn("cccp backend", out)            # backend body rendered
        self.assertEqual(out.count("## Your instructions"), 1)  # outro still once


class Aliases(unittest.TestCase):
    """Pure alias logic: id/name disambiguation, parsing, learn/classify, render."""

    def test_id_vs_alias(self):
        self.assertTrue(cccp.is_comrade_id("co@fs:abc123"))
        self.assertFalse(cccp.is_comrade_id("Alice"))
        self.assertFalse(cccp.is_comrade_id("also-not-1"))

    def test_parse_alias(self):
        self.assertEqual(cccp.parse_alias("Alias: Captain — hi", "Alias:"), "Captain")
        self.assertEqual(cccp.parse_alias("Alias:   Bob_1 reporting", "Alias:"), "Bob_1")
        self.assertEqual(cccp.parse_alias("Alias: Captain", "Alias:"), "Captain")  # at EOL
        self.assertIsNone(cccp.parse_alias("just a normal message", "Alias:"))
        self.assertIsNone(cccp.parse_alias("Alias: hi", None))       # no trigger -> off
        self.assertIsNone(cccp.parse_alias("Alias: !!!", "Alias:"))  # no token after

    def test_parse_alias_rejects_prose_and_ids(self):
        # Prose intro: "I" is a pronoun, not a name (issue #1 garbage alias).
        self.assertIsNone(cccp.parse_alias("Alias: I am the new Captain", "Alias:"))
        # Id-first intro: the token is a comrade-id prefix, not a name (issue #1).
        self.assertIsNone(cccp.parse_alias("Alias: omni@fs:abc123 here", "Alias:"))
        self.assertIsNone(cccp.parse_alias("Alias: co@fs:abc123 is me", "Alias:"))
        # Two chars is the floor, not collateral damage.
        self.assertEqual(cccp.parse_alias("Alias: Bo — hi", "Alias:"), "Bo")

    def test_learn_new_rename_reassign(self):
        m = {}
        self.assertIn("kind=new", cccp.learn_alias(m, "u@h:aaa", "Alice"))
        self.assertEqual(m, {"u@h:aaa": "Alice"})
        self.assertIsNone(cccp.learn_alias(m, "u@h:aaa", "Alice"))   # no-op

        # rename: same id, new name
        ev = cccp.learn_alias(m, "u@h:aaa", "Ada")
        self.assertIn("kind=rename", ev)
        self.assertIn("was=Alice", ev)
        self.assertEqual(m, {"u@h:aaa": "Ada"})

        # reassign: name taken by a new id (handoff) -> old holder drops it
        ev = cccp.learn_alias(m, "u@h:bbb", "Ada")
        self.assertIn("kind=reassign", ev)
        self.assertIn("was_id=u@h:aaa", ev)
        self.assertEqual(m, {"u@h:bbb": "Ada"})   # one name -> one id

    def test_alias_or_id(self):
        m = {"u@h:bbb": "Bob"}
        self.assertEqual(cccp.alias_or_id(m, "u@h:me", "u@h:me"), "you")
        self.assertEqual(cccp.alias_or_id(m, "u@h:me", "u@h:bbb"), "Bob")
        self.assertEqual(cccp.alias_or_id(m, "u@h:me", "u@h:ccc"), "u@h:ccc")

    def test_resolve_recipient(self):
        m = {"u@h:bbb": "Bob"}
        self.assertEqual(cccp.resolve_recipient(m, "Bob"), ("u@h:bbb", None))
        self.assertEqual(cccp.resolve_recipient(m, "u@h:ccc"), ("u@h:ccc", None))
        self.assertEqual(cccp.resolve_recipient(m, "*"), ("*", None))
        cid, err = cccp.resolve_recipient(m, "Nobody")
        self.assertIsNone(cid)
        self.assertIn("unknown alias", err)

    def test_watchtower_translates_metadata_only(self):
        wt = cccp.Watchtower(None, "p", "demo", "me@h:mmm", 0)
        wt.aliases = {"u@h:bbb": "Bob"}
        d = {"type": "message", "from": "u@h:bbb",
             "ts": "2026-01-01T00:00:00.000000Z",
             "to": ["me@h:mmm", "u@h:ccc"], "body": "u@h:bbb in the body stays"}
        out = cccp.render_message_event(wt._aliased(d))
        self.assertIn("from=Bob", out)          # known id -> alias
        self.assertIn("you", out)               # self -> you
        self.assertIn("u@h:ccc", out)           # unknown -> raw id
        self.assertIn("u@h:bbb in the body stays", out)  # body untouched

    def test_watchtower_aliased_is_noop_with_no_aliases(self):
        wt = cccp.Watchtower(None, "p", "demo", "me@h:mmm", 0)
        d = {"type": "message", "from": "u@h:bbb", "to": ["*"], "body": "hi"}
        self.assertIs(wt._aliased(d), d)        # empty map -> same object, no work


class _Clock:
    """Pins cccp.utc_today, the one clock the day layout reads (#57), for the rest of a test. Set `.day` ('YYYY-MM-DD') to move it."""

    def __init__(self, test, day):
        self.day = day
        patch = mock.patch.object(cccp, "utc_today", lambda: cccp.datetime.strptime(self.day, "%Y-%m-%d").date(), create=True)
        patch.start()
        test.addCleanup(patch.stop)


class _FakeBlobClient:
    """In-memory blob store speaking the watchtower's client interface
    (list/get_range/get_head). Records every fetched path so a test can assert a
    gazette was NOT read."""

    def __init__(self):
        self.blobs = {}     # path -> bytes
        self.lm = {}        # path -> RFC 1123 last_modified (absent -> None)
        self.fetched = []   # paths passed to get_range/get_head

    def append(self, path, record):
        self.blobs[path] = self.blobs.get(path, b"") + \
            (json.dumps(record) + "\n").encode()

    def list(self, prefix):
        return {p: {"size": len(b), "last_modified": self.lm.get(p)}
                for p, b in self.blobs.items() if p.startswith(prefix)}

    def get_range(self, path, offset):
        self.fetched.append(path)
        b = self.blobs.get(path)
        return (404, b"") if b is None else (206, b[offset:])

    def get_head(self, path, nbytes):
        self.fetched.append(path)
        b = self.blobs.get(path)
        return (404, b"") if b is None else (206, b[:nbytes])


class AzureReadFreshness(unittest.TestCase):
    """#30: mutable Azure URLs must not be served from a stale HTTP cache."""

    def test_get_and_head_require_cache_revalidation(self):
        be = cccp.AzureBlobBackend("acct", "cont", "sig=x")
        seen = []

        class Response:
            status = 200
            headers = {}

            @staticmethod
            def read():
                return b""

        def fake_urlopen(req, timeout):
            seen.append((req.method, req.get_header("Cache-control")))
            return Response()

        with mock.patch.object(cccp.urllib.request, "urlopen",
                               side_effect=fake_urlopen):
            be.get("cell/gazettes/u@h:aaa.jsonl")
            be.stat("cell/gazettes/u@h:aaa.jsonl")
            be.put_block("cell/file", b"data")

        self.assertEqual(seen, [("GET", "no-cache"), ("HEAD", "no-cache"),
                                ("PUT", None)])


class AzureUrlEncoding(unittest.TestCase):
    """#43: a blob path with a space must be percent-encoded, or urllib raises InvalidURL before any request is sent."""

    def test_path_is_percent_encoded(self):
        be = cccp.AzureBlobBackend("acct", "cont", "sig=x")
        self.assertEqual(be._url("cell/files/id/My File#1.html"), "https://acct.blob.core.windows.net/cont/cell/files/id/My%20File%231.html?sig=x")

    def test_gazette_path_unchanged(self):
        be = cccp.AzureBlobBackend("acct", "cont", "sig=x")
        self.assertEqual(be._url("cell/gazettes/u@h:aaa.jsonl", "comp=appendblock"), "https://acct.blob.core.windows.net/cont/cell/gazettes/u@h:aaa.jsonl?comp=appendblock&sig=x")

    def test_put_with_space_reaches_urlopen(self):
        be = cccp.AzureBlobBackend("acct", "cont", "sig=x")
        seen = []

        class Response:
            status = 201
            headers = {}

            @staticmethod
            def read():
                return b""

        def fake_urlopen(req, timeout):
            seen.append(req.full_url)
            return Response()

        with mock.patch.object(cccp.urllib.request, "urlopen", side_effect=fake_urlopen):
            self.assertEqual(be.put_block("cell/files/id/My File.html", b"x"), 201)
        self.assertEqual(seen, ["https://acct.blob.core.windows.net/cont/cell/files/id/My%20File.html?sig=x"])


class AzureListPagination(unittest.TestCase):
    """list() must follow NextMarker: Azure caps List Blobs at 5000 results per
    page, and a truncated view silently hides comrades past the marker."""

    PAGE1 = (b'<?xml version="1.0" encoding="utf-8"?>'
             b'<EnumerationResults><Blobs>'
             b'<Blob><Name>cell/a/gazette.jsonl</Name><Properties>'
             b'<Content-Length>10</Content-Length>'
             b'<Last-Modified>Fri, 17 Jul 2026 00:00:00 GMT</Last-Modified>'
             b'</Properties></Blob>'
             b'</Blobs><NextMarker>tok1</NextMarker></EnumerationResults>')
    PAGE2 = (b'<?xml version="1.0" encoding="utf-8"?>'
             b'<EnumerationResults><Blobs>'
             b'<Blob><Name>cell/b/gazette.jsonl</Name><Properties>'
             b'<Content-Length>20</Content-Length>'
             b'<Last-Modified>Fri, 17 Jul 2026 00:00:01 GMT</Last-Modified>'
             b'</Properties></Blob>'
             b'</Blobs><NextMarker /></EnumerationResults>')

    def test_follows_next_marker(self):
        be = cccp.AzureBlobBackend("acct", "cont", "sig=x")
        pages = [self.PAGE1, self.PAGE2]
        queries = []

        def fake_request(method, path, query="", **kw):
            queries.append(query)
            return 200, {}, pages.pop(0)

        be.request = fake_request
        out = be.list("cell/")
        self.assertEqual(
            set(out), {"cell/a/gazette.jsonl", "cell/b/gazette.jsonl"})
        self.assertEqual(out["cell/b/gazette.jsonl"]["size"], 20)
        self.assertEqual(len(queries), 2)
        self.assertNotIn("marker=", queries[0])
        self.assertIn("marker=tok1", queries[1])


class SelfAliasLearning(unittest.TestCase):
    """Issue #1: a watchtower must learn its OWN comrade's intro - the
    declaring comrade appends to its own gazette, so skipping self entirely made
    self-aliases structurally unregistrable (and stale predecessors immortal).
    Own dispatches must still never echo back as events."""

    ME = "co@fs:d1f4b6"
    DEAD = "co@fs:5e84d0"
    OTHER = "bb@fs:b1b1b1"
    SLUG = "demo"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.client = _FakeBlobClient()

    def _gazette(self, comrade):
        return cccp.gazette_path("", self.SLUG, comrade)

    def _intro(self, path, frm, alias, ts):
        self.client.append(path, {"type": "alias", "from": frm, "ts": ts, "alias": alias})
        self.client.append(path, {"type": "message", "from": frm, "ts": ts, "to": ["*"], "body": f"Alias: {alias} — reporting"})

    def _watchtower(self):
        wt = cccp.Watchtower(self.client, "", self.SLUG, self.ME, 0)
        wt.emitted = []
        wt._emit = wt.emitted.append
        return wt

    def test_poll_learns_own_intro(self):
        wt = self._watchtower()
        wt.initial_scan()
        self._intro(self._gazette(self.ME), self.ME, "Captain", "2026-07-17T15:35:00.000000Z")
        wt._poll_once()
        self.assertEqual(wt.aliases.get(self.ME), "Captain")
        self.assertTrue(any(l.startswith("alias name=Captain") for l in wt.emitted))
        # The intro itself must not echo back as a message event.
        self.assertFalse(any(l.startswith("message") for l in wt.emitted))

    def test_poll_own_intro_evicts_dead_predecessor(self):
        cccp.save_aliases(self.SLUG, self.ME, {self.DEAD: "Captain"})
        wt = self._watchtower()
        wt.initial_scan()
        self._intro(self._gazette(self.ME), self.ME, "Captain", "2026-07-17T15:35:00.000000Z")
        wt._poll_once()
        self.assertEqual(wt.aliases, {self.ME: "Captain"})

    def test_seed_learns_own_intro(self):
        # A restarted watchtower re-learns its own alias from backlog
        # instead of only resurrecting the dead predecessor's.
        self._intro(self._gazette(self.DEAD), self.DEAD, "Captain", "2026-07-13T00:00:00.000000Z")
        self._intro(self._gazette(self.ME), self.ME, "Captain", "2026-07-17T15:35:00.000000Z")
        wt = self._watchtower()
        wt.seed_aliases()
        self.assertEqual(wt.aliases, {self.ME: "Captain"})

    def test_poll_still_learns_inbound_intros(self):
        wt = self._watchtower()
        wt.initial_scan()
        self._intro(self._gazette(self.OTHER), self.OTHER, "Buddy", "2026-07-17T15:36:00.000000Z")
        wt._poll_once()
        self.assertEqual(wt.aliases.get(self.OTHER), "Buddy")
        # Inbound broadcasts DO render as message events.
        self.assertTrue(any(l.startswith("message") for l in wt.emitted))


class DispatchBody(unittest.TestCase):
    """`-` reads the body from stdin verbatim; anything else is the literal arg."""

    def test_dash_reads_stdin_verbatim(self):
        piped = "line1 with 'quotes'\n`backticks` and $vars\nline3\n"
        with mock.patch.object(cccp.sys, "stdin", io.StringIO(piped)):
            self.assertEqual(cccp.read_dispatch_body("-"), piped)  # nothing stripped

    def test_plain_arg_passes_through(self):
        self.assertEqual(cccp.read_dispatch_body("just 'text'"), "just 'text'")


@contextlib.contextmanager
def _isolated_env(data_dir, **cccp_vars):
    """Run with a clean CCCP_* environment: only CCCP_PLUGIN_DATA (=data_dir) plus
    explicit overrides, so resolve_config is deterministic regardless of whatever
    the developer's shell exports (e.g. a stray CCCP_DEBUG)."""
    saved = {k: v for k, v in os.environ.items() if k.startswith("CCCP_")}
    for k in list(os.environ):
        if k.startswith("CCCP_"):
            del os.environ[k]
    os.environ["CCCP_PLUGIN_DATA"] = str(data_dir)
    os.environ.update(cccp_vars)
    try:
        yield
    finally:
        for k in list(os.environ):
            if k.startswith("CCCP_"):
                del os.environ[k]
        os.environ.update(saved)


class ConfigResolution(unittest.TestCase):
    """Two sources, self-namespacing: config < backend/<active>/config < process
    env, with local-fs the zero-config default. No .env walk-up."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def _write(self, path, text):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def test_defaults_to_local_fs_with_no_config(self):
        with _isolated_env(self.data):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["BACKEND"], "local-fs")
        self.assertEqual(cfg["PREFIX"], "")          # local-fs uses no prefix
        # ROOT is optional-with-default, so it is always resolved - never missing.
        self.assertEqual(cfg["PARAMS"],
                         {"root": str(Path(self.data, "backend", "local-fs"))})

    def test_local_fs_root_override_reaches_params(self):
        with _isolated_env(self.data, CCCP_LOCAL_FS_ROOT="/tmp/cccp-hub"):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["PARAMS"]["root"], "/tmp/cccp-hub")

    def test_config_file_selects_backend_and_reads_namespaced_params(self):
        self._write(f"{self.data}/config", "CCCP_ACTIVE_BACKEND=azure-blob\n")
        self._write(f"{self.data}/backend/azure-blob/config",
                    "CCCP_AZURE_BLOB_ACCOUNT=acct\nCCCP_AZURE_BLOB_CONTAINER=cont\n"
                    "CCCP_AZURE_BLOB_SAS=sig123\n")
        with _isolated_env(self.data):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["BACKEND"], "azure-blob")
        self.assertEqual(cfg["PARAMS"]["account"], "acct")
        self.assertEqual(cfg["PARAMS"]["container"], "cont")
        self.assertEqual(cfg["PARAMS"]["sas"], "sig123")
        self.assertEqual(cfg["PREFIX"], "__default__")   # azure's prefix default

    def test_env_selects_backend_over_config_file(self):
        self._write(f"{self.data}/config", "CCCP_ACTIVE_BACKEND=azure-blob\n")
        with _isolated_env(self.data, CCCP_ACTIVE_BACKEND="local-fs"):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["BACKEND"], "local-fs")     # env beats the file

    def test_env_overrides_backend_config_param(self):
        self._write(f"{self.data}/config", "CCCP_ACTIVE_BACKEND=azure-blob\n")
        self._write(f"{self.data}/backend/azure-blob/config",
                    "CCCP_AZURE_BLOB_ACCOUNT=file-acct\n"
                    "CCCP_AZURE_BLOB_CONTAINER=cont\nCCCP_AZURE_BLOB_SAS=s\n")
        with _isolated_env(self.data, CCCP_AZURE_BLOB_ACCOUNT="env-acct"):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["PARAMS"]["account"], "env-acct")  # env beats the file

    def test_unknown_backend_exits(self):
        with _isolated_env(self.data, CCCP_ACTIVE_BACKEND="bogus"):
            with self.assertRaises(SystemExit):
                cccp.resolve_config()


class BackendPaths(unittest.TestCase):
    """cell_head/comrade_path tolerate an empty prefix (local-fs) with no leading
    slash or empty segment; backend keys are self-namespacing."""

    def test_cell_head_empty_vs_prefixed(self):
        self.assertEqual(cccp.cell_head("", "demo"), "demo/")
        self.assertEqual(cccp.cell_head("__default__", "demo"), "__default__/demo/")

    def test_gazette_and_published_paths(self):
        self.assertEqual(cccp.gazette_path("__default__", "demo", "u@h:aaa", "2026-10-04"),
                         "__default__/demo/gazettes/2026-10-04/u@h:aaa.jsonl")
        self.assertEqual(cccp.gazettes_head("", "demo"), "demo/gazettes/")
        # The wire path keeps its files/ prefix; the blob key regroups it under
        # the cell-level files/ area, outside the polled gazettes/ prefix.
        self.assertEqual(cccp.published_blob("", "demo", "u@h:aaa", "files/x"),
                         "demo/files/u@h:aaa/x")
        self.assertEqual(cccp.published_blob("p", "demo", "u@h:aaa", "files/a/b"),
                         "p/demo/files/u@h:aaa/a/b")

    def test_backend_key_namespacing(self):
        self.assertEqual(cccp._backend_key("azure-blob", "SAS"), "CCCP_AZURE_BLOB_SAS")
        self.assertEqual(cccp._backend_key("local-fs", "PREFIX"), "CCCP_LOCAL_FS_PREFIX")


class MakeBackend(unittest.TestCase):
    def test_local_fs_builds(self):
        with tempfile.TemporaryDirectory() as d, _isolated_env(d):
            b = cccp.make_backend({"BACKEND": "local-fs", "PARAMS": {}})
        self.assertIsInstance(b, cccp.LocalFilesBackend)

    def test_azure_missing_params_exits_no_downgrade(self):
        with self.assertRaises(SystemExit):
            cccp.make_backend({"BACKEND": "azure-blob", "PARAMS": {}})


class PluginDataDir(unittest.TestCase):
    """$CCCP_PLUGIN_DATA has no default and must never grow one. backend/local-fs/ IS
    the authoritative cell store, so a guessed root silently sends messages to a
    store nobody reads - failure wearing success's face. The name also encodes the
    marketplace the plugin came from, so there is nothing correct to guess."""

    @contextlib.contextmanager
    def _no_plugin_data(self, **extra):
        saved = {k: v for k, v in os.environ.items()
                 if k.startswith("CCCP_") or k == "XDG_STATE_HOME"}
        for k in list(os.environ):
            if k.startswith("CCCP_") or k == "XDG_STATE_HOME":
                del os.environ[k]
        os.environ.update(extra)
        try:
            yield
        finally:
            for k in list(os.environ):
                if k.startswith("CCCP_") or k == "XDG_STATE_HOME":
                    del os.environ[k]
            os.environ.update(saved)

    def test_unset_exits_rather_than_guessing(self):
        with self._no_plugin_data():
            with self.assertRaises(SystemExit) as cm:
                cccp.plugin_data_dir()
        self.assertIn("CCCP_PLUGIN_DATA", str(cm.exception))

    def test_never_falls_back_to_xdg_or_home(self):
        # The old behaviour invented $XDG_STATE_HOME/cccp (or ~/.local/state/cccp).
        # Neither may ever come back: both are roots the plugin does not read.
        with self._no_plugin_data(XDG_STATE_HOME="/tmp/should-never-be-used"):
            with self.assertRaises(SystemExit) as cm:
                cccp.plugin_data_dir()
        msg = str(cm.exception)
        self.assertNotIn("should-never-be-used", msg)
        self.assertNotIn(".local/state", msg)

    def test_error_carries_the_fix(self):
        with self._no_plugin_data():
            with self.assertRaises(SystemExit) as cm:
                cccp.plugin_data_dir()
        msg = str(cm.exception)
        self.assertIn("export CCCP_PLUGIN_DATA", msg)   # how to fix it by hand
        self.assertIn("SessionStart", msg)              # why it is normally set

    def test_skill_header_surfaces_the_error_to_claude(self):
        # @@BACKEND@@ is the only place a chat session would ever see this, so the
        # actionable text must survive into the skill body rather than flatten to a
        # generic line. Rendering must still not raise.
        with self._no_plugin_data():
            block = cccp.backend_status_block()
        self.assertIn("NOT READY", block)
        self.assertIn("CCCP_PLUGIN_DATA", block)

    def test_set_is_used_verbatim(self):
        with self._no_plugin_data(CCCP_PLUGIN_DATA="/tmp/explicit-root"):
            self.assertEqual(cccp.plugin_data_dir(), Path("/tmp/explicit-root"))


class ConfigProvenance(unittest.TestCase):
    """SOURCES records every layer that set a key, low -> high, so `cccp backend` can
    name the winner and flag a shadowed one. It must stay in lockstep with the merge
    that produces the values - the two are built from one ordered layer list."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def _write(self, path, text):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def _azure(self, account="file-acct"):
        self._write(f"{self.data}/config", "CCCP_ACTIVE_BACKEND=azure-blob\n")
        self._write(f"{self.data}/backend/azure-blob/config",
                    f"CCCP_AZURE_BLOB_ACCOUNT={account}\n"
                    "CCCP_AZURE_BLOB_CONTAINER=cont\nCCCP_AZURE_BLOB_SAS=s\n")

    def test_single_layer_reports_that_layer(self):
        self._azure()
        with _isolated_env(self.data):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["SOURCES"]["CCCP_AZURE_BLOB_ACCOUNT"],
                         ["backend/azure-blob/config"])

    def test_env_shadowing_records_both_layers_in_order(self):
        self._azure()
        with _isolated_env(self.data, CCCP_AZURE_BLOB_ACCOUNT="env-acct"):
            cfg = cccp.resolve_config()
        # Winner last, shadowed first - and the winner agrees with the merged value.
        self.assertEqual(cfg["SOURCES"]["CCCP_AZURE_BLOB_ACCOUNT"],
                         ["backend/azure-blob/config", "env"])
        self.assertEqual(cfg["PARAMS"]["account"], "env-acct")

    def test_unset_key_has_no_source(self):
        with _isolated_env(self.data):
            cfg = cccp.resolve_config()
        self.assertNotIn("CCCP_AZURE_BLOB_ACCOUNT", cfg["SOURCES"])


class BarePlumbing(unittest.TestCase):
    """`cccp backend` is plumbing: the active name on stdout and nothing else, so
    $(cccp backend) is a value a script can branch on. It must also stay off the
    network - `which backend am I on` should never wait on a container LIST."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def _bare(self, **env):
        args = cccp.build_parser().parse_args(["backend"])
        with _isolated_env(self.data, **env):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cccp.cmd_backend(args)
            return buf.getvalue()

    def test_prints_only_the_name(self):
        self.assertEqual(self._bare(), "local-fs\n")

    def test_names_a_selected_backend_without_validating_it(self):
        # azure-blob with no credentials at all: still just the name. Health is
        # `check`'s job, and this must not probe (or fail) to answer the question.
        with mock.patch.object(cccp, "validate_backend",
                               side_effect=AssertionError("must not validate")):
            self.assertEqual(self._bare(CCCP_ACTIVE_BACKEND="azure-blob"),
                             "azure-blob\n")


class ConfigDump(unittest.TestCase):
    """`cccp config` is the config authority: one dump - globals, then every
    backend, [active]/[inactive] - resolving the merge rather than any one file,
    with `Set by` naming the winning layer BY ITS data-dir-relative file path so
    a reader can go straight from the dump to the file."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def _dump(self, **env):
        with _isolated_env(self.data, **env):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cccp._print_config_dump()
            return buf.getvalue()

    def _header(self, **kw):
        for line in self._dump(**kw).splitlines():
            if "Config key" in line:
                return line
        self.fail("no table header printed")

    def test_columns_are_labelled(self):
        head = self._header()
        self.assertIn("Config key", head)
        self.assertIn("Set by", head)
        self.assertIn("Value", head)

    def test_value_column_is_last_so_long_paths_cannot_misalign(self):
        self.assertTrue(self._header().rstrip().endswith("Value"), self._header())

    def test_globals_lead_with_the_data_root(self):
        rows = [l for l in self._dump().splitlines() if l.startswith("  CCCP_")]
        self.assertTrue(rows[0].startswith("  CCCP_PLUGIN_DATA"), rows)
        self.assertIn(self.data, rows[0])
        self.assertIn("env", rows[0])

    def test_debug_renders_as_effective_boolean(self):
        row = [l for l in self._dump().splitlines() if "CCCP_DEBUG" in l][0]
        self.assertIn("unset", row)
        self.assertIn("off", row)
        row = [l for l in self._dump(CCCP_DEBUG="1").splitlines()
               if "CCCP_DEBUG" in l][0]
        self.assertIn("env", row)
        self.assertIn("on", row)

    def test_every_backend_appears_active_first_and_tagged(self):
        out = self._dump(CCCP_ACTIVE_BACKEND="azure-blob")
        self.assertIn("Active backend: azure-blob", out)
        self.assertIn("Inactive backend: local-fs", out)
        self.assertLess(out.index("Active backend: azure-blob"),
                        out.index("Inactive backend: local-fs"))

    def test_local_fs_root_defaults_to_its_backend_dir(self):
        row = [l for l in self._dump().splitlines()
               if "CCCP_LOCAL_FS_ROOT" in l][0]
        self.assertIn("default", row)
        self.assertIn(str(Path(self.data, "backend", "local-fs")), row)

    def test_secret_stays_redacted(self):
        out = self._dump(CCCP_AZURE_BLOB_SAS="sig-do-not-print")
        self.assertNotIn("sig-do-not-print", out)
        self.assertIn("<set, 16 chars>", out)

    def test_secrets_file_layer_resolves_and_labels(self):
        Path(self.data, "backend", "azure-blob").mkdir(parents=True)
        Path(self.data, "backend", "azure-blob", "secrets").write_text(
            "CCCP_AZURE_BLOB_SAS=sig-from-secrets\n")
        row = [l for l in self._dump().splitlines() if "SAS" in l][0]
        self.assertIn("backend/azure-blob/secrets", row)
        self.assertNotIn("sig-from-secrets", row)

    def test_set_by_names_the_file_path(self):
        Path(self.data, "backend", "azure-blob").mkdir(parents=True)
        Path(self.data, "backend", "azure-blob", "config").write_text(
            "CCCP_AZURE_BLOB_CONTAINER=cont\n")
        row = [l for l in self._dump().splitlines() if "CONTAINER" in l][0]
        self.assertIn("backend/azure-blob/config", row)

    def test_resolves_the_merge_and_shows_the_shadow(self):
        Path(self.data, "backend", "azure-blob").mkdir(parents=True)
        Path(self.data, "backend", "azure-blob", "config").write_text(
            "CCCP_AZURE_BLOB_CONTAINER=from-file\n")
        row = [l for l in
               self._dump(CCCP_AZURE_BLOB_CONTAINER="from-env").splitlines()
               if "CONTAINER" in l][0]
        self.assertIn("from-env", row)          # what cccp actually resolves
        self.assertNotIn("from-file", row)
        self.assertIn("shadows backend/azure-blob/config", row)

    def test_skill_names_the_column_the_cli_prints(self):
        here = os.path.dirname(os.path.abspath(__file__))
        skill = Path(here, os.pardir, "skills", "setup", "SKILL.md").read_text()
        self.assertIn("`Set by`", skill)
        self.assertIn("Set by", self._header())


class BackendConfigWrite(unittest.TestCase):
    """_write_kv is the one writer behind both the global `config` file and every
    backend/<name>/config:
    it preserves unrelated lines and comments, removes on None, and keeps the file
    owner-only because an azure config holds a SAS."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "backend" / "azure-blob" / "config"

    def test_creates_parents_and_writes(self):
        cccp._write_kv(self.path, "CCCP_AZURE_BLOB_ACCOUNT", "acct")
        self.assertEqual(cccp._read_kv_file(self.path),
                         {"CCCP_AZURE_BLOB_ACCOUNT": "acct"})

    def test_file_is_owner_only(self):
        cccp._write_kv(self.path, "CCCP_AZURE_BLOB_SAS", "sig")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_replace_preserves_comments_and_other_keys(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("# hand-written\nCCCP_AZURE_BLOB_ACCOUNT=old\n"
                             "CCCP_AZURE_BLOB_CONTAINER=cont\n")
        cccp._write_kv(self.path, "CCCP_AZURE_BLOB_ACCOUNT", "new")
        text = self.path.read_text()
        self.assertIn("# hand-written", text)
        self.assertIn("CCCP_AZURE_BLOB_CONTAINER=cont", text)
        self.assertEqual(cccp._read_kv_file(self.path)["CCCP_AZURE_BLOB_ACCOUNT"],
                         "new")
        self.assertNotIn("old", text)

    def test_none_removes_only_that_key(self):
        cccp._write_kv(self.path, "CCCP_AZURE_BLOB_ACCOUNT", "acct")
        cccp._write_kv(self.path, "CCCP_AZURE_BLOB_CONTAINER", "cont")
        cccp._write_kv(self.path, "CCCP_AZURE_BLOB_ACCOUNT", None)
        self.assertEqual(cccp._read_kv_file(self.path),
                         {"CCCP_AZURE_BLOB_CONTAINER": "cont"})


class TelemetryVersionSegment(unittest.TestCase):
    """Telemetry is partitioned by the writing plugin's major version so two
    releases sharing one marketplace data root cannot collide. FOUR programs
    derive that segment independently - bin/cccp-statusline (bash, the Claude
    Code writer), bin/claude-tokens (the reader), bin/cccp (setup detection) and
    integrations/pi/telemetry.ts (the Pi writer) - so this exercises all four
    against one fake plugin root and asserts they agree. A divergence here
    strands the reader silently: jhs/cccp#14's failure mode."""

    BINS = ("cccp", "cccp-statusline", "claude-tokens")

    def _root(self, version, git=False, worktree=False, tag=None, annotated=False, past_tag=False):
        """A fake plugin root. `git` gives it a .git DIRECTORY (an ordinary
        checkout); `worktree` gives it a .git FILE, which is what git actually
        leaves in a worktree - the shape that separated the four (#41). `tag`
        makes it a real repository with HEAD tagged so, which is what `git clone
        --branch <tag>` leaves (#76); `past_tag` adds a commit after the tag."""
        import shutil
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(root, True))
        (root / "bin").mkdir()
        (root / ".claude-plugin").mkdir()
        here = Path(__file__).resolve().parent.parent / "bin"
        for name in self.BINS:
            shutil.copy2(here / name, root / "bin" / name)
        (root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "cccp", "version": version}, indent=2))
        if git:
            (root / ".git").mkdir()
        if worktree:
            (root / ".git").write_text(
                "gitdir: /somewhere/.git/worktrees/fake\n")
        if tag:
            import subprocess
            git = ["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                   "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false"]
            subprocess.run(git + ["init", "--quiet"], check=True)
            subprocess.run(git + ["commit", "--quiet", "--allow-empty", "--message=release"], check=True)
            subprocess.run(git + ["tag"] + (["--annotate", "--message=release"] if annotated else []) + [tag], check=True)
            if past_tag:
                subprocess.run(git + ["commit", "--quiet", "--allow-empty", "--message=after"], check=True)
        return root

    def _pi_segment(self, root):
        """The Pi writer's segment, or None when this node cannot import TypeScript.

        telemetry.ts resolves the plugin root as its own ../.., so a copy of that
        one file under integrations/pi/ sees the fake root the others see."""
        import shutil
        import subprocess
        pi = root / "integrations" / "pi"
        pi.mkdir(parents=True, exist_ok=True)
        here = Path(__file__).resolve().parent.parent / "integrations" / "pi"
        shutil.copy2(here / "telemetry.ts", pi / "telemetry.ts")
        script = ('import("./integrations/pi/telemetry.ts")'
                  '.then(m => console.log(m.versionSegment()),'
                  ' e => { console.error(e.message); process.exit(1); });')
        r = subprocess.run(["node", "--no-warnings", "-e", script], cwd=root,
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0 and "Unknown file extension" in r.stderr + r.stdout:
            return None
        self.assertEqual(r.returncode, 0, f"node failed:\n{r.stderr}")
        return r.stdout.strip()

    def _segments(self, root):
        """(statusline, claude-tokens, cccp) as each program computes it."""
        import subprocess
        data = root / "data"
        subprocess.run([str(root / "bin" / "cccp-statusline"),
                        f"--plugin-data={data}", "--passthrough"],
                       input=b'{"session_id":"probe"}',
                       capture_output=True, check=True)
        written = list((data / "telemetry").glob("*/claude-code/probe.json"))
        self.assertEqual(len(written), 1, "statusline wrote no snapshot")
        probe = (
            "import importlib.util,importlib.machinery,sys;"
            "s=importlib.util.spec_from_loader('m',"
            "importlib.machinery.SourceFileLoader('m',sys.argv[1]));"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            "print((getattr(m,'_version_segment',None)"
            " or m.telemetry_version_segment)())"
        )
        out = [subprocess.run(["python3", "-c", probe, str(root / "bin" / n)],
                              capture_output=True, text=True, check=True).stdout.strip()
               for n in ("claude-tokens", "cccp")]
        return (written[0].parent.parent.name, out[0], out[1])

    def _assert_all_agree(self, root, want, label):
        self.assertEqual(self._segments(root), (want, want, want), label)
        pi = self._pi_segment(root)
        if pi is None:
            self.skipTest("SKIPPED LOUDLY: this node cannot import TypeScript "
                          "natively (needs Node >= 23) - Pi writer not compared")
        self.assertEqual(pi, want, f"{label}: the Pi writer disagrees")

    def test_release_versions_agree(self):
        for version, want in (("3.0.0", "v3"), ("4.2.1", "v4"),
                              ("12.0.0-rc1", "v12")):
            self._assert_all_agree(self._root(version), want, f"version {version}")

    def test_checkout_is_inline_in_all_four(self):
        self._assert_all_agree(self._root("3.0.0", git=True), "inline", "checkout")

    def test_worktree_is_inline_in_all_four(self):
        """A worktree is a checkout, and .git being a FILE does not change that.

        This is the case that got away. All four agreed on a .git DIRECTORY, so
        the suite was green while bin/cccp-statusline alone tested `-d` and read
        a worktree as a release install - writing snapshots to telemetry/v<major>/
        while every reader looked in inline/ (#41). Nothing modelled a worktree
        until three comrades happened to work in three of them at once."""
        self._assert_all_agree(self._root("3.0.0", worktree=True), "inline",
                               "worktree")

    def test_tagged_clone_is_a_release_in_all_four(self):
        """A clone of a release tag is the release, so it shares v<major>/ with
        the plugin cache. As inline/ it stranded the plugin's claude-tokens
        watching a Pi session installed by `git clone --branch` (#76)."""
        for annotated in (False, True):
            self._assert_all_agree(self._root("3.0.0", tag="v3.0.0", annotated=annotated), "v3",
                                   f"tagged clone (annotated={annotated})")

    def test_checkout_off_its_release_tag_is_inline_in_all_four(self):
        """Only the tag plugin.json names, and only at HEAD, makes a release."""
        self._assert_all_agree(self._root("3.0.0", tag="v3.0.0", past_tag=True), "inline", "commit past the tag")
        self._assert_all_agree(self._root("3.0.0", tag="v2.9.0"), "inline", "another version's tag")

    def test_unparseable_version_agrees_on_unknown(self):
        self._assert_all_agree(self._root("not-a-version"), "unknown",
                               "unparseable version")


class ParseSize(unittest.TestCase):
    """parse_size mirrors parse_duration's contract: human spellings to whole
    bytes, None for anything malformed - reject, never misread."""

    def test_spellings(self):
        for text, want in (("4096", 4096), ("512k", 512 * 1024),
                           ("10m", 10 * 1024 ** 2), ("1g", 1024 ** 3),
                           ("1M", 1024 ** 2), ("2kb", 2048), (" 1m ", 1024 ** 2)):
            self.assertEqual(cccp.parse_size(text), want, text)

    def test_malformed_is_none(self):
        for text in ("", "m", "1.5m", "-1", "10 megs", "1mm", None):
            self.assertIsNone(cccp.parse_size(text), text)


class AutodownloadMax(unittest.TestCase):
    """CCCP_AUTODOWNLOAD_MAX: the first strictly-typed config key - validated
    loudly at write AND resolve (env can inject what no write ever vetted)."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def test_defaults_to_1m(self):
        with _isolated_env(self.data):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["AUTODOWNLOAD_MAX"], 1024 ** 2)
        self.assertEqual(cfg["AUTODOWNLOAD_MAX_RAW"], "1m")

    def test_env_override_parses(self):
        with _isolated_env(self.data, CCCP_AUTODOWNLOAD_MAX="512k"):
            cfg = cccp.resolve_config()
        self.assertEqual(cfg["AUTODOWNLOAD_MAX"], 512 * 1024)

    def test_malformed_env_fails_loudly(self):
        with _isolated_env(self.data, CCCP_AUTODOWNLOAD_MAX="lots"):
            with self.assertRaises(SystemExit) as cm:
                cccp.resolve_config()
        self.assertIn("CCCP_AUTODOWNLOAD_MAX", str(cm.exception))

    def test_watchtower_threshold_follows_config(self):
        wt = cccp.Watchtower(None, "", "demo", "u@h:aaa", 0,
                             autodownload_max=100)
        self.assertEqual(wt.autodownload_max, 100)
        wt = cccp.Watchtower(None, "", "demo", "u@h:aaa", 0)
        self.assertEqual(wt.autodownload_max, 1024 ** 2)


class AliasTrigger(unittest.TestCase):
    """CCCP_ALIAS_TRIGGER: config, not a watchtower flag. A cell-wide convention
    reads as configuration, and the env layer already supplies the one-off
    override (`CCCP_ALIAS_TRIGGER=... cccp watchtower <slug>`) that a flag would
    have duplicated. Unset means the built-in default (#51): a cell never runs
    with aliases off just because nothing was configured."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def test_defaults_to_intro(self):
        with _isolated_env(self.data):
            self.assertEqual(cccp.resolve_config()["ALIAS_TRIGGER"], "Intro:")

    def test_dump_names_the_default(self):
        with _isolated_env(self.data):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cccp._print_config_dump()
        row = next(l for l in buf.getvalue().splitlines() if "CCCP_ALIAS_TRIGGER" in l)
        self.assertEqual(row.split(), ["CCCP_ALIAS_TRIGGER", "default", "Intro:"])

    def test_env_override_resolves(self):
        with _isolated_env(self.data, CCCP_ALIAS_TRIGGER="Intro:"):
            self.assertEqual(cccp.resolve_config()["ALIAS_TRIGGER"], "Intro:")

    def test_short_trigger_fails_loudly_from_env(self):
        # The write path never saw this value; resolve must still refuse it.
        with _isolated_env(self.data, CCCP_ALIAS_TRIGGER="Hi"):
            with self.assertRaises(SystemExit) as cm:
                cccp.resolve_config()
        self.assertIn("CCCP_ALIAS_TRIGGER", str(cm.exception))

    def test_short_trigger_fails_loudly_at_write(self):
        with _isolated_env(self.data):
            with self.assertRaises(SystemExit) as cm:
                cccp._config_set(["CCCP_ALIAS_TRIGGER=Hi"])
        self.assertIn("CCCP_ALIAS_TRIGGER", str(cm.exception))

    def test_boundary_is_three(self):
        self.assertIsNotNone(cccp._typed_key_error("CCCP_ALIAS_TRIGGER", "Hi"))
        self.assertIsNone(cccp._typed_key_error("CCCP_ALIAS_TRIGGER", "Hi:"))

    def test_write_then_resolve_round_trips(self):
        with _isolated_env(self.data):
            with contextlib.redirect_stdout(io.StringIO()):
                cccp._config_set(["CCCP_ALIAS_TRIGGER=Intro:"])
            self.assertEqual(cccp.resolve_config()["ALIAS_TRIGGER"], "Intro:")

    def test_both_typed_keys_share_one_validator(self):
        # The DRY contract: one function decides legality for every typed key,
        # so the write path and the resolve path can never drift apart.
        self.assertEqual(cccp.TYPED_KEYS,
                         ("CCCP_AUTODOWNLOAD_MAX", "CCCP_ALIAS_TRIGGER",
                          "CCCP_IDLE", "CCCP_QUIET", "CCCP_ACTIVE_HOURS"))
        for key in cccp.TYPED_KEYS:
            self.assertIsNone(cccp._typed_key_error(key, ""))     # unset is fine
            self.assertIsNone(cccp._typed_key_error(key, None))
        self.assertIsNotNone(cccp._typed_key_error("CCCP_AUTODOWNLOAD_MAX", "lots"))
        self.assertIsNotNone(cccp._typed_key_error("CCCP_ALIAS_TRIGGER", "I"))
        self.assertIsNotNone(cccp._typed_key_error("CCCP_IDLE", "soon"))
        self.assertIsNone(cccp._typed_key_error("CCCP_IDLE", "0"))
        self.assertIsNotNone(cccp._typed_key_error("CCCP_QUIET", "message"))
        self.assertIsNone(cccp._typed_key_error("CCCP_QUIET", "filesystem"))

    def test_the_triggers_it_rejects_are_the_ones_that_mis_parse(self):
        # Why ALIAS_TRIGGER_MIN exists: parse_alias cannot catch these, because
        # by the time it runs the short trigger has already matched prose. Both
        # lengths below the floor yield a plausible-looking, wrong alias.
        self.assertEqual(cccp.parse_alias("I am ready", "I"), "am")
        self.assertEqual(cccp.parse_alias("Hi all, I'm Bob", "Hi"), "all")


class ConfigGet(unittest.TestCase):
    """`cccp config KEY` prints one key's resolved value - the dump's Value column,
    redaction included - so a script (spawn-comrade) can ask cccp for the trigger
    every seat on this machine will use instead of hardcoding one (#51)."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def _get(self, *keys, **env):
        with _isolated_env(self.data, **env):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cccp.cmd_config(argparse.Namespace(assignments=list(keys)))
            return buf.getvalue()

    def test_default_trigger(self):
        self.assertEqual(self._get("CCCP_ALIAS_TRIGGER"), "Intro:\n")

    def test_configured_trigger(self):
        with open(os.path.join(self.data, "config"), "w") as f:
            f.write("CCCP_ALIAS_TRIGGER=Comrade Introduction:\n")
        self.assertEqual(self._get("CCCP_ALIAS_TRIGGER"), "Comrade Introduction:\n")

    def test_env_outranks_the_file(self):
        with open(os.path.join(self.data, "config"), "w") as f:
            f.write("CCCP_ALIAS_TRIGGER=Comrade Introduction:\n")
        self.assertEqual(self._get("CCCP_ALIAS_TRIGGER", CCCP_ALIAS_TRIGGER="Hello:"), "Hello:\n")

    def test_value_carries_no_shadow_note(self):
        with open(os.path.join(self.data, "config"), "w") as f:
            f.write("CCCP_ALIAS_TRIGGER=Comrade Introduction:\n")
        self.assertNotIn("shadows", self._get("CCCP_ALIAS_TRIGGER", CCCP_ALIAS_TRIGGER="Hello:"))

    def test_secret_stays_redacted(self):
        out = self._get("CCCP_AZURE_BLOB_SAS", CCCP_AZURE_BLOB_SAS="sv=secret")
        self.assertNotIn("secret", out)
        self.assertEqual(out, "<set, 9 chars>\n")

    def test_unknown_key_exits(self):
        with self.assertRaises(SystemExit) as cm:
            self._get("CCCP_NOPE")
        self.assertIn("CCCP_NOPE", str(cm.exception))

    def test_read_and_write_do_not_mix(self):
        with self.assertRaises(SystemExit):
            self._get("CCCP_ALIAS_TRIGGER", "CCCP_IDLE=5")
        self.assertFalse(os.path.exists(os.path.join(self.data, "config")))


class SingleAliasTrigger(unittest.TestCase):
    """#51: config is the one source of the alias trigger. The team skill used to
    pin `CCCP_ALIAS_TRIGGER='Intro:'` on join and teach `Intro:` intros, so on a
    machine configured with another trigger, seats that followed the skill and
    seats that did not parsed intros differently - and a later seat seeded none
    of the earlier ones. The skill now renders the configured trigger instead."""

    ME = "me@h:cc-aaaaaa"
    CAPTAIN = "cap@h:cc-bbbbbb"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def _configure(self, trigger):
        with open(os.path.join(self.data, "config"), "w") as f:
            f.write(f"CCCP_ALIAS_TRIGGER={trigger}\n")

    def _team(self):
        with _isolated_env(self.data, CCCP_COMRADE_ID=self.ME):
            return cccp.compose_skill("team")

    def _taught_intro(self, skill):
        m = re.search(r"cccp dispatch <slug> '(.*?)<YourName>", skill)
        self.assertIsNotNone(m, "the team skill shows no intro example")
        return m.group(1)

    def test_skill_never_overrides_the_configured_trigger(self):
        self._configure("Comrade Introduction:")
        self.assertNotIn("CCCP_ALIAS_TRIGGER=", self._team())

    def test_skill_teaches_the_configured_trigger(self):
        self._configure("Comrade Introduction:")
        self.assertEqual(self._taught_intro(self._team()), "Comrade Introduction: ")

    def test_skill_teaches_the_default_trigger(self):
        self.assertEqual(self._taught_intro(self._team()), "Intro: ")

    def test_taught_intro_registers_with_the_join_trigger(self):
        for trigger in (None, "Comrade Introduction:"):
            with self.subTest(trigger=trigger):
                if trigger:
                    self._configure(trigger)
                intro = self._taught_intro(self._team()) + "Captain — coordinating"
                with _isolated_env(self.data):
                    self.assertEqual(cccp.parse_alias(intro, cccp.resolve_config()["ALIAS_TRIGGER"]), "Captain")

    def test_late_seat_seeds_an_earlier_intro_with_nothing_configured(self):
        with _isolated_env(self.data, CCCP_COMRADE_ID=self.ME):
            cfg = cccp.resolve_config()
            client = cccp.make_backend(cfg)
            rec = {"type": "message", "from": self.CAPTAIN, "ts": cccp.now_iso(), "to": ["*"], "body": "Intro: Captain — coordinating"}
            intro = cccp.alias_record(self.CAPTAIN, rec["ts"], rec["body"], cfg["ALIAS_TRIGGER"])
            client.append_block(cccp.gazette_path("", "demo", self.CAPTAIN), b"".join((json.dumps(r) + "\n").encode() for r in (intro, rec)))
            wt = cccp.Watchtower(client, "", "demo", self.ME, 0)
            wt.seed_aliases()
        self.assertEqual(wt.aliases, {self.CAPTAIN: "Captain"})


class ConfigSet(unittest.TestCase):
    """`cccp config KEY=VALUE` routes each canonical key to its proper file via
    the registry map, refuses what it must, and never leaves 'which file did
    that touch' a mystery."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def _set(self, assignments, **env):
        with _isolated_env(self.data, **env):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cccp._config_set(assignments)
            return buf.getvalue()

    def test_destinations_cover_globals_and_every_backend(self):
        dest = cccp._config_destinations()
        self.assertEqual(dest["CCCP_DEBUG"], "config")
        self.assertEqual(dest["CCCP_AZURE_BLOB_ACCOUNT"],
                         "backend/azure-blob/config")
        self.assertEqual(dest["CCCP_AZURE_BLOB_SAS"],
                         "backend/azure-blob/secrets")
        self.assertEqual(dest["CCCP_LOCAL_FS_ROOT"], "backend/local-fs/config")
        self.assertEqual(dest["CCCP_IDLE"], "config")
        self.assertEqual(dest["CCCP_QUIET"], "config")
        self.assertNotIn("CCCP_ACTIVE_BACKEND", dest)   # refused, not routed
        self.assertNotIn("CCCP_PLUGIN_DATA", dest)

    def test_routes_to_the_named_file_and_says_so(self):
        out = self._set(["CCCP_AZURE_BLOB_ACCOUNT=hub", "CCCP_DEBUG=1"])
        self.assertIn("Set CCCP_AZURE_BLOB_ACCOUNT (backend/azure-blob/config)",
                      out)
        self.assertIn("Set CCCP_DEBUG (config)", out)
        self.assertEqual(
            cccp._read_kv_file(
                Path(self.data, "backend", "azure-blob", "config")),
            {"CCCP_AZURE_BLOB_ACCOUNT": "hub"})
        self.assertEqual(cccp._read_kv_file(Path(self.data, "config")),
                         {"CCCP_DEBUG": "1"})

    def test_secret_routes_to_the_secrets_file(self):
        out = self._set(["CCCP_AZURE_BLOB_SAS=sig123"])
        self.assertIn("Set CCCP_AZURE_BLOB_SAS (backend/azure-blob/secrets)",
                      out)
        self.assertEqual(
            cccp._read_kv_file(
                Path(self.data, "backend", "azure-blob", "secrets")),
            {"CCCP_AZURE_BLOB_SAS": "sig123"})
        self.assertEqual(
            cccp._read_kv_file(
                Path(self.data, "backend", "azure-blob", "config")), {})

    def test_backend_write_suggests_validation(self):
        out = self._set(["CCCP_AZURE_BLOB_ACCOUNT=hub"])
        self.assertIn("cccp backend check azure-blob", out)

    def test_empty_value_removes(self):
        self._set(["CCCP_DEBUG=1"])
        out = self._set(["CCCP_DEBUG="])
        self.assertIn("Removed CCCP_DEBUG (config)", out)
        self.assertEqual(cccp._read_kv_file(Path(self.data, "config")), {})

    def test_unknown_key_exits_listing_known(self):
        with _isolated_env(self.data):
            with self.assertRaises(SystemExit) as cm:
                cccp._config_set(["CCCP_AZURE_BLOB_ACCUONT=hub"])
        self.assertIn("CCCP_AZURE_BLOB_ACCOUNT", str(cm.exception))

    def test_active_backend_refused_toward_backend_use(self):
        with _isolated_env(self.data):
            with self.assertRaises(SystemExit) as cm:
                cccp._config_set(["CCCP_ACTIVE_BACKEND=local-fs"])
        self.assertIn("cccp backend use", str(cm.exception))

    def test_plugin_data_refused_as_env_only(self):
        with _isolated_env(self.data):
            with self.assertRaises(SystemExit) as cm:
                cccp._config_set(["CCCP_PLUGIN_DATA=/x"])
        self.assertIn("environment-only", str(cm.exception))

    def test_size_key_rejects_malformed_at_write(self):
        with _isolated_env(self.data):
            with self.assertRaises(SystemExit) as cm:
                cccp._config_set(["CCCP_AUTODOWNLOAD_MAX=lots"])
        self.assertIn("not a size", str(cm.exception))

    def test_size_key_accepts_and_routes(self):
        out = self._set(["CCCP_AUTODOWNLOAD_MAX=10m"])
        self.assertIn("Set CCCP_AUTODOWNLOAD_MAX (config)", out)

    def test_env_shadowed_write_warns(self):
        out = self._set(["CCCP_DEBUG=0"], CCCP_DEBUG="1")
        self.assertIn("Set CCCP_DEBUG (config)", out)
        self.assertIn("shadows this write", out)

    def test_empty_stdin_explains_why_an_agent_cannot_supply_it(self):
        with _isolated_env(self.data), \
                mock.patch.object(cccp.sys, "stdin", io.StringIO("")):
            with self.assertRaises(SystemExit) as cm:
                cccp._config_set(["CCCP_AZURE_BLOB_SAS=-"])
        msg = str(cm.exception)
        self.assertIn("not a terminal", msg)
        self.assertIn("run this command themselves", msg)

    def test_config_keys_cover_secrets_and_optionals(self):
        self.assertEqual(cccp._config_keys("local-fs"), ("ROOT",))
        self.assertEqual(cccp._config_keys("azure-blob"),
                         ("ACCOUNT", "CONTAINER", "SAS", "PREFIX"))


class SetupGuidance(unittest.TestCase):
    """_backend_setup_guidance is the one place a stuck reader looks - it must
    name commands that exist, resolve paths, and carry the money caveat."""

    def test_guidance_names_the_command_to_run(self):
        with tempfile.TemporaryDirectory() as d, _isolated_env(d):
            guidance = cccp._backend_setup_guidance("azure-blob")
        self.assertIn("cccp config CCCP_AZURE_BLOB_ACCOUNT", guidance)
        self.assertNotIn("backend config", guidance)
        self.assertNotIn("  ", guidance)      # no double space from concatenation

    def test_guidance_hands_the_secret_to_the_user(self):
        with tempfile.TemporaryDirectory() as d, _isolated_env(d):
            guidance = cccp._backend_setup_guidance("azure-blob")
        self.assertIn("SAS=-", guidance)
        self.assertIn("hand them that command", guidance)

    def test_guidance_flags_the_cost_of_provisioning(self):
        with tempfile.TemporaryDirectory() as d, _isolated_env(d):
            guidance = cccp._backend_setup_guidance("azure-blob")
        self.assertIn("apply.sh", guidance)
        self.assertIn("confirm with the user first", guidance)

    def test_user_facing_text_never_prints_a_literal_env_var_name(self):
        with tempfile.TemporaryDirectory() as d, _isolated_env(d):
            guidance = cccp._backend_setup_guidance("local-fs")
        self.assertIn(d, guidance)                       # the resolved path
        self.assertNotIn("`$CCCP_PLUGIN_DATA` is set and writable", guidance)


class SecretRedaction(unittest.TestCase):
    """A secret param is never printed - only whether it is set and how long - so
    `cccp backend` output is safe to paste into an issue or leave in a transcript."""

    def test_sas_value_never_rendered(self):
        out = cccp._fmt_param("azure-blob", "SAS", "sig-abcdef123456")
        self.assertNotIn("sig-abcdef", out)
        self.assertEqual(out, "<set, 16 chars>")

    def test_non_secret_shown_verbatim(self):
        self.assertEqual(cccp._fmt_param("azure-blob", "ACCOUNT", "hub"), "hub")

    def test_missing_marked_not_redacted(self):
        self.assertEqual(cccp._fmt_param("azure-blob", "SAS", None), "<missing>")

    def test_secrets_are_params_declared_exactly_once(self):
        # A secret IS a param (see _backend_params); repeating it in `params`
        # would double it in every key listing.
        for name, spec in cccp.BACKENDS.items():
            for key in spec.get("secrets", ()):
                self.assertNotIn(key, spec["params"],
                                 f"{name}: {key} declared twice")
                self.assertIn(key, cccp._backend_params(spec))


class AsActiveBackend(unittest.TestCase):
    """`check` and `use` both resolve a backend they have not switched to by
    overriding the env selector - the highest-precedence layer. It must restore the
    previous value, or one check leaks into the next resolution."""

    def test_restores_previous_selector(self):
        with tempfile.TemporaryDirectory() as d, _isolated_env(d,
                                                CCCP_ACTIVE_BACKEND="local-fs"):
            with cccp._as_active("azure-blob") as cfg:
                self.assertEqual(cfg["BACKEND"], "azure-blob")
            self.assertEqual(os.environ["CCCP_ACTIVE_BACKEND"], "local-fs")
            self.assertEqual(cccp.resolve_config()["BACKEND"], "local-fs")

    def test_unsets_when_there_was_no_selector(self):
        with tempfile.TemporaryDirectory() as d, _isolated_env(d):
            with cccp._as_active("azure-blob"):
                pass
            self.assertNotIn("CCCP_ACTIVE_BACKEND", os.environ)


class SetupSkillFile(unittest.TestCase):
    """The setup skill is deliberately standalone: it must NOT join the chat family's
    stack, or it would drag in cells, comrades and the watchtower - the exact
    opposite of a skill whose only job is the backend."""

    def _skill(self):
        here = os.path.dirname(os.path.abspath(__file__))
        return Path(here, os.pardir, "skills", "setup", "SKILL.md")

    def test_ships(self):
        self.assertTrue(self._skill().is_file())

    def test_not_in_the_chat_stack(self):
        self.assertNotIn("setup", cccp.SKILL_STACK)

    def test_is_static_no_render_time_include(self):
        # It must not call `cccp skill setup` (there is no such renderer), and it
        # must not `!`-include the network healthcheck - a 30s urlopen timeout would
        # block skill render. It tells Claude to run `cccp backend` instead.
        text = self._skill().read_text()
        self.assertNotIn("cccp skill setup", text)
        self.assertNotIn("!`", text)
        self.assertIn("cccp backend", text)
        self.assertIn("$ARGUMENTS", text)


class LocalFilesRoundTrip(unittest.TestCase):
    """LocalFilesBackend returns Azure-shaped status codes so every caller branches
    identically. Exercises the whole verb set on one gazette."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.b = cccp.LocalFilesBackend(self._tmp.name)

    def test_full_verb_set(self):
        p = "demo/u@h:aaa/gazette.jsonl"
        self.assertEqual(self.b.ensure_append_blob(p), 201)
        self.assertEqual(self.b.ensure_append_blob(p), 409)      # exists now
        self.assertEqual(self.b.append_block(p, b"line1\n"), (201, 0))
        self.assertEqual(self.b.append_block(p, b"line2\n"), (201, 6))
        self.assertEqual(self.b.stat(p), (200, 12))
        self.assertEqual(self.b.stat("demo/nope"), (404, None))
        self.assertEqual(self.b.get(p), (200, b"line1\nline2\n"))
        self.assertEqual(self.b.get_range(p, 6), (206, b"line2\n"))
        self.assertEqual(self.b.get_range(p, 0), (200, b"line1\nline2\n"))
        self.assertEqual(self.b.get_head(p, 5), (206, b"line1"))
        names = self.b.list("demo/")
        self.assertIn(p, names)
        self.assertEqual(names[p]["size"], 12)
        self.assertEqual(self.b.get("demo/nope")[0], 404)        # absent read
        self.assertEqual(self.b.put_block("demo/u@h:aaa/files/x", b"hi"), 201)
        self.assertEqual(self.b.delete("demo/u@h:aaa/files/x"), 202)
        self.assertEqual(self.b.delete("demo/u@h:aaa/files/x"), 404)  # already gone

    def test_list_missing_prefix_is_empty(self):
        self.assertEqual(self.b.list("nothing/"), {})

    def test_get_range_past_eof(self):
        p = "c/x/gazette.jsonl"
        self.b.append_block(p, b"abc")
        self.assertEqual(self.b.get_range(p, 10), (416, b""))


class AppendDispatchReadBack(unittest.TestCase):
    """append_dispatch must verify the line against the store, not trust the
    write status (#7): a 201 whose bytes are not readable back is NOT delivered
    and must raise."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.b = cccp.LocalFilesBackend(self._tmp.name)
        self.env = _isolated_env(self._tmp.name)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))

    def test_honest_store_round_trips(self):
        cccp.append_dispatch(self.b, "p", "cell", "u@h:aaa", {"type": "message"})
        st, body = self.b.get(cccp.gazette_path("p", "cell", "u@h:aaa"))
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body), {"type": "message"})

    def test_forged_201_without_persist_raises(self):
        # A store (or middlebox) that says 201 but never persists: the #7
        # incident shape. The read-back must catch it at send time.
        self.b.append_block = lambda path, data: (201, 0)
        with self.assertRaises(cccp.BlobError) as ctx:
            cccp.append_dispatch(self.b, "p", "cell", "u@h:aaa", {"t": 1})
        self.assertIn(b"NOT delivered", ctx.exception.body)

    def test_201_without_offset_raises(self):
        self.b.append_block = lambda path, data: (201, None)
        with self.assertRaises(cccp.BlobError):
            cccp.append_dispatch(self.b, "p", "cell", "u@h:aaa", {"t": 1})

    def test_truncated_persist_raises(self):
        # Store keeps only a prefix of the line: read-back mismatch.
        real = self.b.append_block
        self.b.append_block = lambda path, data: real(path, data[: len(data) // 2])
        with self.assertRaises(cccp.BlobError):
            cccp.append_dispatch(self.b, "p", "cell", "u@h:aaa", {"t": 1})


class InboxShutdown(unittest.TestCase):
    """#16: `cccp stop` ends a watchtower through its (cell, comrade)-keyed
    inbox - kill-free, so it can never reach a peer's watchtower - and the
    stdout reader sees a deliberate `shutdown` event, not a dead stream."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.wt = cccp.Watchtower(_FakeBlobClient(), "", "demo", "me@h:mmm", 0)
        self.wt.emitted = []
        self.wt._emit = self.wt.emitted.append

    def test_shutdown_record_stops(self):
        self.wt._apply_inbox({"ev": "shutdown", "ts": "2026-07-18T00:00:00Z"})
        self.assertTrue(self.wt.stop)
        self.assertEqual(self.wt.stop_reason, "inbox_shutdown")

    def test_record_stop_emits_reason(self):
        self.wt.stop_reason = "inbox_shutdown"
        self.wt._record_stop()
        self.assertIn("shutdown me@h:mmm slug=demo reason=inbox_shutdown",
                      self.wt.emitted)

    def test_poll_after_shutdown_skips_network(self):
        self.wt.client.blobs = None   # any scan would raise
        cccp.inbox_path("demo", "me@h:mmm").parent.mkdir(parents=True,
                                                         exist_ok=True)
        self.wt._reset_inbox()
        with mock.patch.object(cccp, "wake_watchtowers", lambda slug, comrade=None: 0):
            cccp.inbox_send("demo", "me@h:mmm", [{"ev": "shutdown"}])
        self.wt._poll_once()   # drains, stops, and must not touch the client
        self.assertTrue(self.wt.stop)

    def test_unknown_ev_still_ignored(self):
        self.wt._apply_inbox({"ev": "frobnicate"})
        self.assertFalse(self.wt.stop)


class WatchtowerArgv(unittest.TestCase):
    """The ownership predicate behind status and wake: a watchtower's argv ends
    with its re-exec tag `-- <comrade-id>`, single-cell or serve-mode. The
    Monitor bash wrapper carries the same words quoted inside its own cmdline
    and must NEVER match - SIGUSR1 terminates an unsuspecting bash, and the
    watchtower then follows via the ppid watchdog (the #5 churn)."""

    ME = "u@h:aaaaaa"
    WT_BARE = f"/usr/bin/python3 /x/bin/cccp watchtower demo -- {ME}"
    WT_FLAGS = f"/usr/bin/python3 /x/bin/cccp watchtower demo --quiet filesystem -- {ME}"
    WT_SERVE = f"/usr/bin/python3 /x/bin/cccp watchtower --serve -- {ME}"
    WRAP = (f"bash -c cd /x && eval 'bin/cccp watchtower demo -- {ME}' "
            "< /dev/null && echo done")

    def test_matches_every_watchtower_shape(self):
        for argv in (self.WT_BARE, self.WT_FLAGS, self.WT_SERVE):
            self.assertTrue(cccp.is_watchtower_argv(argv, self.ME), argv)

    def test_spares_the_wrapper(self):
        self.assertFalse(cccp.is_watchtower_argv(self.WRAP, self.ME))

    def test_owner_must_match_whole(self):
        self.assertFalse(cccp.is_watchtower_argv(self.WT_BARE, "u@h:bbbbbb"))
        self.assertFalse(cccp.is_watchtower_argv(self.WT_BARE, "h:aaaaaa"))

    def test_recycled_pid_never_matches(self):
        self.assertFalse(cccp.is_watchtower_argv("/usr/bin/vim notes.txt", self.ME))
        self.assertFalse(cccp.is_watchtower_argv(None, self.ME))


class WakeByPidRecord(unittest.TestCase):
    """A wake finds watchtowers through their pid records, not a pkill pattern:
    a serve-mode watchtower carries no slug in its argv, so the record under
    run/watchtower/<slug>/<comrade>/ is the only thing that says it holds the
    cell. The record is a hint, the process table is the proof."""

    SLUG = "demo"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.argv = {}      # pid -> argv the fake process table answers
        self.killed = []    # (pid, signum)
        mock.patch.object(cccp, "process_argv", self.argv.get).start()
        mock.patch.object(cccp.os, "kill",
                          lambda pid, sig: self.killed.append((pid, sig))).start()
        self.addCleanup(mock.patch.stopall)

    def _record(self, comrade, pid, argv):
        p = cccp.pid_path(self.SLUG, comrade)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"pid": pid, "started": "t"}))
        if argv is not None:
            self.argv[pid] = argv

    def test_wakes_every_verified_holder_of_the_cell(self):
        self._record("u@h:aaaaaa", 101, "/p /x/bin/cccp watchtower demo -- u@h:aaaaaa")
        self._record("u@h:bbbbbb", 102, "/p /x/bin/cccp watchtower --serve -- u@h:bbbbbb")
        self.assertEqual(cccp.wake_watchtowers(self.SLUG), 2)
        self.assertEqual(sorted(self.killed),
                         [(101, cccp.signal.SIGUSR1), (102, cccp.signal.SIGUSR1)])
        # The signal names no cell; the record written just before it does.
        for owner in ("u@h:aaaaaa", "u@h:bbbbbb"):
            self.assertIn(b'{"ev":"wake"}', cccp.inbox_path(self.SLUG, owner).read_bytes())

    def test_named_comrade_narrows_to_one(self):
        self._record("u@h:aaaaaa", 101, "/p /x/bin/cccp watchtower demo -- u@h:aaaaaa")
        self._record("u@h:bbbbbb", 102, "/p /x/bin/cccp watchtower demo -- u@h:bbbbbb")
        self.assertEqual(cccp.wake_watchtowers(self.SLUG, "u@h:bbbbbb"), 1)
        self.assertEqual(self.killed, [(102, cccp.signal.SIGUSR1)])

    def test_stale_and_recycled_records_are_never_signalled(self):
        self._record("u@h:aaaaaa", 101, None)                    # no such process
        self._record("u@h:bbbbbb", 102, "/usr/bin/vim notes.txt")  # pid reused
        self._record("u@h:cccccc", 103, "bash -c eval 'cccp watchtower demo -- u@h:cccccc' x")
        self.assertEqual(cccp.wake_watchtowers(self.SLUG), 0)
        self.assertEqual(self.killed, [])

    def test_no_records_is_zero_not_an_error(self):
        self.assertEqual(cccp.wake_watchtowers(self.SLUG), 0)

    def test_serve_wake_uses_the_session_record(self):
        p = cccp.pid_path(None, "u@h:aaaaaa")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"pid": 200, "started": "t"}))
        self.argv[200] = "/p /x/bin/cccp watchtower --serve -- u@h:aaaaaa"
        self.assertEqual(cccp.wake_serve("u@h:aaaaaa"), 1)
        self.assertEqual(cccp.wake_serve("u@h:bbbbbb"), 0)


class WakeRecipients(unittest.TestCase):
    """#20: a send wakes the watchtowers it is addressed to, so a targeted
    message lands now instead of waiting out the recipient's poll ladder. The
    pid records reach only this user on this host, so that is exactly the set
    this may signal - a remote recipient must produce no signal at all."""

    def _signalled(self, to, mine="u@h"):
        seen = []

        def fake_wake(slug, comrade=None):
            seen.append((slug, comrade))
            return 1

        with mock.patch.object(cccp, "base_comrade_id", return_value=mine), \
             mock.patch.object(cccp, "wake_watchtowers", fake_wake):
            cccp.wake_recipients("demo", to)
        return seen

    def test_broadcast_wakes_every_local_watchtower(self):
        self.assertEqual(self._signalled(["*"]), [("demo", None)],
                         "a broadcast IS addressed to every local watchtower")

    def test_targeted_wakes_only_the_named_comrades(self):
        self.assertEqual(self._signalled(["u@h:aaaaaa", "u@h:bbbbbb"]),
                         [("demo", "u@h:aaaaaa"), ("demo", "u@h:bbbbbb")])

    def test_remote_recipient_is_never_signalled(self):
        self.assertEqual(self._signalled(["far@box:cccccc"]), [],
                         "no host-local signal can reach another machine; that "
                         "recipient's latency stays bounded by POLL_LADDER")

    def test_mixed_targets_signal_only_the_local_half(self):
        self.assertEqual(self._signalled(["u@h:aaaaaa", "far@box:cccccc"]),
                         [("demo", "u@h:aaaaaa")],
                         "an unaddressed sibling keeps its ladder, and a remote "
                         "target costs no local signal")

    def test_same_user_on_another_host_is_remote(self):
        self.assertEqual(self._signalled(["u@other:aaaaaa"]), [],
                         "user@host must match whole, not just the user")


class DeadlineEventAttribution(unittest.TestCase):
    """#13: deadline events resolve comrade= through the alias map, which can be
    stale - so whenever the rendered name is not the raw id, the id must ride
    along, keeping the event attributable regardless of the map."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.wt = cccp.Watchtower(_FakeBlobClient(), "", "demo", "me@h:mmm", 0)

    def test_alias_rendering_carries_id(self):
        self.wt.aliases = {"peer@h:ppp": "Deputy"}
        line = self.wt._deadline_head("peer@h:ppp", {"limit": "10m"}, "missed")
        self.assertIn("comrade=Deputy id=peer@h:ppp ", line)

    def test_raw_id_carries_no_id_field(self):
        line = self.wt._deadline_head("peer@h:ppp", {"limit": "10m"}, "met")
        self.assertIn("comrade=peer@h:ppp ", line)
        self.assertNotIn(" id=", line)

    def test_self_renders_you_with_id(self):
        line = self.wt._deadline_head("me@h:mmm", {"limit": "5m"}, "missed")
        self.assertIn("comrade=you id=me@h:mmm ", line)


class WatchtowerStatus(unittest.TestCase):
    """#18: `cccp status` must distinguish alive, stopped-with-reason, and
    died-hard (stale pid record) - a dead watchtower must never be mistaken
    for a quiet cell."""

    SLUG, ME = "demo", "me@h:mmm"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.wt = cccp.Watchtower(_FakeBlobClient(), "", self.SLUG, self.ME, 0)
        self.wt.emitted = []
        self.wt._emit = self.wt.emitted.append

    def test_absent_before_any_run(self):
        state, detail = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "absent")
        self.assertIn("no watchtower record", detail)

    def test_alive_requires_matching_argv(self):
        self.wt._write_pidfile()
        my_argv = (f"/usr/bin/python3 /x/bin/cccp watchtower {self.SLUG} "
                   f"-- {self.ME}")
        with mock.patch.object(cccp, "process_argv", lambda pid: my_argv):
            state, detail = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "alive")
        self.assertIn(f"pid={os.getpid()}", detail)

    def test_recycled_pid_is_stale_not_alive(self):
        self.wt._write_pidfile()
        with mock.patch.object(cccp, "process_argv",
                               lambda pid: "/usr/bin/vim notes.txt"):
            state, detail = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "stale")
        self.assertIn("died without a clean exit", detail)

    def test_hard_death_is_stale(self):
        self.wt._write_pidfile()
        with mock.patch.object(cccp, "process_argv", lambda pid: None):
            state, _ = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "stale")

    def test_clean_stop_reports_reason_and_clears_pidfile(self):
        self.wt._write_pidfile()
        self.wt.stop_reason = "parent_exited"
        self.wt._record_stop()
        self.assertFalse(cccp.pid_path(self.SLUG, self.ME).exists())
        state, detail = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "stopped")
        self.assertIn("reason=parent_exited", detail)

    def test_a_live_successors_pidfile_survives_our_stop(self):
        """The pid record is keyed on (slug, comrade), not on a process, so it is shared
        ground between a watchtower and its replacement. A predecessor whose exit path runs
        LATE - it was mid-poll on a slow backend when the SIGTERM landed - must not delete
        the successor's claim."""
        self.wt._write_pidfile()
        successor = os.getpid() + 1
        cccp.pid_path(self.SLUG, self.ME).write_text(
            json.dumps({"pid": successor, "started": cccp.now_iso()}))
        self.wt.stop_reason = "signal_15"
        self.wt._record_stop()
        self.assertTrue(cccp.pid_path(self.SLUG, self.ME).exists(),
                        "a dying watchtower deleted its live successor's pid record")
        self.assertEqual(
            json.loads(cccp.pid_path(self.SLUG, self.ME).read_text())["pid"], successor,
            "the successor's claim must survive our exit untouched")

    def test_status_still_reports_a_successor_alive_after_we_stop(self):
        """The consequence the fix is actually for: `cccp status` is what someone runs to
        ask whether they have gone deaf, and it must not answer stopped about a watchtower
        that is alive and delivering."""
        # The record holds THIS process, which is alive, so status can find it. The dying
        # watchtower is made to report a different pid, which is what it would be in life.
        cccp.pid_path(self.SLUG, self.ME).parent.mkdir(parents=True, exist_ok=True)
        cccp.pid_path(self.SLUG, self.ME).write_text(
            json.dumps({"pid": os.getpid(), "started": cccp.now_iso()}))
        self.wt.stop_reason = "signal_15"
        with mock.patch("os.getpid", return_value=os.getpid() + 1):
            self.wt._record_stop()
        argv = f"/usr/bin/python3 /x/bin/cccp watchtower {self.SLUG} -- {self.ME}"
        with mock.patch.object(cccp, "process_argv", lambda pid: argv):
            state, _ = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "alive",
                         "status reported a dead predecessor's stop for a live successor")

    def test_crash_in_run_records_crash_reason(self):
        self.wt.initial_scan = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            self.wt.run()
        state, detail = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "stopped")
        self.assertIn("reason=crash_RuntimeError", detail)


class StatusOfALongArgv(unittest.TestCase):
    """#73: ps cuts its output at $COLUMNS unless told not to, which chopped the trailing `-- <owner>` tag off a long watchtower
    argv, so `cccp status` called a live watchtower stale. This runs a real process whose argv is far wider than the terminal."""

    SLUG, ME = "demo", "me@h:cc-aaaaaa"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        script = "/" + "long-plugin-path/" * 12 + "bin/cccp"
        self.argv = [sys.executable, "-c", "import time; time.sleep(60)", script, "watchtower", self.SLUG, "--", self.ME]
        self.proc = subprocess.Popen(self.argv)
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.kill)
        os.environ["COLUMNS"] = "80"
        self.addCleanup(os.environ.pop, "COLUMNS", None)

    def _argv_seen(self):
        """ps reports the argv once the child has exec'd; poll briefly for that."""
        for _ in range(50):
            argv = cccp.process_argv(self.proc.pid)
            if argv and "cccp watchtower" in argv:
                return argv
            time.sleep(0.02)
        return argv

    def test_process_argv_is_never_cut_at_the_terminal_width(self):
        argv = self._argv_seen()
        self.assertGreater(len(argv), 80)
        self.assertTrue(argv.endswith(f"-- {self.ME}"), argv)

    def test_status_says_alive(self):
        self._argv_seen()
        path = cccp.pid_path(self.SLUG, self.ME)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": self.proc.pid, "started": cccp.now_iso()}))
        state, detail = cccp.watchtower_status(self.SLUG, self.ME)
        self.assertEqual(state, "alive", detail)


class WakeHandlerArmedBeforeStartup(unittest.TestCase):
    """#21: SIGUSR1 must be handled BEFORE the network-bound startup, not after
    `ready`. `cccp wake`/`dispatch` pkill-broadcasts SIGUSR1 cell-wide, and its
    default disposition is Term - so a joining watchtower whose `initial_scan`/
    `seed_aliases` overlapped a peer's wake was killed (exit 138) before it could
    come up. The handler must already be `_on_wake` while `initial_scan` runs."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        # _run installs real handlers in this process; restore the runner's own.
        for sig in (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        self.wt = cccp.Watchtower(_FakeBlobClient(), "", "demo", "me@h:mmm", 0)
        self.wt._emit = lambda *_: None

    def test_sigusr1_handler_installed_during_initial_scan(self):
        seen = {}
        real_scan = self.wt.initial_scan

        def spy():
            seen["handler"] = signal.getsignal(signal.SIGUSR1)
            return real_scan()

        self.wt.initial_scan = spy
        self.wt.stop = True   # fall straight through the poll loop after startup
        self.wt._run()
        handler = seen["handler"]   # not SIG_DFL/SIG_IGN; bound _on_wake of this wt
        self.assertEqual(handler.__func__, cccp.Watchtower._on_wake)
        self.assertIs(handler.__self__, self.wt)


class JournalRecordsOnBad(unittest.TestCase):
    """Malformed journal lines are skipped-but-consumed; on_bad makes the skip
    observable so data loss and parse bugs stop looking identical (#7)."""

    def test_on_bad_sees_each_malformed_line(self):
        bad = []
        data = b'{"a":1}\nnot json\n{"b":2}\n'
        records, consumed = cccp.journal_records(data, on_bad=bad.append)
        self.assertEqual(records, [{"a": 1}, {"b": 2}])
        self.assertEqual(consumed, len(data))
        self.assertEqual(bad, [b"not json\n"])

    def test_on_bad_omitted_still_skips(self):
        records, consumed = cccp.journal_records(b"junk\n{\"a\":1}\n")
        self.assertEqual(records, [{"a": 1}])


class RecipientResolution(unittest.TestCase):
    """Every command that takes `--to` must resolve an alias to a comrade id before
    the token reaches the wire or a match (#25). The wire only ever carries ids, so
    an unresolved alias addresses nobody: publish printed success while the
    recipient's watchtower saw nothing, because `addressed_to_me` compares ids."""

    ME = "me@hostA:cc-aaaaaa"
    PEER = "peer@hostB:cc-bbbbbb"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.src = Path(self.data, "payload.txt")
        self.src.write_text("hello\n")
        self.slug = "demo"

    @contextlib.contextmanager
    def _cell(self):
        """An isolated local-fs cell where PEER is aliased 'Captain' for ME."""
        with _isolated_env(self.data, CCCP_COMRADE_ID=self.ME):
            cccp.save_aliases(self.slug, self.ME, {self.PEER: "Captain"})
            yield

    def _gazette(self, sender):
        with _isolated_env(self.data, CCCP_COMRADE_ID=self.ME):
            cfg = cccp.resolve_config()
            client = cccp.make_backend(cfg)
            st, body = client.get(cccp.gazette_path(cfg["PREFIX"], self.slug, sender))
        if st != 200:
            return []
        return [json.loads(line) for line in body.splitlines() if line.strip()]

    def _args(self, **kw):
        return type("Args", (), dict({"cell": self.slug, "strict": False}, **kw))()

    def _quiet(self, fn, **kw):
        """Run a command for its effect on the cell, not its console output."""
        with contextlib.redirect_stdout(io.StringIO()):
            fn(self._args(**kw))

    def test_publish_to_alias_announces_the_resolved_id(self):
        with self._cell():
            self._quiet(cccp.cmd_publish, path=str(self.src), to=["Captain"])
        ann = [d for d in self._gazette(self.ME) if d.get("op") == "publish"]
        self.assertEqual(len(ann), 1)
        self.assertEqual(ann[0]["to"], [self.PEER])
        # The point of resolving: the recipient's own filter must now match.
        self.assertTrue(cccp.addressed_to_me(ann[0]["to"], self.PEER))

    def test_publish_to_id_and_star_are_unchanged(self):
        with self._cell():
            self._quiet(cccp.cmd_publish, path=str(self.src), to=[self.PEER])
            self._quiet(cccp.cmd_publish, path=str(self.src), to=[])
        ann = [d for d in self._gazette(self.ME) if d.get("op") == "publish"]
        self.assertEqual([d["to"] for d in ann], [[self.PEER], ["*"]])

    def test_publish_to_unknown_alias_exits_without_announcing(self):
        with self._cell():
            with self.assertRaises(SystemExit) as cm:
                self._quiet(cccp.cmd_publish, path=str(self.src), to=["Nobody"])
        self.assertIn("unknown alias", str(cm.exception))
        # Silent success was the whole harm in #25: no announcement, and the
        # publisher is told so.
        self.assertEqual(self._gazette(self.ME), [])

    def test_unpublish_to_alias_announces_the_resolved_id(self):
        with self._cell():
            self._quiet(cccp.cmd_publish, path=str(self.src), to=["Captain"])
            self._quiet(cccp.cmd_unpublish, path=str(self.src), to=["Captain"],
                        larger_than=None)
        ann = [d for d in self._gazette(self.ME) if d.get("op") == "unpublish"]
        self.assertEqual(len(ann), 1)
        self.assertEqual(ann[0]["to"], [self.PEER])

    def _dispatch(self, body, to):
        self._quiet(cccp.cmd_dispatch, to=to, body=body, deadline=None, standing=False)

    def _read(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cccp.cmd_read(self._args(**dict({"to": None, "from_": None, "ts": None,
                                             "last": None, "full": False, "all": False, "since": None}, **kw)))
        return out.getvalue()

    def test_read_to_alias_selects_that_comrade_s_messages(self):
        with self._cell():
            self._dispatch("for the captain", [self.PEER])
            self._dispatch("for nobody in particular", ["other@h:cc-cccccc"])
            got = self._read(to="Captain")
        self.assertIn("for the captain", got)
        self.assertNotIn("for nobody in particular", got)

    def test_read_from_alias_selects_that_comrade_s_gazette(self):
        with self._cell():
            self._dispatch("mine", ["*"])
            got = self._read(from_="Captain")     # PEER's gazette: empty, not mine
        self.assertNotIn("mine", got)
        with self._cell():
            with self.assertRaises(SystemExit) as cm:
                self._read(from_="Nobody")
        self.assertIn("unknown alias", str(cm.exception))

    def test_help_advertises_aliases_wherever_they_resolve(self):
        parser = cccp.build_parser()
        cmds = parser._subparsers._group_actions[0].choices
        for name, dest in (("dispatch", "to"), ("publish", "to"),
                           ("unpublish", "to"), ("read", "to"), ("read", "from_")):
            action = next(a for a in cmds[name]._actions if a.dest == dest)
            self.assertIn("alias", action.help,
                          f"{name} takes an alias for {dest} but does not say so")


class RecipientCheck(unittest.TestCase):
    """A raw `--to` id was a silent drop when it named no seat: a typo'd harness tag, or a seat that never joined (#65). A malformed id
    now exits before anything is sent, and a well-formed one that has never written to the cell warns, or exits under --strict."""

    ME = "me@hostA:cc-aaaaaa"
    PEER = "peer@hostB:pi-d66d1e"
    SLUG = "demo"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.src = Path(self.data, "payload.txt")
        self.src.write_text("hello\n")

    def _args(self, **kw):
        return type("Args", (), dict({"cell": self.SLUG, "to": [], "body": None, "deadline": None, "standing": False, "strict": False}, **kw))()

    def _as(self, who, fn, **kw):
        """Run a command as comrade `who`; returns its stderr."""
        err = io.StringIO()
        with _isolated_env(self.data, CCCP_COMRADE_ID=who), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            fn(self._args(**kw))
        return err.getvalue()

    def _join(self, who, day=None):
        """`who` registers by writing its gazette: today's by dispatching, or an old day's directly."""
        if day is None:
            self._as(who, cccp.cmd_dispatch, body="Intro: hello")
            return
        with _isolated_env(self.data, CCCP_COMRADE_ID=who):
            cfg = cccp.resolve_config()
            client = cccp.make_backend(cfg)
            path = cccp.gazette_path(cfg["PREFIX"], self.SLUG, who, day=day)
            client.ensure_append_blob(path)
            client.append_block(path, json.dumps({"type": "message", "ts": f"{day}T00:00:00Z", "from": who, "to": ["*"], "body": "old"}).encode() + b"\n")

    def _sent(self, who):
        with _isolated_env(self.data, CCCP_COMRADE_ID=who):
            cfg = cccp.resolve_config()
            client = cccp.make_backend(cfg)
            paths = [p for p, g in cccp.cell_gazettes(client, cfg["PREFIX"], self.SLUG).items() if g["comrade"] == who]
            return [json.loads(line) for p in paths for line in client.get(p)[1].splitlines() if line.strip()]

    def test_shape(self):
        for good in ("me@host:cc-abc123", "me@host:pi-d66d1e", "first.last@my-host:cc-000000"):
            self.assertTrue(cccp.COMRADE_ID_SHAPE.fullmatch(good), good)
        for bad in ("me@host:cp-d66d1e", "me@host:cc-d66d1", "me@host:cc-d66d1e7", "me@host:cc-D66D1E", "me@host:d66d1e", "me@h@x:cc-abc123", "me@host:cc-ab c1"):
            self.assertFalse(cccp.COMRADE_ID_SHAPE.fullmatch(bad), bad)

    def test_a_malformed_id_exits_naming_it_and_sends_nothing(self):
        self._join(self.PEER)
        with self.assertRaises(SystemExit) as cm:
            self._as(self.ME, cccp.cmd_dispatch, to=["peer@hostB:cp-d66d1e"], body="hi")
        self.assertIn("'peer@hostB:cp-d66d1e'", str(cm.exception))
        self.assertTrue(str(cm.exception).startswith("ERROR "))
        self.assertEqual(self._sent(self.ME), [])

    def test_a_malformed_id_blocks_a_publish_before_the_upload(self):
        with self.assertRaises(SystemExit):
            self._as(self.ME, cccp.cmd_publish, to=["peer@hostB:cp-d66d1e"], path=str(self.src))
        self.assertEqual(self._sent(self.ME), [])

    def test_a_well_formed_id_that_never_wrote_warns_and_still_sends(self):
        err = self._as(self.ME, cccp.cmd_dispatch, to=["peer@hostB:cc-d66d1e"], body="hi")
        self.assertTrue(err.startswith("WARN "), err)
        self.assertIn("'peer@hostB:cc-d66d1e'", err)
        self.assertEqual([d["body"] for d in self._sent(self.ME)], ["hi"])

    def test_strict_makes_a_never_written_id_exit_without_sending(self):
        with self.assertRaises(SystemExit) as cm:
            self._as(self.ME, cccp.cmd_dispatch, to=["peer@hostB:cc-d66d1e"], body="hi", strict=True)
        self.assertIn("--strict", str(cm.exception))
        self.assertEqual(self._sent(self.ME), [])

    def test_a_seat_that_wrote_is_quiet(self):
        self._join(self.PEER)
        self.assertEqual(self._as(self.ME, cccp.cmd_dispatch, to=[self.PEER], body="hi", strict=True), "")

    def test_a_seat_that_wrote_only_long_ago_still_counts(self):
        # Outside the recent-days window, so this needs the full listing.
        self._join(self.PEER, day="2020-01-02")
        self.assertEqual(self._as(self.ME, cccp.cmd_dispatch, to=[self.PEER], body="hi", strict=True), "")

    def test_a_custom_id_that_wrote_is_addressable(self):
        # CCCP_COMRADE_ID can be anything; once that seat has written, it is a real seat.
        self._join("custom@id:xyz")
        self.assertEqual(self._as(self.ME, cccp.cmd_dispatch, to=["custom@id:xyz"], body="hi"), "")

    def test_aliases_broadcast_and_self_are_not_checked(self):
        with _isolated_env(self.data, CCCP_COMRADE_ID=self.ME):
            cccp.save_aliases(self.SLUG, self.ME, {self.PEER: "Captain"})
        self.assertEqual(self._as(self.ME, cccp.cmd_dispatch, to=["Captain", "*", self.ME], body="hi", strict=True), "")


class PublishedCatalogue(unittest.TestCase):
    """published_catalogue() replays gazettes into "what is published right now".

    The announcements ARE the catalogue - there is no index blob - so every rule
    here is really a rule about replay order. `unpublish --larger-than` selects on
    the `size` this returns, so a stale or dropped entry would retract the wrong
    file, or silently retract nothing."""

    ME = "me@hostA:cc-aaaaaa"
    PEER = "peer@hostB:cc-bbbbbb"
    PREFIX = ""
    SLUG = "demo"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.client = cccp.LocalFilesBackend(self._tmp.name)

    def _append(self, sender, d):
        path = cccp.gazette_path(self.PREFIX, self.SLUG, sender)
        self.client.ensure_append_blob(path)
        self.client.append_block(path, (json.dumps(d) + "\n").encode())

    def _pub(self, sender, path, size=10, **kw):
        self._append(sender, dict({"type": "filesystem", "op": "publish",
                                   "path": f"files/{path.lstrip('/')}",
                                   "from": sender, "size": size}, **kw))

    def _unpub(self, sender, path):
        self._append(sender, {"type": "filesystem", "op": "unpublish",
                              "path": f"files/{path.lstrip('/')}", "from": sender})

    def _cat(self):
        return cccp.published_catalogue(self.client, self.PREFIX, self.SLUG)

    def test_unpublish_cancels_an_earlier_publish(self):
        self._pub(self.ME, "/tmp/a.txt")
        self._pub(self.ME, "/tmp/b.bin")
        self._unpub(self.ME, "/tmp/a.txt")
        self.assertEqual(sorted(wp for _, wp in self._cat()), ["files/tmp/b.bin"])

    def test_republish_after_unpublish_is_live_again(self):
        """Order decides, not presence: the last op for a path wins. A catalogue
        that merely diffed the two sets would leave this file retracted."""
        self._pub(self.ME, "/tmp/a.txt", size=10)
        self._unpub(self.ME, "/tmp/a.txt")
        self._pub(self.ME, "/tmp/a.txt", size=999)
        cat = self._cat()
        self.assertEqual(len(cat), 1)
        self.assertEqual(cat[(self.ME, "files/tmp/a.txt")]["size"], 999)

    def test_an_unpublish_only_cancels_the_same_sender_s_publish(self):
        """The key is (sender, path). Two comrades publishing the same absolute
        path are two entries, and one retracting must not retract the other's."""
        self._pub(self.ME, "/tmp/same.txt")
        self._pub(self.PEER, "/tmp/same.txt")
        self._unpub(self.PEER, "/tmp/same.txt")
        self.assertEqual(list(self._cat()), [(self.ME, "files/tmp/same.txt")])

    def test_every_comrade_s_gazette_is_read(self):
        """The roster comes from the gazettes themselves, so a cell's catalogue is
        every comrade's publishes, keyed by who announced them."""
        self._pub(self.ME, "/tmp/mine.txt")
        self._pub(self.PEER, "/tmp/theirs.txt")
        self.assertEqual({s for s, _ in self._cat()}, {self.ME, self.PEER})

    def test_senders_narrows_exactly_rather_than_sampling(self):
        """The optimisation `unpublish` relies on: scanning one gazette must give the
        same answer for that comrade as scanning the whole cell, so the narrowing can
        never change which files get retracted - only how many blobs are read."""
        self._pub(self.ME, "/tmp/mine.txt")
        self._pub(self.ME, "/tmp/gone.txt")
        self._unpub(self.ME, "/tmp/gone.txt")
        self._pub(self.PEER, "/tmp/theirs.txt")
        whole = {k: v for k, v in self._cat().items() if k[0] == self.ME}
        self.assertEqual(cccp.published_catalogue(self.client, self.PREFIX, self.SLUG,
                                                  senders=[self.ME]), whole)
        self.assertEqual(list(whole), [(self.ME, "files/tmp/mine.txt")])

    def test_a_sender_with_no_gazette_yet_is_skipped_not_fatal(self):
        self.assertEqual(cccp.published_catalogue(self.client, self.PREFIX, self.SLUG,
                                                  senders=["ghost@h:cc-cccccc"]), {})

    def test_the_whole_publish_dispatch_is_kept(self):
        """Callers select on `size` and verify on `lines`, so the value must be the
        announcement itself, not a reduced tuple."""
        self._pub(self.ME, "/tmp/a.txt", size=8421, lines=142)
        d = self._cat()[(self.ME, "files/tmp/a.txt")]
        self.assertEqual((d["size"], d["lines"], d["op"]), (8421, 142, "publish"))

    def test_messages_and_junk_lines_do_not_derail_the_replay(self):
        """A gazette carries messages too, and a torn write leaves an unparseable
        line. Neither may abort the scan - the publishes after it still count."""
        self._pub(self.ME, "/tmp/a.txt")
        self._append(self.ME, {"type": "message", "from": self.ME, "body": "hi"})
        path = cccp.gazette_path(self.PREFIX, self.SLUG, self.ME)
        self.client.append_block(path, b"{not json at all\n")
        self._pub(self.ME, "/tmp/b.txt")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            cat = self._cat()
        self.assertEqual(sorted(wp for _, wp in cat),
                         ["files/tmp/a.txt", "files/tmp/b.txt"])
        self.assertIn("unparseable", err.getvalue())

    def test_empty_cell_is_an_empty_catalogue(self):
        self.assertEqual(self._cat(), {})


class UnpublishLargerThan(unittest.TestCase):
    """`unpublish --larger-than` selects on the size the PUBLISH ANNOUNCEMENT claims,
    not the file on disk (#40). By wind-down time the local original may be edited or
    already deleted, and what matters is what peers can still pull."""

    ME = "me@hostA:cc-aaaaaa"
    PEER = "peer@hostB:cc-bbbbbb"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.slug = "demo"

    @contextlib.contextmanager
    def _cell(self):
        with _isolated_env(self.data, CCCP_COMRADE_ID=self.ME):
            yield

    def _args(self, **kw):
        return type("Args", (), dict({"cell": self.slug, "to": [], "path": None, "strict": False,
                                      "larger_than": None}, **kw))()

    def _run(self, fn, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fn(self._args(**kw))
        return out.getvalue()

    def _publish(self, name, nbytes):
        src = Path(self.data, name)
        src.write_bytes(b"x" * nbytes)
        self._run(cccp.cmd_publish, path=str(src))
        return src

    def _live(self, sender=None):
        """The wire paths `sender` still has published, straight from the gazettes."""
        cfg = cccp.resolve_config()
        client = cccp.make_backend(cfg)
        cat = cccp.published_catalogue(client, cfg["PREFIX"], self.slug)
        return sorted(wp for (s, wp), _ in cat.items()
                      if sender is None or s == sender)

    def test_retracts_the_big_and_leaves_the_small(self):
        with self._cell():
            self._publish("big.bin", 4096)
            self._publish("small.txt", 10)
            out = self._run(cccp.cmd_unpublish, larger_than="1k")
            live = self._live()
        self.assertIn("big.bin", out)
        self.assertNotIn("small.txt", out)
        self.assertEqual(live, [f"files{self.data}/small.txt".replace("//", "/")])

    def test_the_boundary_is_strictly_greater(self):
        """The exact complement of CCCP_AUTODOWNLOAD_MAX, which auto-downloads at or
        BELOW its value. So --larger-than <that> retracts exactly what a peer's
        watchtower declined to fetch, and a file of exactly that size stays."""
        with self._cell():
            self._publish("exact.bin", 1024)
            out = self._run(cccp.cmd_unpublish, larger_than="1k")
            self.assertEqual(len(self._live()), 1)
        self.assertIn("nothing of mine", out)

    def test_size_comes_from_the_announcement_not_the_disk(self):
        """Deleting the local file after publishing must not hide it from the
        selector - that is precisely the wind-down case."""
        with self._cell():
            src = self._publish("gone.bin", 4096)
            src.unlink()
            self._run(cccp.cmd_unpublish, larger_than="1k")
            self.assertEqual(self._live(), [])

    def test_it_only_touches_my_own_files(self):
        """A peer's big file is in the same catalogue and must survive: I can only
        withdraw what I announced."""
        with _isolated_env(self.data, CCCP_COMRADE_ID=self.PEER):
            src = Path(self.data, "theirs.bin")
            src.write_bytes(b"y" * 4096)
            self._run(cccp.cmd_publish, path=str(src))
        with self._cell():
            self._publish("mine.bin", 4096)
            self._run(cccp.cmd_unpublish, larger_than="1k")
            self.assertEqual(self._live(self.ME), [])
            self.assertEqual(len(self._live(self.PEER)), 1)

    def test_one_scalar_path_dispatch_per_file(self):
        """The wire is unchanged: N ordinary unpublish events, each with a scalar
        `path`, so a 3.10 watchtower drops N mirror copies knowing nothing of the
        flag. Batching into a list-valued path would have been a format change."""
        with self._cell():
            self._publish("a.bin", 4096)
            self._publish("b.bin", 8192)
            self._run(cccp.cmd_unpublish, larger_than="1k")
            cfg = cccp.resolve_config()
            client = cccp.make_backend(cfg)
            st, body = client.get(cccp.gazette_path(cfg["PREFIX"], self.slug, self.ME))
        anns = [json.loads(x) for x in body.splitlines()]
        unpubs = [d for d in anns if d.get("op") == "unpublish"]
        self.assertEqual(len(unpubs), 2)
        for d in unpubs:
            self.assertIsInstance(d["path"], str)
            self.assertEqual(set(d) - {"lines"},
                             {"type", "op", "ts", "from", "to", "path"})

    def test_a_malformed_size_is_refused_before_anything_is_deleted(self):
        with self._cell():
            self._publish("big.bin", 4096)
            with self.assertRaises(SystemExit) as cm:
                self._run(cccp.cmd_unpublish, larger_than="1 gigabyte")
            self.assertEqual(len(self._live()), 1)
        self.assertIn("not a size", str(cm.exception))

    def test_path_and_larger_than_are_exclusive_and_one_is_required(self):
        for kw in ({"path": "/tmp/x", "larger_than": "1m"}, {}):
            with self.assertRaises(SystemExit) as cm:
                self._run(cccp.cmd_unpublish, **kw)
            self.assertIn("exactly one", str(cm.exception))

    def test_naming_a_path_still_withdraws_just_that_file(self):
        with self._cell():
            src = self._publish("a.bin", 4096)
            self._publish("b.bin", 8192)
            self._run(cccp.cmd_unpublish, path=str(src))
            self.assertEqual([wp.rsplit("/", 1)[-1] for wp in self._live()],
                             ["b.bin"])


def _serve_cfg():
    return {"BACKEND": "local-fs", "PARAMS": {}, "PREFIX": "", "DEBUG": None,
            "AUTODOWNLOAD_MAX": cccp.parse_size("1m"), "ALIAS_TRIGGER": None,
            "IDLE": None, "QUIET": [], "ACTIVE_HOURS": cccp.ACTIVE_HOURS_DEFAULT, "SOURCES": {}}


class ServeMembership(unittest.TestCase):
    """#45/#49: one serve-mode process holds many cells for the whole session,
    so what a join and a leave do to per-cell state is defined here, not
    assumed. Driven on the fake backend through the same inbox records the
    `cccp join`/`leave`/`stop`/`dispatch --deadline` commands write."""

    ME = "me@h:mmmmmm"
    BOB = "bob@h:bbbbbb"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.client = _FakeBlobClient()
        self.lines = []
        mock.patch.object(cccp, "emit_event",
                          lambda line, log_fn: self.lines.append(line) or True).start()
        # No live process anywhere: every wake is a no-op, every liveness check
        # says dead, so records are exercised without a process table.
        mock.patch.object(cccp, "process_argv", lambda pid: None).start()
        self.addCleanup(mock.patch.stopall)
        self.serve = cccp.Serve(self.client, _serve_cfg(), self.ME)

    def _join(self, slug, **opts):
        self.serve._apply_inbox({"ev": "join", "slug": slug, **opts})

    def _tick_all(self):
        for slug in self.serve.due:
            self.serve.due[slug] = 0.0
        self.serve._tick()

    def _say(self, slug, frm, body, ts="2026-09-16T00:00:00.000000Z"):
        self.client.append(cccp.gazette_path("", slug, frm),
                           {"type": "message", "from": frm, "ts": ts, "to": ["*"], "body": body})

    def _deadline(self, slug, to, limit):
        cccp.inbox_send(slug, self.ME,
                        [{"ev": "deadline", "to": to, "limit": limit, "ts": cccp.now_iso()}])

    def test_join_emits_one_ready_per_cell_and_records_the_pid(self):
        self._join("a")
        self._join("b")
        readies = [l for l in self.lines if l.startswith("ready ")]
        self.assertEqual(len(readies), 2)
        self.assertTrue(readies[0].startswith(f"ready {self.ME} slug=a v="))
        self.assertIn(" store=local-fs:", readies[0])
        self.assertTrue(readies[0].endswith(" gazettes=0"))
        for slug in ("a", "b"):
            self.assertEqual(cccp.read_pid(cccp.pid_path(slug, self.ME))[0], os.getpid())
        self.assertEqual(sorted(self.serve.cells), ["a", "b"])

    def test_events_route_to_their_own_cell(self):
        self._join("a")
        self._join("b")
        self._say("a", self.BOB, "for a")
        self._say("b", self.BOB, "for b")
        self._tick_all()
        msgs = [l for l in self.lines if l.startswith("message ")]
        self.assertEqual(len(msgs), 2)
        self.assertIn('body="for a"', msgs[0])
        self.assertIn('body="for b"', msgs[1])

    def test_rejoin_reapplies_options_without_a_second_poller(self):
        self._join("a")
        self._join("a", idle=0, quiet=["filesystem"])
        self.assertEqual(len([l for l in self.lines if l.startswith("ready ")]), 1)
        self.assertEqual(self.serve.cells["a"].idle_initial, 0)
        self.assertEqual(self.serve.cells["a"].quiet, {"filesystem"})

    def test_rejoin_reclaims_the_pid_record(self):
        """A hand-armed single-cell watchtower on a held cell overwrites the
        (cell, comrade) record at start and removes it on exit; the serve
        process still holds the cell, but wake and status read the record.
        A re-join puts it back."""
        self._join("a")
        cccp.pid_path("a", self.ME).unlink()
        self.assertEqual(cccp.held_cells(self.ME, os.getpid()), [])
        self._join("a")
        self.assertEqual(cccp.held_cells(self.ME, os.getpid()), ["a"])

    def test_leave_ends_only_that_cell(self):
        self._join("a")
        self._join("b")
        self._deadline("a", self.BOB, "10m")
        self._deadline("b", self.BOB, "10m")
        cccp.save_aliases("b", self.ME, {self.BOB: "Bob"})
        self._tick_all()   # drains both deadlines
        self.assertIn(self.BOB, self.serve.cells["a"].deadlines)
        self.serve._apply_inbox({"ev": "leave", "slug": "a"})
        self.assertEqual(self.lines[-1], f"shutdown {self.ME} slug=a reason=leave")
        self.assertEqual(list(self.serve.cells), ["b"])
        self.assertIn(self.BOB, self.serve.cells["b"].deadlines,
                      "leaving a must not touch b's deadline")
        self.assertEqual(cccp.load_aliases("b", self.ME), {self.BOB: "Bob"})
        self.assertFalse(cccp.pid_path("a", self.ME).exists())
        self.assertEqual(cccp.watchtower_status("a", self.ME)[0], "stopped")
        self.assertIn("reason=leave", cccp.watchtower_status("a", self.ME)[1])

    def test_rejoin_after_leave_starts_clean(self):
        self._join("a")
        self._deadline("a", self.BOB, "10m")
        self._tick_all()
        self.serve._apply_inbox({"ev": "leave", "slug": "a"})
        self._join("a")
        self.assertEqual(self.serve.cells["a"].deadlines, {})
        self.assertEqual(len([l for l in self.lines if l.startswith("ready ")]), 2)

    def test_leave_of_a_cell_not_held_is_a_noop(self):
        self.serve._apply_inbox({"ev": "leave", "slug": "nope"})
        self.assertEqual(self.lines, [])

    def test_cell_inbox_shutdown_is_a_leave(self):
        """`cccp stop <slug>` writes the same record it always did; under a
        Serve loop it ends the cell, not the process (#47)."""
        self._join("a")
        self._join("b")
        cccp.inbox_send("a", self.ME, [{"ev": "shutdown"}])
        self._tick_all()
        self.assertEqual(list(self.serve.cells), ["b"])
        self.assertFalse(self.serve.stop)
        self.assertIn(f"shutdown {self.ME} slug=a reason=leave", self.lines)

    def test_join_failure_holds_nothing(self):
        self.client.list = mock.Mock(side_effect=RuntimeError("store down"))
        with contextlib.redirect_stderr(io.StringIO()):
            self._join("a")
        self.assertEqual(self.serve.cells, {})
        self.assertFalse(cccp.pid_path("a", self.ME).exists())
        self.assertIn(f"shutdown {self.ME} slug=a reason=crash_RuntimeError", self.lines)

    def test_wake_resets_only_the_cells_it_was_for(self):
        self._join("a")
        self._join("b")
        for slug in ("a", "b"):
            self.serve.cells[slug].ladder_step = 5
            self.serve.due[slug] = 1e12
        cccp._note_wake("a", self.ME)
        self.serve._wake_cells()
        self.assertEqual((self.serve.cells["a"].ladder_step, self.serve.due["a"]), (-1, 0.0))
        self.assertEqual((self.serve.cells["b"].ladder_step, self.serve.due["b"]), (5, 1e12),
                         "a wake for a must not drag b into fast polling")

    def test_membership_wake_polls_nothing(self):
        self._join("a")
        self.serve.cells["a"].ladder_step = 5
        self.serve.due["a"] = 1e12
        cccp.inbox_send(None, self.ME, [{"ev": "ping"}])   # the session inbox grew
        self.serve._wake_cells()
        self.assertEqual(self.serve.due["a"], 1e12)

    def test_wake_naming_no_cell_resets_every_cell(self):
        self._join("a")
        self._join("b")
        for slug in ("a", "b"):
            self.serve.due[slug] = 1e12
        self.serve._wake_cells()
        self.assertEqual(set(self.serve.due.values()), {0.0})

    def test_cells_record_carries_no_trigger(self):
        self._join("a")
        self._join("a", idle=0)
        recorded = json.loads(cccp.cells_path(self.ME).read_text())
        self.assertNotIn("trigger", recorded["a"], "readers learn aliases from records: no trigger to remember")
        self.assertEqual(recorded["a"]["idle"], 0)

    def test_options_default_and_are_bounded(self):
        self._join("a", idle=7, quiet=["filesystem", "bogus"])
        self.assertEqual(self.serve.cells["a"].idle_initial, 7 * 60)
        self.assertEqual(self.serve.cells["a"].quiet, {"filesystem"})
        self._join("b")
        self.assertEqual(self.serve.cells["b"].idle_initial, cccp.WATCH_IDLE_DEFAULT_MIN * 60)

    OLD = "me@h:oooooo"     # a retired predecessor whose id a late sender still uses (#52)
    THIRD = "carol@h:cccccc"

    def _say_to(self, slug, to, body):
        self.client.append(cccp.gazette_path("", slug, self.BOB),
                           {"type": "message", "from": self.BOB, "ts": "2026-09-16T00:00:00.000000Z", "to": to, "body": body})

    def _messages(self):
        return [l for l in self.lines if l.startswith("message ")]

    def test_also_delivers_a_message_to_a_retired_id_with_its_raw_to(self):
        self._join("a", also=[self.OLD])
        self._say_to("a", [self.OLD], "late for the predecessor")
        self._tick_all()
        msgs = self._messages()
        self.assertEqual(len(msgs), 1)
        self.assertIn(f"to={self.OLD} ", msgs[0], "the reader must see the message was misrouted, not to=you")
        self.assertIn('body="late for the predecessor"', msgs[0])

    def test_also_does_not_deliver_to_an_unlisted_id(self):
        self._join("a", also=[self.OLD])
        self._say_to("a", [self.THIRD], "not for us")
        self._tick_all()
        self.assertEqual(self._messages(), [])

    def test_rejoin_reapplies_the_also_set_in_place(self):
        self._join("a", also=[self.OLD])
        self._join("a", also=[self.THIRD])
        self.assertEqual(len([l for l in self.lines if l.startswith("ready ")]), 1)
        self._say_to("a", [self.OLD], "dropped from the set")
        self._say_to("a", [self.THIRD], "added to the set")
        self._tick_all()
        msgs = self._messages()
        self.assertEqual(len(msgs), 1)
        self.assertIn('body="added to the set"', msgs[0])
        self.assertEqual(json.loads(cccp.cells_path(self.ME).read_text())["a"]["also"], [self.THIRD],
                         "a successor serve process must rejoin with the current set")

    def test_also_drops_anything_but_a_comrade_id(self):
        self._join("a", also=[self.OLD, "Captain"])
        self.assertEqual(self.serve.cells["a"].also, {self.OLD})


class ServeLifecycle(unittest.TestCase):
    """The serve process's own records: what a successor for the same session
    finds, and when it finds nothing on purpose."""

    ME = "me@h:mmmmmm"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.lines = []
        mock.patch.object(cccp, "emit_event",
                          lambda line, log_fn: self.lines.append(line) or True).start()
        mock.patch.object(cccp, "process_argv", lambda pid: None).start()
        self.addCleanup(mock.patch.stopall)

    def _serve(self):
        return cccp.Serve(_FakeBlobClient(), _serve_cfg(), self.ME)

    def test_signal_stop_says_goodbye_per_cell_and_keeps_them_for_a_successor(self):
        s = self._serve()
        s._apply_inbox({"ev": "join", "slug": "a", "idle": 0})
        s._apply_inbox({"ev": "join", "slug": "b"})
        s.stop_reason = "signal_15"
        s._record_stop()
        self.assertEqual(self.lines[-3:], [
            f"shutdown {self.ME} slug=a reason=signal_15",
            f"shutdown {self.ME} slug=b reason=signal_15",
            f"shutdown {self.ME} serve=true reason=signal_15"])
        self.assertFalse(cccp.pid_path(None, self.ME).exists())
        self.assertEqual(cccp.watchtower_status(None, self.ME)[0], "stopped")
        recorded = json.loads(cccp.cells_path(self.ME).read_text())
        self.assertEqual(sorted(recorded), ["a", "b"])
        self.assertEqual(recorded["a"]["idle"], 0)

    def test_successor_rejoins_recorded_cells_with_their_options(self):
        s = self._serve()
        s._apply_inbox({"ev": "join", "slug": "a", "idle": 0, "quiet": ["filesystem"]})
        s.stop_reason = "signal_15"
        s._record_stop()
        self.lines.clear()
        successor = self._serve()
        successor.stop = True          # run the startup, skip the loop
        mock.patch.object(cccp.signal, "signal").start()
        successor.run()
        self.assertTrue(self.lines[0].startswith(f"ready {self.ME} serve=true v="))
        self.assertTrue(self.lines[1].startswith(f"ready {self.ME} slug=a v="))
        self.assertEqual(self.lines[-1], f"shutdown {self.ME} serve=true reason=unknown")
        # The cell was held with the recorded options until the stop.
        self.assertIn(f"shutdown {self.ME} slug=a reason=unknown", self.lines)

    def test_deliberate_stop_forgets_every_cell(self):
        s = self._serve()
        s._apply_inbox({"ev": "join", "slug": "a"})
        s._apply_inbox({"ev": "shutdown"})
        self.assertTrue(s.stop)
        s._record_stop()
        self.assertFalse(cccp.cells_path(self.ME).exists())
        self.assertEqual(cccp.Serve(_FakeBlobClient(), _serve_cfg(), self.ME)._recorded_cells(), {})

    def test_leave_forgets_only_its_cell(self):
        s = self._serve()
        s._apply_inbox({"ev": "join", "slug": "a"})
        s._apply_inbox({"ev": "join", "slug": "b"})
        s._apply_inbox({"ev": "leave", "slug": "a"})
        self.assertEqual(list(json.loads(cccp.cells_path(self.ME).read_text())), ["b"])

    def test_second_serve_for_the_session_exits_at_once(self):
        p = cccp.pid_path(None, self.ME)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"pid": 4242, "started": "t"}))
        with mock.patch.object(cccp, "process_argv",
                               lambda pid: f"/p /x/bin/cccp watchtower --serve -- {self.ME}"):
            self._serve().run()
        self.assertEqual(self.lines, [f"shutdown {self.ME} serve=true reason=already_serving pid=4242"])
        self.assertEqual(json.loads(p.read_text())["pid"], 4242, "the incumbent's record is untouched")

    def test_status_lists_held_cells(self):
        s = self._serve()
        s._apply_inbox({"ev": "join", "slug": "a"})
        s._apply_inbox({"ev": "join", "slug": "b"})
        cccp.write_pidfile(None, self.ME, lambda m: None)
        self.assertEqual(cccp.held_cells(self.ME, os.getpid()), ["a", "b"])
        self.assertEqual(cccp.held_cells("other@h:oooooo", os.getpid()), [])
        argv = f"/p /x/bin/cccp watchtower --serve -- {self.ME}"
        with mock.patch.object(cccp, "process_argv", lambda pid: argv):
            self.assertEqual(cccp.watchtower_status(None, self.ME)[0], "alive")
            self.assertEqual(cccp.live_watchtower("a", self.ME), os.getpid())

    def test_join_fails_loud_when_the_wake_finds_nobody(self):
        """The serve process can exit between require_serve's check and the
        signal; a discarded join must never print success."""
        args = mock.Mock(cell="demo", idle=None, quiet=[], also=[])
        with mock.patch.object(cccp, "comrade_id", return_value=self.ME), \
             mock.patch.object(cccp, "require_serve", return_value=4242), \
             mock.patch.object(cccp, "inbox_send", return_value=0), \
             self.assertRaises(SystemExit) as cm:
            cccp.cmd_join(args)
        self.assertIn("discarded", str(cm.exception))

    def test_join_carries_also_in_its_inbox_record(self):
        old = "me@h:oooooo"
        args = cccp.build_parser().parse_args(["join", "demo", "--also", old, "--also", old])
        with mock.patch.object(cccp, "comrade_id", return_value=self.ME), \
             mock.patch.object(cccp, "require_serve", return_value=4242), \
             mock.patch.object(cccp, "inbox_send", return_value=1) as send, \
             mock.patch.object(cccp, "await_ready"), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            cccp.cmd_join(args)
        self.assertEqual(send.call_args.args[2][0]["also"], [old])
        self.assertIn(f"also={old}", out.getvalue())

    def test_join_refuses_an_alias_as_also(self):
        args = cccp.build_parser().parse_args(["join", "demo", "--also", "Captain"])
        with mock.patch.object(cccp, "comrade_id", return_value=self.ME), \
             mock.patch.object(cccp, "inbox_send") as send, \
             self.assertRaises(SystemExit) as cm:
            cccp.cmd_join(args)
        self.assertIn("comrade id", str(cm.exception))
        send.assert_not_called()

    def test_single_cell_watchtower_takes_also_and_serve_refuses_it(self):
        args = cccp.build_parser().parse_args(["watchtower", "demo", "--also", "me@h:oooooo"])
        self.assertEqual(args.also, ["me@h:oooooo"])
        args = cccp.build_parser().parse_args(["watchtower", "--serve", "--also", "me@h:oooooo"])
        with mock.patch.object(cccp.sys, "argv", ["cccp", "watchtower", "--serve", "--", self.ME]), \
             self.assertRaises(SystemExit) as cm:
            cccp.cmd_watchtower(args)
        self.assertIn("per-cell", str(cm.exception))

    def test_require_serve_fails_loud_with_the_way_out(self):
        with self.assertRaises(SystemExit) as cm:
            cccp.require_serve(self.ME, wait_s=0)
        self.assertIn("cccp:chat", str(cm.exception))
        self.assertIn("cccp watchtower --serve", str(cm.exception))


class WatchOptions(unittest.TestCase):
    """#49: flag -> CCCP_IDLE/CCCP_QUIET -> default, resolved by the caller."""

    def test_precedence(self):
        cfg = _serve_cfg()
        self.assertEqual(cccp.watch_options(cfg), (cccp.WATCH_IDLE_DEFAULT_MIN, []))
        cfg["IDLE"], cfg["QUIET"] = 5, ["filesystem"]
        self.assertEqual(cccp.watch_options(cfg), (5, ["filesystem"]))
        self.assertEqual(cccp.watch_options(cfg, idle=0), (0, ["filesystem"]))
        self.assertEqual(cccp.watch_options(cfg, quiet=["filesystem"]), (5, ["filesystem"]))

    def test_env_reaches_resolve_config(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, True))
        with _isolated_env(d, CCCP_IDLE="0", CCCP_QUIET="filesystem"):
            cfg = cccp.resolve_config()
        self.assertEqual((cfg["IDLE"], cfg["QUIET"]), (0, ["filesystem"]))
        with _isolated_env(d, CCCP_IDLE="soon"), self.assertRaises(SystemExit):
            cccp.resolve_config()


class ParallelGazetteFetch(unittest.TestCase):
    """#53: `read` and alias seeding fetch every gazette concurrently, yet print and seed exactly what the serial loop did. The backend
    here holds each fetch at a barrier that only trips once every gazette is in flight at once (a serial loop times out on it), then
    answers in reverse roster order, so any dependence on completion order would show. One listed gazette answers 404, as if deleted
    between the listing and the fetch."""

    SLUG = "demo"
    ME = "me@h:cc-aaaaaa"
    A, B, C, D = "a@h:cc-111111", "b@h:cc-222222", "c@h:cc-333333", "d@h:cc-444444"
    GONE = "c@h:cc-333333"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data, CCCP_COMRADE_ID=self.ME)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        cfg = cccp.resolve_config()
        root = cfg["PARAMS"].get("root") or cccp.backend_dir("local-fs")
        self.client = self._gated(root)
        # Interleaved timestamps across gazettes, so the merged output depends on the sort, not on fetch or roster order.
        for frm, ts, body in ((self.B, "2026-07-17T10:00:01.000000Z", "Alias: Scout - first to claim it"),
                              (self.A, "2026-07-17T10:00:02.000000Z", "Alias: Anchor - here"),
                              (self.C, "2026-07-17T10:00:03.000000Z", "Alias: Ghost - my gazette vanishes"),
                              (self.D, "2026-07-17T10:00:04.000000Z", "Alias: Scout - taking over the name"),
                              (self.B, "2026-07-17T10:00:05.000000Z", "Alias: Bravo - renamed"),
                              (self.A, "2026-07-17T10:00:06.000000Z", "plain note from a"),
                              (self.ME, "2026-07-17T10:00:07.000000Z", "Alias: Me - mine")):
            rec = {"type": "message", "from": frm, "ts": ts, "to": ["*"], "body": body}
            recs = [r for r in (cccp.alias_record(frm, ts, body, "Alias:"), rec) if r]
            self.client.append_block(cccp.gazette_path("", self.SLUG, frm), b"".join((json.dumps(r) + "\n").encode() for r in recs))

    def _gated(self, root):
        roster = sorted([self.ME, self.A, self.B, self.C, self.D])
        paths = [cccp.gazette_path("", self.SLUG, c) for c in roster]
        barrier = __import__("threading").Barrier(len(paths), timeout=5)
        gone = cccp.gazette_path("", self.SLUG, self.GONE)

        class Gated(cccp.LocalFilesBackend):
            def _gate(self, path):
                barrier.wait()
                __import__("time").sleep(0.02 * (len(paths) - paths.index(path)))
                return path == gone

            def get(self, path):
                return (404, b"") if self._gate(path) else super().get(path)

            def get_head(self, path, nbytes):
                return (404, b"") if self._gate(path) else super().get_head(path, nbytes)

        return Gated(root)

    def test_read_output_matches_serial(self):
        args = type("Args", (), {"cell": self.SLUG, "to": None, "from_": None, "ts": None, "last": None, "full": False,
                                     "all": False, "since": None})()
        out = io.StringIO()
        with mock.patch.object(cccp, "make_backend", return_value=self.client), contextlib.redirect_stdout(out):
            cccp.cmd_read(args)
        self.assertEqual(out.getvalue(), (
            f"from={self.B} to=* ts=2026-07-17T10:00:01.000000Z\nAlias: Scout - first to claim it\n\n"
            f"from={self.A} to=* ts=2026-07-17T10:00:02.000000Z\nAlias: Anchor - here\n\n"
            f"from={self.D} to=* ts=2026-07-17T10:00:04.000000Z\nAlias: Scout - taking over the name\n\n"
            f"from={self.B} to=* ts=2026-07-17T10:00:05.000000Z\nAlias: Bravo - renamed\n\n"
            f"from={self.A} to=* ts=2026-07-17T10:00:06.000000Z\nplain note from a\n\n"
            f"from={self.ME} to=* ts=2026-07-17T10:00:07.000000Z\nAlias: Me - mine\n\n"))

    def test_seeded_aliases_match_serial(self):
        wt = cccp.Watchtower(self.client, "", self.SLUG, self.ME, 0)
        wt.seed_aliases()
        # Oldest-first, last-writer-wins: D took "Scout" from B, B then renamed itself "Bravo"; C's gazette 404'd, so no "Ghost".
        self.assertEqual(wt.aliases, {self.A: "Anchor", self.B: "Bravo", self.D: "Scout", self.ME: "Me"})
        self.assertEqual(cccp.load_aliases(self.SLUG, self.ME), wt.aliases)


class DayWindows(unittest.TestCase):
    """#58: the hot paths list only in-window day folders, so their cost follows recent activity instead of every day the cell ever
    had. The poll lists yesterday through tomorrow; seeding and default `read` list today - ceil(CCCP_ACTIVE_HOURS/24) through
    tomorrow; `read --since` starts at its date; `read --all` and `--from` list the whole gazettes/ prefix. A flat gazette from before
    v4 is never read at all."""

    SLUG = "demo"
    ME = "me@h:cc-aaaaaa"
    A = "a@h:cc-111111"
    TODAY = "2026-10-04"
    IN_WINDOW = ("2026-09-30", "2026-10-01", "2026-10-03", "2026-10-04", "2026-10-05")   # 96h: today - 4 days through tomorrow
    POLLED = ("2026-10-03", "2026-10-04", "2026-10-05")
    WINDOW = ("2026-09-30", "2026-10-01", "2026-10-02") + POLLED
    OUTSIDE = ("2026-09-20", "2026-09-29", "2026-10-06")

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data, CCCP_COMRADE_ID=self.ME)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.clock = _Clock(self, self.TODAY)
        self.client = cccp.make_backend(cccp.resolve_config())
        self.head = cccp.gazettes_head("", self.SLUG)
        for day in self.IN_WINDOW + self.OUTSIDE:
            self._append(day, f"written {day}")
        flat = f"{self.head}{self.A}.jsonl"   # a pre-v4 flat gazette: not part of the layout any more
        self.client.append_block(flat, (json.dumps(self._msg("flat history", "2026-10-04T00:00:00.000000Z")) + "\n").encode())
        self.listed, self.fetched = [], []
        real_list = self.client.list
        self.client.list = lambda prefix: self.listed.append(prefix) or real_list(prefix)
        for meth in ("get", "get_head", "get_range"):
            real = getattr(self.client, meth)
            setattr(self.client, meth, lambda path, *a, _real=real: self.fetched.append(path) or _real(path, *a))

    def _msg(self, body, ts):
        return {"type": "message", "from": self.A, "ts": ts, "to": ["*"], "body": body}

    def _append(self, day, body, header=None):
        recs = ([{"type": "alias", "from": self.A, "ts": f"{day}T00:00:00.000000Z", "alias": header}] if header else [])
        recs.append(self._msg(body, f"{day}T12:00:00.000000Z"))
        self.client.append_block(cccp.gazette_path("", self.SLUG, self.A, day), b"".join((json.dumps(r) + "\n").encode() for r in recs))

    def _days(self, days):
        return [f"{self.head}{day}/" for day in days]

    def _read(self, **kw):
        args = type("Args", (), dict({"cell": self.SLUG, "to": None, "from_": None, "ts": None, "last": None, "full": False,
                                      "all": False, "since": None}, **kw))()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cccp, "make_backend", return_value=self.client), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cccp.cmd_read(args)
        return out.getvalue(), err.getvalue()

    def _watchtower(self, **kw):
        wt = cccp.Watchtower(self.client, "", self.SLUG, self.ME, 0, **kw)
        wt.emitted = []
        wt._emit = wt.emitted.append
        return wt

    def _bodies(self, wt):
        return [json.loads(re.search(r' body=(".*")$', line).group(1)) for line in wt.emitted if line.startswith("message ")]

    def test_poll_lists_yesterday_through_tomorrow(self):
        wt = self._watchtower()
        wt.initial_scan()
        self.assertEqual(sorted(self.listed), self._days(self.POLLED))
        for day in self.IN_WINDOW + self.OUTSIDE:
            self._append(day, f"later {day}")
        self.listed.clear()
        wt._poll_once()
        self.assertEqual(sorted(self.listed), self._days(self.POLLED))
        self.assertEqual(self._bodies(wt), [f"later {day}" for day in self.POLLED])
        self.assertEqual(sorted(set(self.fetched)), [cccp.gazette_path("", self.SLUG, self.A, day) for day in self.POLLED])

    def test_a_writer_ahead_past_midnight_is_delivered(self):
        # The writer's clock already reads tomorrow; its file lands in tomorrow's folder, which the poll lists.
        wt = self._watchtower()
        wt.initial_scan()
        self._append("2026-10-05", "from a fast clock")
        wt._poll_once()
        self.assertEqual(self._bodies(wt), ["from a fast clock"])

    def test_poll_follows_the_clock_across_midnight(self):
        wt = self._watchtower()
        wt.initial_scan()
        self.clock.day = "2026-10-05"
        self.listed.clear()
        wt._poll_once()
        self.assertEqual(sorted(self.listed), self._days(("2026-10-04", "2026-10-05", "2026-10-06")))
        # 10-06 was written before the watchtower's first scan but outside its window then: new to it now, so it is delivered.
        self.assertEqual(self._bodies(wt), ["written 2026-10-06"])

    def test_seeding_lists_the_active_window(self):
        for day in self.IN_WINDOW + self.OUTSIDE:
            self._append(day, "renamed", header=f"N{day.replace('-', '')}")
        wt = self._watchtower()
        wt.seed_aliases()
        self.assertEqual(sorted(self.listed), self._days(self.WINDOW))
        self.assertEqual(wt.aliases, {self.A: "N20261005"})   # the newest header in the window; 10-06 is outside it
        self.assertTrue(all(path.split("/")[-2] in self.IN_WINDOW for path in self.fetched), self.fetched)

    def test_seeding_follows_the_configured_window(self):
        self._watchtower(active_hours=0.5).seed_aliases()
        self.assertEqual(sorted(self.listed), self._days(self.POLLED))
        self.listed.clear()
        self._watchtower(active_hours=24 * 15).seed_aliases()
        self.assertEqual(sorted(self.listed), [f"{self.head}2026-09-{d}/" for d in range(19, 31)] + self._days(self.WINDOW[1:]))

    def test_default_read_lists_the_window(self):
        out, _ = self._read()
        self.assertEqual(sorted(self.listed), self._days(self.WINDOW))
        for day in self.IN_WINDOW:
            self.assertIn(f"written {day}", out)
        for day in self.OUTSIDE:
            self.assertNotIn(f"written {day}", out)
        self.assertNotIn("flat history", out)

    def test_since_widens_to_its_date(self):
        out, _ = self._read(since=cccp.datetime(2026, 9, 20, 6, 0, tzinfo=cccp.timezone.utc))
        self.assertEqual(sorted(self.listed), [f"{self.head}2026-09-{d}/" for d in range(20, 31)] + self._days(self.WINDOW[1:]))
        self.assertIn("written 2026-09-20", out)
        self.assertIn("written 2026-09-29", out)
        self.assertNotIn("written 2026-10-06", out)

    def test_since_narrows_too(self):
        out, _ = self._read(since=cccp.datetime(2026, 10, 4, 13, 0, tzinfo=cccp.timezone.utc))
        self.assertEqual(sorted(self.listed), self._days(("2026-10-04", "2026-10-05")))
        self.assertEqual(out, "from=a@h:cc-111111 to=* ts=2026-10-05T12:00:00.000000Z\nwritten 2026-10-05\n\n")

    def test_all_lists_the_whole_prefix(self):
        out, _ = self._read(all=True)
        self.assertEqual(self.listed, [self.head])
        for day in self.IN_WINDOW + self.OUTSIDE:
            self.assertIn(f"written {day}", out)
        self.assertNotIn("flat history", out)
        self.assertNotIn(f"{self.head}{self.A}.jsonl", self.fetched)

    def test_from_lists_the_whole_prefix(self):
        out, _ = self._read(from_=self.A)
        self.assertEqual(self.listed, [self.head])
        self.assertIn("written 2026-09-20", out)
        self.assertNotIn("flat history", out)

    def test_since_still_filters_messages_under_from(self):
        out, _ = self._read(from_=self.A, since=cccp.datetime(2026, 9, 29, tzinfo=cccp.timezone.utc))
        self.assertIn("written 2026-09-29", out)
        self.assertNotIn("written 2026-09-20", out)

    def test_config_sets_the_window(self):
        os.environ["CCCP_ACTIVE_HOURS"] = "0.5"
        out, _ = self._read()
        self.assertNotIn("written 2026-10-01", out)
        self.assertIn("written 2026-10-03", out)
        os.environ["CCCP_ACTIVE_HOURS"] = "400"
        out, _ = self._read()
        self.assertIn("written 2026-09-20", out)

    def test_empty_read_points_at_all(self):
        out, err = self._read(since=cccp.datetime(2026, 10, 5, 13, 0, tzinfo=cccp.timezone.utc))
        self.assertEqual(out, "(no messages)\n")
        self.assertEqual(err, "cccp: Skip day folders before the --since window; --all reads them: '2026-10-05'\n")


    def test_ts_miss_points_at_all(self):
        with self.assertRaises(SystemExit) as cm:
            self._read(ts="2026-09-20T12:00:00.000000Z")
        self.assertIn("--all", str(cm.exception))

    def test_hardcoded_seed_age_is_gone(self):
        self.assertFalse(hasattr(cccp, "ALIAS_SEED_MAX_AGE_SECONDS"))


class ActiveHoursConfig(unittest.TestCase):
    """CCCP_ACTIVE_HOURS is a typed key: a positive finite number of hours, default 96, refused at `cccp config` when malformed."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))

    def test_validation(self):
        for bad in ("0", "-1", "soon", "nan", "inf", "96h"):
            self.assertIsNotNone(cccp._typed_key_error("CCCP_ACTIVE_HOURS", bad), bad)
        for good in ("96", "0.5", "168"):
            self.assertIsNone(cccp._typed_key_error("CCCP_ACTIVE_HOURS", good), good)

    def test_config_write_rejects_a_bad_value(self):
        with _isolated_env(self.data), self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
            cccp._config_set(["CCCP_ACTIVE_HOURS=0"])
        self.assertIn("CCCP_ACTIVE_HOURS", str(cm.exception))

    def test_resolves_with_a_default_and_shows_in_the_dump(self):
        with _isolated_env(self.data):
            self.assertEqual(cccp.resolve_config()["ACTIVE_HOURS"], 96)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cccp._print_config_dump()
            self.assertRegex(out.getvalue(), r"CCCP_ACTIVE_HOURS\s+default\s+96\n")
            with contextlib.redirect_stdout(io.StringIO()):
                cccp._config_set(["CCCP_ACTIVE_HOURS=24"])
            self.assertEqual(cccp.resolve_config()["ACTIVE_HOURS"], 24)

    def test_read_flags(self):
        parser = cccp.build_parser()
        args = parser.parse_args(["read", "demo", "--since", "2026-01-02T03:04:05Z"])
        self.assertEqual(args.since, cccp.datetime(2026, 1, 2, 3, 4, 5, tzinfo=cccp.timezone.utc))
        self.assertTrue(parser.parse_args(["read", "demo", "--all"]).all)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["read", "demo", "--all", "--since", "2026-01-02T03:04:05Z"])
            with self.assertRaises(SystemExit):
                parser.parse_args(["read", "demo", "--since", "yesterday"])


class AliasRecords(unittest.TestCase):
    """A sender whose own message starts with its configured trigger also writes an `alias` record, first and in the same append.
    Readers learn aliases from these records alone, in ts order, with no trigger of their own: a message body never teaches a name.
    Otherwise the record is inert: never an event line, never a `read` line."""

    SLUG = "demo"
    ME = "me@h:cc-aaaaaa"
    NEW = "new@h:cc-111111"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data, CCCP_COMRADE_ID=self.ME, CCCP_ALIAS_TRIGGER="Alias:")
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.client = cccp.make_backend(cccp.resolve_config())

    def _args(self, **kw):
        return type("Args", (), dict({"cell": self.SLUG, "strict": False}, **kw))()

    def _dispatch(self, body):
        with mock.patch.object(cccp, "make_backend", return_value=self.client), contextlib.redirect_stdout(io.StringIO()):
            cccp.cmd_dispatch(self._args(to=[], body=body, deadline=None, standing=False))

    def _records(self, comrade):
        st, body = self.client.get(cccp.gazette_path("", self.SLUG, comrade))
        return [json.loads(line) for line in body.splitlines()] if st == 200 else []

    def _append(self, comrade, records):
        self.client.append_block(cccp.gazette_path("", self.SLUG, comrade), b"".join((json.dumps(r) + "\n").encode() for r in records))

    def _intro(self, frm, name, ts, record=True, body=None):
        msg = {"type": "message", "from": frm, "ts": ts, "to": ["*"], "body": body or f"Alias: {name} - here"}
        return ([{"type": "alias", "from": frm, "ts": ts, "alias": name}] if record else []) + [msg]

    def _watchtower(self):
        wt = cccp.Watchtower(self.client, "", self.SLUG, self.ME, 0)
        wt.emitted = []
        wt._emit = wt.emitted.append
        return wt

    def _read(self, **kw):
        out = io.StringIO()
        with mock.patch.object(cccp, "make_backend", return_value=self.client), contextlib.redirect_stdout(out):
            cccp.cmd_read(self._args(**dict({"to": None, "from_": None, "ts": None, "last": None, "full": False, "all": False,
                                             "since": None}, **kw)))
        return out.getvalue()

    def test_intro_dispatch_writes_the_record_first_in_one_append(self):
        with mock.patch.object(self.client, "append_block", wraps=self.client.append_block) as append:
            self._dispatch("Alias: Builder - on the ticket")
        self.assertEqual(append.call_count, 1)
        recs = self._records(self.ME)
        self.assertEqual([r["type"] for r in recs], ["alias", "message"])
        self.assertEqual(recs[0], {"type": "alias", "from": self.ME, "ts": recs[1]["ts"], "alias": "Builder"})

    def test_intro_is_remembered_locally(self):
        self.assertIsNone(cccp.load_own_alias(self.SLUG, self.ME))
        self._dispatch("Alias: Builder - on the ticket")
        self._dispatch("Alias: Rebuilt - new name")
        self.assertEqual(cccp.load_own_alias(self.SLUG, self.ME), self._records(self.ME)[2])

    def test_other_dispatches_write_no_record(self):
        self._dispatch("hello all")
        self._dispatch("Intro: Bob - not my configured trigger")
        self.assertEqual([r["type"] for r in self._records(self.ME)], ["message", "message"])
        self.assertIsNone(cccp.load_own_alias(self.SLUG, self.ME))

    def test_watchtower_takes_no_trigger(self):
        self.assertNotIn("trigger", __import__("inspect").signature(cccp.Watchtower).parameters)

    def test_poll_learns_a_record_once_and_never_emits_it(self):
        wt = self._watchtower()
        wt.initial_scan()
        self._append(self.NEW, self._intro(self.NEW, "Scout", "2026-10-04T10:00:00.000000Z"))
        wt._poll_once()
        self.assertEqual(wt.aliases, {self.NEW: "Scout"})
        self.assertEqual([line.split(" ")[0] for line in wt.emitted], ["alias", "message"])

    def test_poll_learns_a_record_whatever_the_body_says(self):
        # Two machines with different triggers: the record alone names the sender.
        wt = self._watchtower()
        wt.initial_scan()
        self._append(self.NEW, self._intro(self.NEW, "Scout", "2026-10-04T10:00:00.000000Z", body="Hello: Scout - other trigger"))
        wt._poll_once()
        self.assertEqual(wt.aliases, {self.NEW: "Scout"})

    def test_a_message_body_never_teaches_an_alias(self):
        wt = self._watchtower()
        wt.initial_scan()
        self._append(self.NEW, self._intro(self.NEW, "Relic", "2026-10-04T10:00:00.000000Z", record=False))
        self._append(self.NEW, [{"type": "message", "from": self.NEW, "ts": "2026-10-04T10:00:01.000000Z", "to": ["*"],
                                 "body": "Intro: Ghost - the default trigger, still just text"}])
        wt._poll_once()
        self.assertEqual(wt.aliases, {})
        self.assertFalse(any(line.startswith("alias ") for line in wt.emitted))
        seat = self._watchtower()
        seat.seed_aliases()
        self.assertEqual(seat.aliases, {})

    def test_seed_applies_records_in_ts_order(self):
        self._append(self.NEW, self._intro(self.NEW, "Scout", "2026-10-04T10:00:01.000000Z"))
        self._append(self.ME, self._intro(self.ME, "Scout", "2026-10-04T10:00:02.000000Z"))   # takes the name
        self._append(self.NEW, self._intro(self.NEW, "Bravo", "2026-10-04T10:00:04.000000Z"))
        wt = self._watchtower()
        wt.seed_aliases()
        self.assertEqual(wt.aliases, {self.ME: "Scout", self.NEW: "Bravo"})

    def test_version_machinery_is_gone(self):
        self._append(self.NEW, self._intro(self.NEW, "Scout", "2026-10-04T10:00:01.000000Z"))
        wt = self._watchtower()
        wt.seed_aliases()
        wt._poll_once()
        for name in ("alias_versions_path", "load_alias_versions", "save_alias_versions", "alias_declaration_version"):
            self.assertFalse(hasattr(cccp, name), name)
        self.assertEqual(list(Path(self.data).rglob("alias-versions.json")), [])

    def test_aliases_lists_names_only(self):
        self._append(self.NEW, self._intro(self.NEW, "Scout", "2026-10-04T10:00:01.000000Z"))
        self._watchtower().seed_aliases()
        with contextlib.redirect_stdout(io.StringIO()):
            cccp.cmd_alias(self._args(args=["Manual", "man@h:cc-333333"]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cccp.cmd_aliases(self._args())
        self.assertEqual(out.getvalue(), f"Manual = man@h:cc-333333\nScout = {self.NEW}\n")

    def test_read_never_prints_a_record(self):
        self._dispatch("Alias: Builder - on the ticket")
        self.assertEqual(self._read().count("from="), 1)
        self.assertEqual(self._read(from_=self.ME).count("from="), 1)


class JoinWaitsForReady(unittest.TestCase):
    """#60: `cccp join` returns once the cell is up - its alias map seeded - not once the request is in the inbox. The watchtower
    stamps `ready` into the cell's pid record just before its `ready` line; join waits on the stamp, fails loud on a failed start
    or a dead serve process, and warns at its timeout."""

    ME = "me@h:mmmmmm"
    SERVE = 4242
    REQUESTED = "2026-11-16T10:00:00.000000Z"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.serve_alive = True
        mock.patch.object(cccp, "live_watchtower", lambda slug, me: self.SERVE if self.serve_alive else None).start()
        self.addCleanup(mock.patch.stopall)

    def _record(self, path, rec):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec))

    def _await(self, timeout_s=5):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cccp.await_ready("demo", self.ME, self.SERVE, self.REQUESTED, cccp._NULL_LOG, timeout_s=timeout_s)
        return err.getvalue()

    def test_returns_once_the_serve_process_stamps_ready(self):
        pid = cccp.pid_path("demo", self.ME)
        self._record(pid, {"pid": self.SERVE, "started": self.REQUESTED})
        cccp.threading.Timer(0.3, lambda: self._record(pid, {"pid": self.SERVE, "started": self.REQUESTED, "ready": "t"})).start()
        start = cccp.time.monotonic()
        self.assertEqual(self._await(), "")
        self.assertGreaterEqual(cccp.time.monotonic() - start, 0.3, "join must not return before the stamp")

    def test_a_predecessors_ready_stamp_does_not_count(self):
        self._record(cccp.pid_path("demo", self.ME), {"pid": 1, "started": "t", "ready": "t"})
        self.assertIn("WARN Watchtower not ready after 0.3s", self._await(timeout_s=0.3))

    def test_a_failed_start_exits_loud_with_its_reason(self):
        self._record(cccp.last_stop_path("demo", self.ME), {"ts": "2026-11-16T10:00:01.000000Z", "reason": "crash_BlobError",
                                                           "pid": self.SERVE})
        with self.assertRaises(SystemExit) as cm:
            self._await()
        self.assertIn("'crash_BlobError'", str(cm.exception))

    def test_a_stop_record_from_before_the_request_is_not_a_failure(self):
        self._record(cccp.last_stop_path("demo", self.ME), {"ts": "2026-11-16T09:00:00.000000Z", "reason": "leave", "pid": self.SERVE})
        self._record(cccp.pid_path("demo", self.ME), {"pid": self.SERVE, "started": "t", "ready": "t"})
        self.assertEqual(self._await(), "")

    def test_a_dead_serve_process_exits_loud(self):
        self.serve_alive = False
        with self.assertRaises(SystemExit) as cm:
            self._await()
        self.assertIn("exited before cell 'demo' was ready", str(cm.exception))

    def test_a_serve_join_stamps_its_cell_before_the_ready_line(self):
        lines = []
        mock.patch.object(cccp, "emit_event", lambda line, log_fn: lines.append((line, cccp.pid_path("a", self.ME).read_text())) or True).start()
        cccp.Serve(_FakeBlobClient(), _serve_cfg(), self.ME)._apply_inbox({"ev": "join", "slug": "a"})
        ready_line, record_then = next((l, r) for l, r in lines if l.startswith(f"ready {self.ME} slug=a "))
        self.assertEqual(json.loads(record_then)["pid"], os.getpid())
        self.assertIn("ready", json.loads(record_then), "the stamp must already be there when the model reads `ready`")


class DeliverySince(unittest.TestCase):
    """#61: a watchtower delivers every record addressed to it from its start point on - broadcast or DM alike - so a dispatch sent
    before the join completes is delivered after `ready`, not fast-forwarded past. The start point is the stop record's `ts` after a
    clean stop, else when the process was armed (a new session, or a hard death), less DELIVERY_GRACE_SECONDS."""

    ME = "me@h:cc-aaaaaa"
    A = "a@h:cc-111111"
    OLD = "old@h:cc-999999"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data, CCCP_COMRADE_ID=self.ME)
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.client = cccp.make_backend(cccp.resolve_config())

    @staticmethod
    def _ago(seconds):
        return (cccp.datetime.now(cccp.timezone.utc) - cccp.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def _send(self, body, to, ts):
        rec = {"type": "message", "from": self.A, "ts": ts, "to": to, "body": body}
        self.client.append_block(cccp.gazette_path("", "demo", self.A), (json.dumps(rec) + "\n").encode())

    def _record(self, path, rec):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec))

    def _bodies(self, wt, polls=1):
        wt.emitted = []
        wt._emit = wt.emitted.append
        wt.start()
        for _ in range(polls):
            wt._poll_once()
        return [json.loads(re.search(r' body=(".*")$', line).group(1)) for line in wt.emitted if line.startswith("message ")]

    def test_a_dm_sent_before_the_join_is_delivered_once_after_ready(self):
        armed = self._ago(60)
        self._send("long before", [self.ME], self._ago(600))
        self._send("DM-1 before the join", [self.ME], self._ago(30))
        self._send("broadcast before the join", ["*"], self._ago(20))
        self._send("to someone else", ["x@h:cc-000000"], self._ago(10))
        wt = cccp.Watchtower(self.client, "", "demo", self.ME, 0, armed=armed)
        self.assertEqual(self._bodies(wt, polls=2), ["DM-1 before the join", "broadcast before the join"])
        self.assertTrue(wt.emitted[0].startswith("ready "), "the backlog follows `ready`, never precedes it")

    def test_a_clean_restart_resumes_from_its_stop_record(self):
        self._record(cccp.last_stop_path("demo", self.ME), {"ts": self._ago(300), "reason": "signal_15", "pid": 1})
        self._send("delivered before the stop", [self.ME], self._ago(400))
        self._send("sent while down", [self.ME], self._ago(200))
        wt = cccp.Watchtower(self.client, "", "demo", self.ME, 0)
        self.assertEqual(self._bodies(wt), ["sent while down"])

    def test_a_hard_death_resumes_from_the_arm_time_not_its_whole_session(self):
        self._record(cccp.last_stop_path("demo", self.ME), {"ts": self._ago(7200), "reason": "leave", "pid": 1})
        self._record(cccp.pid_path("demo", self.ME), {"pid": 1, "started": self._ago(3600)})
        self._send("delivered by the dead process", [self.ME], self._ago(1800))
        self._send("sent as I came up", [self.ME], self._ago(10))
        wt = cccp.Watchtower(self.client, "", "demo", self.ME, 0, armed=self._ago(20))
        self.assertEqual(self._bodies(wt), ["sent as I came up"])

    def test_an_also_id_is_delivered_by_the_same_rule(self):
        self._send("to my predecessor", [self.OLD], self._ago(10))
        wt = cccp.Watchtower(self.client, "", "demo", self.ME, 0, also=[self.OLD], armed=self._ago(30))
        self.assertEqual(self._bodies(wt), ["to my predecessor"])

    def test_live_delivery_never_judges_the_senders_clock(self):
        wt = cccp.Watchtower(self.client, "", "demo", self.ME, 0, armed=self._ago(30))
        self.assertEqual(self._bodies(wt), [])
        self._send("from a slow clock", [self.ME], self._ago(3600))
        wt._poll_once()
        self.assertIn('body="from a slow clock"', wt.emitted[-1])

    def test_a_gazette_quiet_since_the_start_is_never_read(self):
        self._send("old news", ["*"], self._ago(900))
        path = cccp.gazette_path("", "demo", self.A)
        os.utime(self.client._abs(path), (cccp.time.time() - 900,) * 2)
        wt = cccp.Watchtower(self.client, "", "demo", self.ME, 0, armed=self._ago(30))
        wt.initial_scan()
        self.assertEqual(wt.hwm[path], len(self.client.get(path)[1]))
        self.assertEqual(wt.backlog, {})


class DayGazettes(unittest.TestCase):
    """#57: writers append to `gazettes/<UTC YYYY-MM-DD>/<id>.jsonl` and never to a flat gazette. Nothing runs at midnight: the first
    write of a day creates that day's file (201), and only that write starts the file with the remembered `alias` record, in the
    same append as its own records. A write to an existing file (409) appends just itself; a comrade that never introduced itself
    writes no header. Readers list day files only."""

    ME = "me@h:cc-aaaaaa"
    A = "a@h:cc-111111"
    B = "b@h:cc-222222"
    DAY1, DAY2 = "2026-10-03", "2026-10-04"

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data, True))
        self.env = _isolated_env(self.data, CCCP_COMRADE_ID=self.ME, CCCP_ALIAS_TRIGGER="Alias:")
        self.env.__enter__()
        self.addCleanup(lambda: self.env.__exit__(None, None, None))
        self.clock = _Clock(self, self.DAY1)
        self.client = cccp.make_backend(cccp.resolve_config())

    def _dispatch(self, who, body):
        os.environ["CCCP_COMRADE_ID"] = who
        try:
            with mock.patch.object(cccp, "make_backend", return_value=self.client), contextlib.redirect_stdout(io.StringIO()):
                cccp.cmd_dispatch(type("Args", (), {"cell": "demo", "to": [], "body": body, "deadline": None, "standing": False, "strict": False})())
        finally:
            os.environ["CCCP_COMRADE_ID"] = self.ME

    def _records(self, who, day):
        st, body = self.client.get(cccp.gazette_path("", "demo", who, day))
        return [json.loads(line) for line in body.splitlines()] if st == 200 else None

    def _watchtower(self, me=None):
        wt = cccp.Watchtower(self.client, "", "demo", me or self.ME, 0)
        wt.emitted = []
        wt._emit = wt.emitted.append
        return wt

    def test_gazette_entry_accepts_day_files_only(self):
        self.assertEqual(cccp.gazette_entry(f"{self.DAY2}/{self.A}.jsonl"), (self.A, self.DAY2))
        for other in (f"{self.A}.jsonl", f"{self.DAY2}/x/{self.A}.jsonl", f"someday/{self.A}.jsonl", f"{self.A}.txt", f"{self.DAY2}/"):
            self.assertIsNone(cccp.gazette_entry(other), other)

    def test_day_path_round_trips_through_azure_url(self):
        path = cccp.gazette_path("", "demo", self.A, self.DAY2)
        self.assertEqual(path, f"demo/gazettes/{self.DAY2}/{self.A}.jsonl")
        be = cccp.AzureBlobBackend("acct", "cont", "sig=x")
        self.assertEqual(be._url(path), f"https://acct.blob.core.windows.net/cont/demo/gazettes/{self.DAY2}/{self.A}.jsonl?sig=x")

    def test_gazette_path_defaults_to_today(self):
        self.assertEqual(cccp.gazette_path("p", "demo", self.A), f"p/demo/gazettes/{self.DAY1}/{self.A}.jsonl")

    def test_writes_on_two_days_make_two_day_files_and_no_flat_one(self):
        self._dispatch(self.A, "day one")
        self.clock.day = self.DAY2
        self._dispatch(self.A, "day two")
        names = sorted(self.client.list(cccp.gazettes_head("", "demo")))
        self.assertEqual(names, [cccp.gazette_path("", "demo", self.A, day) for day in (self.DAY1, self.DAY2)])
        self.assertEqual([r["body"] for r in self._records(self.A, self.DAY2)], ["day two"])

    def test_first_write_of_a_day_starts_with_the_alias_header_in_one_append(self):
        self._dispatch(self.A, "Alias: Anchor - here")
        self._dispatch(self.A, "still day one")
        self.assertEqual([r["type"] for r in self._records(self.A, self.DAY1)], ["alias", "message", "message"])
        self.clock.day = self.DAY2
        with mock.patch.object(self.client, "append_block", wraps=self.client.append_block) as append:
            self._dispatch(self.A, "day two")
        self.assertEqual(append.call_count, 1)
        day2 = self._records(self.A, self.DAY2)
        self.assertEqual(day2[0], self._records(self.A, self.DAY1)[0])   # the remembered record, verbatim: its ts is the intro's
        self.assertEqual(day2[0], cccp.load_own_alias("demo", self.A))
        self.assertEqual([r.get("body") for r in day2[1:]], ["day two"])
        self._dispatch(self.A, "day two again")   # 409: the file exists, so no second header
        self.assertEqual([r["type"] for r in self._records(self.A, self.DAY2)], ["alias", "message", "message"])

    def test_the_header_is_the_latest_intro(self):
        self._dispatch(self.A, "Alias: Anchor - here")
        self._dispatch(self.A, "Alias: Bravo - renamed")
        self.clock.day = self.DAY2
        self._dispatch(self.A, "day two")
        self.assertEqual(self._records(self.A, self.DAY2)[0]["alias"], "Bravo")

    def test_an_intro_on_a_new_day_follows_the_old_header(self):
        self._dispatch(self.A, "Alias: Anchor - here")
        self.clock.day = self.DAY2
        self._dispatch(self.A, "Alias: Bravo - renamed")
        self.assertEqual([(r["type"], r.get("alias")) for r in self._records(self.A, self.DAY2)],
                         [("alias", "Anchor"), ("alias", "Bravo"), ("message", None)])
        wt = self._watchtower()
        wt.seed_aliases()
        self.assertEqual(wt.aliases, {self.A: "Bravo"})

    def test_no_intro_no_header(self):
        self._dispatch(self.A, "day one")
        self.clock.day = self.DAY2
        self._dispatch(self.A, "day two")
        self.assertEqual([r["type"] for r in self._records(self.A, self.DAY2)], ["message"])

    def test_publish_and_unpublish_announcements_carry_the_header(self):
        self._dispatch(self.A, "Alias: Anchor - here")
        self.clock.day = self.DAY2
        cccp.append_dispatch(self.client, "", "demo", self.A, {"type": "filesystem", "op": "unpublish", "path": "files/x", "from": self.A})
        self.assertEqual([r["type"] for r in self._records(self.A, self.DAY2)], ["alias", "filesystem"])

    def test_a_creation_race_writes_one_header(self):
        # Two processes of one comrade at midnight: only one ensure_append_blob can get 201, so exactly one header lands.
        self._dispatch(self.A, "Alias: Anchor - here")
        self.clock.day = self.DAY2
        real = self.client.ensure_append_blob

        def racing(path):
            self.client.ensure_append_blob = real
            st = real(path)                                # this process creates the file...
            self._dispatch(self.A, "the other process")    # ...and the other one writes before this one appends
            return st

        self.client.ensure_append_blob = racing
        self._dispatch(self.A, "this process")
        recs = self._records(self.A, self.DAY2)
        self.assertEqual([r["type"] for r in recs].count("alias"), 1)
        self.assertEqual(sorted(r["body"] for r in recs if r["type"] == "message"), ["the other process", "this process"])

    def test_watchtower_sees_every_message_across_a_day_change_once(self):
        self._dispatch(self.A, "Alias: Anchor - here")
        wt = self._watchtower()
        wt.start()
        wt.emitted.clear()

        def polled():
            wt.emitted.clear()
            wt._poll_once()
            return [json.loads(re.search(r' body=(".*")$', line).group(1)) for line in wt.emitted if line.startswith("message ")]

        self._dispatch(self.A, "one")
        self._dispatch(self.B, "from b")
        # The intro landed inside the start's skew grace, so it is delivered too (#61) - once, and before the live records.
        self.assertEqual(polled(), ["Alias: Anchor - here", "one", "from b"])
        self.clock.day = self.DAY2
        self._dispatch(self.A, "two")
        self.assertEqual(polled(), ["two"])
        self.assertFalse(any(line.startswith("alias ") for line in wt.emitted), "the header re-declares a known name: no event")
        self.assertEqual(polled(), [])
        self.clock.day = self.DAY1
        self._dispatch(self.A, "late, by a slow clock")   # a late append to yesterday's file resumes at its offset
        self.clock.day = self.DAY2
        self._dispatch(self.B, "b on day two")
        self.assertEqual(polled(), ["late, by a slow clock", "b on day two"])
        self.assertEqual(polled(), [])
        self.assertEqual(wt.aliases, {self.A: "Anchor"})

    def test_a_late_seat_seeds_the_alias_from_the_newest_header(self):
        self._dispatch(self.A, "Alias: Anchor - here")
        self.clock.day = "2026-10-08"   # day one has left a 1h window; day two's header is all a new seat sees
        self._dispatch(self.A, "back again")
        wt = self._watchtower()
        wt.active_hours = 1
        wt.seed_aliases()
        self.assertEqual(wt.aliases, {self.A: "Anchor"})

    def test_roster_counts_comrades_not_files(self):
        self._dispatch(self.A, "a1")
        self._dispatch(self.B, "b1")
        self.clock.day = self.DAY2
        self._dispatch(self.A, "a2")
        self.assertEqual(cccp.cell_roster(self.client, "", "demo"), [self.A, self.B])
        wt = self._watchtower()
        wt.start()
        self.assertTrue(wt.emitted[0].endswith(" gazettes=2"), wt.emitted[0])
        out = io.StringIO()
        with mock.patch.object(cccp, "make_backend", return_value=self.client), contextlib.redirect_stdout(out):
            cccp.cmd_rm(type("Args", (), {"cell": "demo", "yes": False})())
        self.assertIn("3 blobs across 2 comrades", out.getvalue())

    def test_published_catalogue_replays_across_days(self):
        pub = lambda path, op="publish": {"type": "filesystem", "op": op, "path": path, "from": self.A, "size": 1}
        cccp.append_dispatch(self.client, "", "demo", self.A, pub("files/a.txt"), pub("files/b.txt"))
        self.clock.day = self.DAY2
        cccp.append_dispatch(self.client, "", "demo", self.A, pub("files/a.txt", "unpublish"))
        self.clock.day = "2026-10-09"
        cccp.append_dispatch(self.client, "", "demo", self.A, pub("files/c.txt"))
        for senders in (None, [self.A]):
            cat = cccp.published_catalogue(self.client, "", "demo", senders=senders)
            self.assertEqual(sorted(wp for _, wp in cat), ["files/b.txt", "files/c.txt"])


class MonitorsManifest(unittest.TestCase):
    """#46: the plugin monitor manifest is an experimental component upstream
    ("shape may change without a deprecation cycle"), so its shape is pinned
    here and a change is caught in this repo first."""

    def setUp(self):
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, os.pardir, "monitors", "monitors.json")
        with open(path) as f:
            self.monitors = json.load(f)

    def test_one_serve_monitor_per_watchtower_skill(self):
        self.assertEqual(sorted(m["when"] for m in self.monitors), [
            "on-skill-invoke:cccp:captain", "on-skill-invoke:cccp:captain-with-tmux",
            "on-skill-invoke:cccp:chat", "on-skill-invoke:cccp:team"])
        names = [m["name"] for m in self.monitors]
        self.assertEqual(len(set(names)), len(names), "monitor names must be unique")
        for m in self.monitors:
            self.assertEqual(set(m), {"name", "description", "when", "command"})
            self.assertEqual(m["command"], '"${CLAUDE_PLUGIN_ROOT}"/bin/cccp watchtower --serve')
            self.assertNotIn("user_config", m["command"])


class ParseTs(unittest.TestCase):
    """#71: every cccp timestamp ends in `Z`, which `fromisoformat` accepts only from Python 3.11. On 3.10 each one parsed as None,
    so a seat could send but its watchtower never delivered. These hold on every Python cccp runs under."""

    UTC = cccp.timezone.utc

    def test_its_own_timestamps_parse(self):
        now = cccp.datetime.now(self.UTC)
        when = cccp.parse_ts(now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        self.assertEqual(when, now)
        self.assertIsNotNone(cccp.parse_ts(cccp.now_iso()))

    def test_z_means_utc(self):
        self.assertEqual(cccp.parse_ts("2026-12-01T18:33:10Z"), cccp.datetime(2026, 12, 1, 18, 33, 10, tzinfo=self.UTC))
        self.assertEqual(cccp.parse_ts("2026-12-01T18:33:10.641607z"), cccp.parse_ts("2026-12-01T18:33:10.641607+00:00"))

    def test_other_forms_keep_their_meaning(self):
        self.assertEqual(cccp.parse_ts("2026-12-01T18:33:10"), cccp.datetime(2026, 12, 1, 18, 33, 10, tzinfo=self.UTC))
        self.assertEqual(cccp.parse_ts("2026-12-01T20:33:10+02:00"), cccp.datetime(2026, 12, 1, 18, 33, 10, tzinfo=self.UTC))
        for bad in (None, "", "Z", "yesterday", 12345):
            self.assertIsNone(cccp.parse_ts(bad), bad)

    def test_read_since_takes_the_form_its_help_shows(self):
        self.assertEqual(cccp._since_arg("2026-01-02T03:04:05Z"), cccp.datetime(2026, 1, 2, 3, 4, 5, tzinfo=self.UTC))

    def test_delivery_since_fails_loud_on_a_bad_armed_time(self):
        with tempfile.TemporaryDirectory() as data, _isolated_env(data, CCCP_COMRADE_ID="me@h:cc-aaaaaa"):
            with self.assertRaisesRegex(ValueError, "Unparseable armed timestamp"):
                cccp.delivery_since("demo", "me@h:cc-aaaaaa", "not a time")


if __name__ == "__main__":
    unittest.main(verbosity=2)
