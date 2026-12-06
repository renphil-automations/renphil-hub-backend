"""
Tests for the server structure rule on thread / comment writes
(plan_thread_reactions_list_and_card_body_2026-12-05.md §9a, G2):
`app/helpers/thread_markdown_guard.py` and its call sites in
`app/services/thread_service.py`.

Three parts:
  1. the shared fixture corpus (`tests/fixtures/threadMarkdownCorpus.json`,
     a copy of the frontend's `src/lib/__fixtures__/threadMarkdownCorpus.json`):
     the copy matches the frontend file when it is present, the Python port
     of the `build` expansion reproduces every fixture's `length`, every
     pinned `server` verdict holds, and `full == "ok"` implies accept;
  2. the function alone: no false positives on realistic content, never
     raises, linear on adversarial input;
  3. every write path through the API: create is always checked; edit,
     "Update pending edit", resubmit of a declined thread and of a declined
     edit, and comment edit are checked only when the body changes from the
     stored baseline (CRLF / CR normalised); approve and decline never run
     the rule; an unauthorised caller gets the same status whatever the body.

Over-limit stored rows are inserted directly through the models, the way a
row stored before G2 would look.
"""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest import mock

from app.db_v2.models.notification import NotificationV2
from app.db_v2.models.thread import ThreadCommentV2, ThreadRevisionV2, ThreadV2
from app.helpers import thread_markdown_guard as guard
from app.helpers.thread_markdown_guard import (
    normalize_newlines,
    same_body,
    structure_violation,
)
from app.schemas.thread import MAX_CONTENT_LENGTH
from app.services import thread_service
from tests.test_thread_resubmission import MENTION_EMAIL, _ResubmitFixture
from tests.test_thread_revisions import AUTHOR, EDITOR, VIEWER
from tests.test_thread_resubmission import EDITOR2

CORPUS_PATH = Path(__file__).resolve().parent / "fixtures" / "threadMarkdownCorpus.json"
# Workspace layout: <workspace>/renphil-hub-backend/tests/this_file and
# <workspace>/renphil-hub-frontend/src/lib/__fixtures__/...
FRONTEND_CORPUS_PATH = (
    Path(__file__).resolve().parents[2]
    / "renphil-hub-frontend"
    / "src"
    / "lib"
    / "__fixtures__"
    / "threadMarkdownCorpus.json"
)


def build_corpus_text(spec) -> str:
    """Port of `buildCorpusText` (frontend `src/lib/threadMarkdownCorpus.ts`)."""
    if isinstance(spec, str):
        return spec
    if "text" in spec:
        return spec["text"]
    if "parts" in spec:
        return "".join(build_corpus_text(part) for part in spec["parts"])
    if "repeat" in spec:
        return spec.get("sep", "").join([build_corpus_text(spec["repeat"])] * spec["times"])
    ramp = spec["ramp"]
    return "\n".join(
        ramp["indent"] * (ramp["step"] * k) + build_corpus_text(ramp["body"])
        for k in range(ramp["lines"])
    )


def _load_corpus() -> list[dict]:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))["fixtures"]


# What G2 decided for every fixture whose `server` is null in the corpus
# (the corpus leaves these to the server). Pinned so a change is deliberate.
NULL_FIXTURE_DECISIONS: dict[str, str | None] = {
    "fn-esc-close-1541": "nesting",
    "fn-esc-open-1541": "nesting",
    "fn-repeat-5000": "nesting",
    "table-192-1541": "table",
    "tab-dash-1541": "nesting",
    "space-dash-1541": None,
    "tab-ol-1541": "nesting",
    "gt-1541": "nesting",
    "dash-1541": "nesting",
    "quote-dash-1541": "nesting",
    "em-nest-1541": None,
    "em-nest-5000": None,
    "images-1541": None,
    "images-5000": "brackets",
    "text-directive-1541": "brackets",
    "text-directive-5000": "brackets",
    "brackets-1541": "brackets",
    "brackets-5000": "brackets",
    "html-pi-1541": "html",
    "html-pi-5000": "html",
    "html-decl-1541": "html",
    "html-decl-5000": "html",
    "html-comment-1541": "html",
    "html-comment-5000": "html",
    "html-cdata-1541": None,
    "html-cdata-5000": "html",
}


class CorpusTests(unittest.TestCase):
    def test_copy_matches_the_frontend_corpus(self) -> None:
        if not FRONTEND_CORPUS_PATH.exists():
            self.skipTest(f"frontend corpus not found at {FRONTEND_CORPUS_PATH} (backend checked out alone)")
        ours = CORPUS_PATH.read_bytes()
        theirs = FRONTEND_CORPUS_PATH.read_bytes()
        # Line endings only may differ: both repos run with core.autocrlf, so
        # a checkout can turn either copy's LF into CRLF.
        self.assertEqual(
            ours.replace(b"\r\n", b"\n"),
            theirs.replace(b"\r\n", b"\n"),
            "tests/fixtures/threadMarkdownCorpus.json must be a copy of the frontend's corpus",
        )

    def test_build_port_reproduces_every_length(self) -> None:
        fixtures = _load_corpus()
        self.assertEqual(len(fixtures), 72)
        for fixture in fixtures:
            with self.subTest(fixture=fixture["id"]):
                text = build_corpus_text(fixture["build"])
                self.assertEqual(len(text), fixture["length"])
                self.assertTrue(text.isascii())

    def test_pinned_server_verdicts(self) -> None:
        for fixture in _load_corpus():
            expected = fixture["expect"]["server"]
            if expected is None:
                continue
            with self.subTest(fixture=fixture["id"], expected=expected):
                verdict = structure_violation(build_corpus_text(fixture["build"]))
                if expected == "accept":
                    self.assertIsNone(verdict)
                else:
                    self.assertEqual(expected, "reject")
                    self.assertIsNotNone(verdict)

    def test_browser_formats_implies_server_accepts(self) -> None:
        for fixture in _load_corpus():
            if fixture["expect"]["full"] != "ok":
                continue
            with self.subTest(fixture=fixture["id"]):
                self.assertIsNone(structure_violation(build_corpus_text(fixture["build"])))

    def test_null_fixture_decisions(self) -> None:
        nulls = {f["id"]: f for f in _load_corpus() if f["expect"]["server"] is None}
        self.assertEqual(set(nulls), set(NULL_FIXTURE_DECISIONS))
        for fixture_id, fixture in nulls.items():
            with self.subTest(fixture=fixture_id):
                self.assertEqual(
                    structure_violation(build_corpus_text(fixture["build"])),
                    NULL_FIXTURE_DECISIONS[fixture_id],
                )


# ---------------------------------------------------------------------------
# The function alone.
# ---------------------------------------------------------------------------

PROSE = (
    "Thanks everyone for a productive quarter. We shipped the new intake form, "
    "cut the review backlog in half and onboarded two partner programmes. "
    "Next quarter we focus on reporting: see the plan (draft) and send comments "
    "by Friday. Questions to the programme team, as usual.\n\n"
)


def _table(cols: int, rows: int, cell: str = "a") -> str:
    head = "|".join([cell] * cols)
    delim = "|".join(["---"] * cols)
    body = "\n".join("|".join([cell] * cols) for _ in range(rows))
    return f"{head}\n{delim}\n{body}"


class FunctionTests(unittest.TestCase):
    def test_realistic_content_is_accepted(self) -> None:
        samples = {
            "long prose at the max length": (PROSE * 40)[:MAX_CONTENT_LENGTH],
            "normal table": "Summary\n\n" + _table(8, 20, "value"),
            "nested list 6 deep": "\n".join(
                "  " * depth + f"- level {depth + 1}" for depth in range(6)
            ),
            "ordered list 6 deep": "\n".join(
                "   " * depth + f"{depth + 1}. step" for depth in range(6)
            ),
            "code block with many [": "```js\n" + "\n".join(f"rows[{i}] = arr[i][j" for i in range(60)) + "\n```",
            "php and comments in code": "```php\n" + "\n".join(
                ["<?php echo 1; ?>", "<!-- note -->", "<!DOCTYPE html>"] * 8
            ) + "\n```",
            "urls": " ".join(f"https://www.example.org/page/{i} www.example.com/{i}" for i in range(80)),
            "admonition fences closed": "\n".join([":::note", "Text", ":::"] * 30),
            "quoted email chain": "\n".join("> " * d + f"reply {d}" for d in range(1, 12)),
            "fill-in blanks": "Name: ____ Date: ____\n" * 40,
            "table in a quote": "> a|b\n> -|-\n" + "> x|y\n" * 300,
        }
        for label, text in samples.items():
            with self.subTest(sample=label):
                self.assertLessEqual(len(text), MAX_CONTENT_LENGTH)
                self.assertIsNone(structure_violation(text))

    def test_max_length_ordinary_post(self) -> None:
        text = (PROSE * 100)[:MAX_CONTENT_LENGTH]
        self.assertEqual(len(text), MAX_CONTENT_LENGTH)
        self.assertIsNone(structure_violation(text))

    def test_table_rule(self) -> None:
        wide = _table(200, 200)  # 200 x 201 = 40,200 cells
        self.assertEqual(structure_violation(wide), "table")
        # The same text inside a fenced code block is not a table.
        self.assertIsNone(structure_violation("```\n" + wide + "\n```"))
        self.assertIsNone(structure_violation("~~~~\n" + wide + "\n~~~~"))
        # A blank line ends the table: the rows below are not counted.
        self.assertIsNone(structure_violation(_table(200, 10) + "\n\n" + "a\n" * 300))
        # Header and delimiter cell counts must agree.
        self.assertIsNone(structure_violation("a|b\n" + "|".join(["-"] * 200) + "\n" + "a\n" * 300))

    def test_table_rule_never_counts_where_the_browser_builds_no_table(self) -> None:
        """G2 review B1: each input holds a header + delimiter + rows that,
        counted naively, are over 25,000 cells, but GFM builds NO table there
        (measured with the real parser in review). The control line proves
        the same lines ARE counted at the top level."""
        head = "|".join(["Col"] * 40)
        delim = "|".join(["--"] * 40)
        rows = "".join(f"item{i % 10}\n" for i in range(740))  # 40 x 741 = 29,640
        table = head + "\n" + delim + "\n" + rows
        self.assertEqual(structure_violation(table), "table")  # control

        a40 = "|".join(["a"] * 40)
        d40 = "|".join(["-"] * 40)
        no_table = {
            "lazy line after a list item": "- note\n" + table,
            "lazy line after a quote": "> q\n" + table,
            "lazy line after a footnote definition": "[^1]: n\n" + table,
            "inside an HTML comment": "<!--\n" + table + "-->",
            "inside a div (no blank line)": "<div>\n" + table + "</div>",
            "inside pre, across a blank line": "<pre>\n\n" + table + "</pre>",
            "inside script, across a blank line": "<script>\n\n" + table + "</script>",
            "fence opened in a list item": "- ```\n  " + a40 + "\n  " + d40 + "\n" + "  x\n" * 640 + "  ```",
            "fence opened in an ordered item": "1. ```\n   " + a40 + "\n   " + d40 + "\n" + "   x\n" * 640,
            "fence in a list item, unindented closer-like line": "- ```\nx\n```\n\n" + table,
            "delimiter row is a list item": head + "\n- " + delim + "\n" + rows,
            "tab-indented header": "\t" + table,
            "delimiter indented 4": head + "\n    " + delim + "\n" + rows,
            # Second review. A: a backtick line whose info string holds a
            # backtick is a paragraph, so the next ``` OPENS a fence.
            "A: backtick in the info string": "```git log``` shows it.\n```\n\n" + table,
            "A: smallest form": "```a`b\n```\n\n" + table,
            # B: a closing ::: ends the fence inside it; the next ``` opens one.
            "B: directive closes a fence": ":::note\n```\n:::\n```\n\n" + table,
            # C: an HTML block in a container, then a fence.
            "C: div in a quote, then a fence": "> <div>\n```\n\n" + table,
            "C: div in a list item, then a fence": "- <div>\n```\n\n" + table,
            "C: div in a footnote, then a fence": "[^1]: <div>\n```\n\n" + table,
            "C: HTML block ended by :::": ":::note\n<div>\n:::\n```\n\n" + table,
            # D: a `<` paragraph line, then a block that runs on.
            "D: lone < then a comment": "<\n<!--\n\n" + table,
            "D: lone < then script": "<\n<script\n\n" + table,
            "D: >< then a fence": "><\n```\n\n" + table,
            "D: <b> row then an indented ~~~": head + "\n" + delim + "\n<b>x\n ~~~\n\n" + table[:-18],  # 40 x 738
        }
        for label, text in no_table.items():
            with self.subTest(case=label):
                self.assertLessEqual(len(text), MAX_CONTENT_LENGTH)
                self.assertIsNone(structure_violation(text))

    def test_a_lone_pipe_is_no_header_row(self) -> None:
        """Second review: "|" over "-|" builds no table in the browser."""
        with mock.patch.object(guard, "MAX_TABLE_CELLS", 2):
            self.assertIsNone(structure_violation("|\n-|\nx\nx"))
            self.assertEqual(structure_violation("a\n-|\nx\nx"), "table")  # control: 1 x 3

    def test_each_rule_fires(self) -> None:
        cases = {
            "nesting": ">" * 200 + " hi",
            "brackets": "[" * 600,
            "directives": ":::a\n" * 20,
            "www": "www.a" * 40,
            "html": "a<?" * 200,
            "table": _table(300, 100),
        }
        for rule, text in cases.items():
            with self.subTest(rule=rule):
                self.assertEqual(structure_violation(text), rule)

    def test_never_raises(self) -> None:
        odd = [
            "",
            " ",
            "\n\n\n",
            "\r\n\r\r\n",
            "\t\t\t",
            "\x00" * 100,
            "\ud800",  # lone high surrogate
            "\udfff" * 50,
            "a\ud800b\udc00c",
            "\U0001F600" * 2000,
            "[^" + "\U0001F600" * 600 + "]: >",
            "|" * 5000,
            "-|" * 2500,
            "`" * 5000,
            "\\" * 5000,
            "x" * 200_000,
            "<!" * 5000,
            ":" * 5000,
        ]
        for text in odd:
            with self.subTest(sample=repr(text[:20])):
                structure_violation(text)  # must not raise
        self.assertIsNone(structure_violation(None))  # type: ignore[arg-type]
        self.assertIsNone(structure_violation(123))  # type: ignore[arg-type]

    def test_max_length_adversarial_inputs_are_refused(self) -> None:
        shapes = [
            ">" * MAX_CONTENT_LENGTH,
            # Not "- " to the end: a line of only "-" and spaces is a
            # thematic break, not nesting (the browser agrees).
            "- " * (MAX_CONTENT_LENGTH // 2 - 1) + "x",
            "[" * MAX_CONTENT_LENGTH,
            "www._" * (MAX_CONTENT_LENGTH // 5),
            "a<?" * (MAX_CONTENT_LENGTH // 3),
            ":::a\n" * (MAX_CONTENT_LENGTH // 5),
            "\t" * (MAX_CONTENT_LENGTH - 2) + "- ",
            "[^a]: " * (MAX_CONTENT_LENGTH // 6),
            # 192 header columns over short padded rows.
            "|".join(["a"] * 192) + "\n" + "|".join(["-"] * 192) + "\n" + "a\n" * 2100,
        ]
        for text in shapes:
            with self.subTest(sample=repr(text[:12])):
                self.assertLessEqual(len(text), MAX_CONTENT_LENGTH)
                self.assertIsNotNone(structure_violation(text))

    def test_scan_is_linear_on_inputs_it_accepts(self) -> None:
        """Inputs the rule accepts are scanned to the end, so they are where
        a quadratic step would show. 40x the max length of each shape must
        finish well inside a generous bound (a quadratic scan of 200,000
        characters would take minutes)."""
        n = 40 * MAX_CONTENT_LENGTH
        shapes = [
            " " * n,  # one blank line
            "-" * n,  # one thematic break (backward look)
            ("a|" * 50 + "\n") * (n // 101),  # header candidates
            # Delimiter rows with no header (two in a row WOULD be a table:
            # the first is a valid header row).
            ("|" + "-|" * 50 + "\n\n") * (n // 103),
            "]" * n,
            "<" * n,
            "\\" * n,
            "x" * n,
            ("```\n" + "a|b\n-|-\n") * (n // 12),
            "[^" + "a" * (n - 2),
        ]
        start = time.perf_counter()
        for text in shapes:
            with self.subTest(sample=repr(text[:12])):
                self.assertIsNone(structure_violation(text))
        self.assertLess(time.perf_counter() - start, 30.0)

    def test_newline_normalisation(self) -> None:
        self.assertEqual(normalize_newlines("a\r\nb\rc\n"), "a\nb\nc\n")
        self.assertTrue(same_body("a\r\nb", "a\nb"))
        self.assertTrue(same_body("a\rb", "a\r\nb"))
        self.assertFalse(same_body("a\nb ", "a\nb"))
        self.assertFalse(same_body("a", None))


# ---------------------------------------------------------------------------
# Every write path.
# ---------------------------------------------------------------------------

OVER = "intro\n" + ">" * 4900 + " hi\nend"  # nesting
OVER_CRLF = OVER.replace("\n", "\r\n")
OTHER_OVER = "- " * 2400 + "x"  # nesting, a different body
STRANGER = "stranger@example.com"
POST_MESSAGE = thread_service.THREAD_TOO_COMPLEX_MESSAGE
COMMENT_MESSAGE = thread_service.COMMENT_TOO_COMPLEX_MESSAGE


class _GuardFixture(_ResubmitFixture):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(structure_violation(OVER), "nesting")
        self.assertEqual(structure_violation(OTHER_OVER), "nesting")
        self.assertLessEqual(len(OVER_CRLF), MAX_CONTENT_LENGTH)

    def _assert_422(self, resp, message: str = POST_MESSAGE) -> None:
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertEqual(resp.json(), {"detail": message})

    def _threads(self, widget_id: int) -> list[ThreadV2]:
        self.db.expire_all()
        return self.db.query(ThreadV2).filter(ThreadV2.component_id == widget_id).all()

    def _comment(self, thread: ThreadV2, *, content: str, author: str = VIEWER) -> ThreadCommentV2:
        comment = ThreadCommentV2(
            thread_id=thread.id,
            content=content,
            author_email=author,
            author_name=author.split("@")[0],
            mentions=[],
            up_count=0,
            down_count=0,
            created_at=thread_service._utc_now(),
        )
        self.db.add(comment)
        self.db.commit()
        self.db.refresh(comment)
        return comment

    def _comment_row(self, comment_id: int) -> ThreadCommentV2:
        self.db.expire_all()
        return self.db.query(ThreadCommentV2).filter(ThreadCommentV2.id == comment_id).one()


class CreatePaths(_GuardFixture):
    def test_thread_create_rejected_and_nothing_written(self) -> None:
        widget = self._widget("g2-create")
        resp = self.client.post(
            "/data/threads/component/g2-create",
            json={"title": "T", "content": OVER, "mentions": []},
            headers=self._auth(AUTHOR),
        )
        self._assert_422(resp)
        self.assertEqual(self._threads(widget.id), [])
        # An editor's (auto-approved) create is refused the same way.
        resp = self.client.post(
            "/data/threads/component/g2-create",
            json={"title": "T", "content": OTHER_OVER, "mentions": []},
            headers=self._auth(EDITOR),
        )
        self._assert_422(resp)
        self.assertEqual(self._threads(widget.id), [])
        self.assertEqual(self.db.query(ThreadRevisionV2).count(), 0)

    def test_thread_create_realistic_body_still_201(self) -> None:
        self._widget("g2-create-ok")
        resp = self.client.post(
            "/data/threads/component/g2-create-ok",
            json={"title": "T", "content": "Summary\n\n" + _table(10, 8), "mentions": []},
            headers=self._auth(AUTHOR),
        )
        self.assertEqual(resp.status_code, 201, resp.text)

    def test_comment_create_rejected_and_nothing_written(self) -> None:
        widget = self._widget("g2-comment-create")
        thread = self._approved(widget)
        resp = self.client.post(
            f"/data/threads/{thread.id}/comments",
            json={"content": OVER, "mentions": []},
            headers=self._auth(VIEWER),
        )
        self._assert_422(resp, COMMENT_MESSAGE)
        self.db.expire_all()
        self.assertEqual(self.db.query(ThreadCommentV2).count(), 0)
        self.assertEqual(self._live(thread.id).comment_count, 0)
        ok = self.client.post(
            f"/data/threads/{thread.id}/comments",
            json={"content": "Looks good, thanks!", "mentions": []},
            headers=self._auth(VIEWER),
        )
        self.assertEqual(ok.status_code, 201, ok.text)

    def test_unauthorised_create_status_does_not_depend_on_the_body(self) -> None:
        widget = self._widget("g2-create-403")
        thread = self._approved(widget)
        pending = self._pending(widget)
        for content in ("hello", OVER):
            with self.subTest(over=content == OVER):
                resp = self.client.post(
                    "/data/threads/component/g2-create-403",
                    json={"title": "T", "content": content, "mentions": []},
                    headers=self._auth(STRANGER),
                )
                self.assertEqual(resp.status_code, 403, resp.text)
                resp = self.client.post(
                    "/data/threads/component/no-such-widget",
                    json={"title": "T", "content": content, "mentions": []},
                    headers=self._auth(AUTHOR),
                )
                self.assertEqual(resp.status_code, 404, resp.text)
                resp = self.client.post(
                    f"/data/threads/{thread.id}/comments",
                    json={"content": content, "mentions": []},
                    headers=self._auth(STRANGER),
                )
                self.assertEqual(resp.status_code, 403, resp.text)
                # Comments on a pending thread are a 404 for everyone.
                resp = self.client.post(
                    f"/data/threads/{pending.id}/comments",
                    json={"content": content, "mentions": []},
                    headers=self._auth(VIEWER),
                )
                self.assertEqual(resp.status_code, 404, resp.text)


class EditPaths(_GuardFixture):
    def test_staged_edit_of_approved_post(self) -> None:
        widget = self._widget("g2-stage")
        thread = self._approved(widget, content=OVER)
        # Changed body, over the limit: refused, nothing staged.
        self._assert_422(self._patch(thread.id, {"title": "T2", "content": OTHER_OVER}))
        self.assertEqual(self._revisions(thread.id), [])
        # Unchanged over-limit body, changed title: staged.
        resp = self._patch(thread.id, {"title": "Fixed title", "content": OVER})
        self.assertEqual(resp.status_code, 200, resp.text)
        (staged,) = self._revisions(thread.id)
        self.assertEqual((staged.status, staged.title), ("pending", "Fixed title"))

    def test_staged_edit_crlf_only_difference_is_unchanged(self) -> None:
        widget = self._widget("g2-stage-crlf")
        thread = self._approved(widget, content=OVER)
        resp = self._patch(thread.id, {"title": "Fixed title", "content": OVER_CRLF})
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = self._patch(thread.id, {"title": "Fixed again", "content": OVER.replace("\n", "\r")})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_editor_edit_of_own_approved_post(self) -> None:
        widget = self._widget("g2-editor")
        thread = self._approved(widget, author_email=EDITOR, content=OVER)
        self._assert_422(self._patch(thread.id, {"content": OTHER_OVER}, email=EDITOR))
        self.assertEqual(self._live(thread.id).content, OVER)
        self.assertEqual(self._revisions(thread.id), [])
        resp = self._patch(thread.id, {"title": "Fixed", "content": OVER_CRLF}, email=EDITOR)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["applied"])
        self.assertEqual(self._live(thread.id).title, "Fixed")

    def test_edit_of_pending_post(self) -> None:
        widget = self._widget("g2-pending")
        thread = self._pending(widget, content=OVER)
        self._assert_422(self._patch(thread.id, {"title": "T2", "content": OTHER_OVER}))
        live = self._live(thread.id)
        self.assertEqual((live.title, live.content, live.edit_count or 0), ("Declined title", OVER, 0))
        resp = self._patch(thread.id, {"title": "Fixed", "content": OVER})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._live(thread.id).title, "Fixed")
        # A CRLF-only difference from the stored body is "unchanged" too.
        resp = self._patch(thread.id, {"title": "Fixed again", "content": OVER_CRLF})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._live(thread.id).title, "Fixed again")

    def test_editor_author_may_publish_their_own_pending_edit_text(self) -> None:
        """N1, intended: an editor-author's PATCH carrying the text of a
        pending revision of the same thread is accepted (with `overwrite`):
        it is the same text an approve would publish."""
        widget = self._widget("g2-editor-pending")
        thread = self._approved(widget, author_email=EDITOR)
        self._insert_revision(thread, version=2, content=OVER, title="Pending")
        resp = self._patch(thread.id, {"content": OVER, "overwrite": True}, email=EDITOR)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._live(thread.id).content, OVER)

    def test_pending_baseline_is_never_taken_from_another_thread(self) -> None:
        widget = self._widget("g2-other-thread")
        other = self._approved(widget)
        self._insert_revision(other, version=2, content=OVER, title="Pending elsewhere")
        thread = self._approved(widget, title="Mine")
        self._assert_422(self._patch(thread.id, {"content": OVER}))
        self.assertEqual(self._revisions(thread.id), [])

    def test_update_pending_edit(self) -> None:
        widget = self._widget("g2-update-pending")
        thread = self._approved(widget)  # ordinary live body
        pending = self._insert_revision(thread, version=2, content=OVER, title="Proposed")
        # Changed body: refused, the pending edit is untouched.
        self._assert_422(self._patch(thread.id, {"title": "P2", "content": OTHER_OVER}))
        (row,) = self._revisions(thread.id)
        self.assertEqual((row.id, row.title, row.content, row.edit_count or 0), (pending.id, "Proposed", OVER, 0))
        # The pending edit's own body re-sent with a new title: updated in place.
        resp = self._patch(thread.id, {"title": "P3", "content": OVER_CRLF})
        self.assertEqual(resp.status_code, 200, resp.text)
        (row,) = self._revisions(thread.id)
        self.assertEqual((row.id, row.title), (pending.id, "P3"))
        # An ordinary body is still accepted.
        resp = self._patch(thread.id, {"content": "a simpler proposal"})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_comment_edit(self) -> None:
        widget = self._widget("g2-comment-edit")
        thread = self._approved(widget)
        comment = self._comment(thread, content=OVER)
        resp = self.client.patch(
            f"/data/threads/comments/{comment.id}", json={"content": OTHER_OVER}, headers=self._auth(VIEWER)
        )
        self._assert_422(resp, COMMENT_MESSAGE)
        row = self._comment_row(comment.id)
        self.assertEqual((row.content, row.edited_at), (OVER, None))
        resp = self.client.patch(
            f"/data/threads/comments/{comment.id}", json={"content": OVER_CRLF}, headers=self._auth(VIEWER)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = self.client.patch(
            f"/data/threads/comments/{comment.id}", json={"content": "short now"}, headers=self._auth(VIEWER)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._comment_row(comment.id).content, "short now")

    def test_unauthorised_edit_status_does_not_depend_on_the_body(self) -> None:
        widget = self._widget("g2-edit-403")
        thread = self._approved(widget, content=OVER)
        comment = self._comment(thread, content="fine")
        for content in ("hello", OTHER_OVER):
            with self.subTest(over=content == OTHER_OVER):
                # Not the author.
                self.assertEqual(self._patch(thread.id, {"content": content}, email=VIEWER).status_code, 403)
                # No view access at all.
                self.assertEqual(self._patch(thread.id, {"content": content}, email=STRANGER).status_code, 403)
                resp = self.client.patch(
                    f"/data/threads/comments/{comment.id}", json={"content": content}, headers=self._auth(AUTHOR)
                )
                self.assertEqual(resp.status_code, 403, resp.text)
                self.assertEqual(self._patch(999999, {"content": content}).status_code, 404)
        self.assertEqual(self._revisions(thread.id), [])
        self.assertEqual(self._comment_row(comment.id).content, "fine")

    def test_rejected_thread_patch_keeps_its_409(self) -> None:
        widget = self._widget("g2-rejected-409")
        thread = self._rejected(widget, content=OVER)
        resp = self._patch(thread.id, {"content": OTHER_OVER})
        self.assertEqual(resp.status_code, 409, resp.text)


class ResubmitPaths(_GuardFixture):
    def test_resubmit_declined_thread(self) -> None:
        widget = self._widget("g2-resubmit")
        # Declining an over-limit pending post works (reject never runs the rule).
        thread = self._rejected(widget, content=OVER)
        self._assert_422(self._resubmit(thread.id, self._body(title="T2", content=OTHER_OVER)))
        live = self._live(thread.id)
        self.assertEqual((live.status, live.content, live.resubmission_count), ("rejected", OVER, 0))
        resp = self._resubmit(thread.id, self._body(title="Fixed title", content=OVER_CRLF))
        self.assertEqual(resp.status_code, 200, resp.text)
        live = self._live(thread.id)
        self.assertEqual((live.status, live.title, live.resubmission_count), ("pending", "Fixed title", 1))

    def test_resubmit_declined_thread_ordinary_body(self) -> None:
        widget = self._widget("g2-resubmit-ok")
        thread = self._rejected(widget, content=OVER)
        resp = self._resubmit(thread.id, self._body(content="much simpler"))
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_resubmit_declined_edit(self) -> None:
        widget = self._widget("g2-rework")
        thread = self._approved(widget)
        declined = self._insert_revision(
            thread,
            version=2,
            status="rejected",
            content=OVER,
            title="Declined edit",
            reviewed_at=thread_service._utc_now(),
            reviewed_by_email=EDITOR,
            reviewed_by_name="editor",
        )
        self._assert_422(self._rework(thread.id, declined.id, self._body(title="R", content=OTHER_OVER)))
        self.assertEqual([r.id for r in self._revisions(thread.id)], [declined.id])
        resp = self._rework(thread.id, declined.id, self._body(title="Fixed", content=OVER_CRLF))
        self.assertEqual(resp.status_code, 200, resp.text)
        rework = [r for r in self._revisions(thread.id) if r.id != declined.id]
        self.assertEqual([(r.status, r.resubmission_of_id) for r in rework], [("pending", declined.id)])

    def test_resubmit_declined_edit_live_text_is_a_baseline(self) -> None:
        """The other baseline of a declined-edit rework: the live thread's
        content (stored text, shown beside the form)."""
        widget = self._widget("g2-rework-live")
        thread = self._approved(widget, content=OVER)
        declined = self._insert_revision(
            thread,
            version=2,
            status="rejected",
            content="an ordinary declined edit",
            title="Declined edit",
            reviewed_at=thread_service._utc_now(),
            reviewed_by_email=EDITOR,
            reviewed_by_name="editor",
        )
        # A changed over-limit body is still refused...
        self._assert_422(self._rework(thread.id, declined.id, self._body(title="R", content=OTHER_OVER)))
        # ...but the live text (CRLF variant, new title) is accepted.
        resp = self._rework(thread.id, declined.id, self._body(title="Back to live", content=OVER_CRLF))
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_unauthorised_resubmit_status_does_not_depend_on_the_body(self) -> None:
        widget = self._widget("g2-resubmit-403")
        thread = self._rejected(widget, content=OVER)
        for content in ("hello", OTHER_OVER):
            with self.subTest(over=content == OTHER_OVER):
                resp = self._resubmit(thread.id, self._body(content=content), email=VIEWER)
                self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(self._live(thread.id).status, "rejected")

    def test_unauthorised_rework_status_does_not_depend_on_the_body(self) -> None:
        widget = self._widget("g2-rework-403")
        thread = self._approved(widget)
        other = self._approved(widget, title="Other thread")
        declined = self._insert_revision(
            thread,
            version=2,
            status="rejected",
            content=OVER,
            reviewed_at=thread_service._utc_now(),
            reviewed_by_email=EDITOR,
            reviewed_by_name="editor",
        )
        for content in ("hello", OTHER_OVER):
            with self.subTest(over=content == OTHER_OVER):
                # Not the submitter.
                resp = self._rework(thread.id, declined.id, self._body(content=content), email=VIEWER)
                self.assertEqual(resp.status_code, 403, resp.text)
                # The revision belongs to another thread.
                resp = self._rework(other.id, declined.id, self._body(content=content))
                self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual([r.id for r in self._revisions(thread.id)], [declined.id])


class PatchPrecedence(_GuardFixture):
    """G2 review S1: on PATCH every pre-existing 409 still wins over the new
    422. Each case sends an over-limit body and an ordinary body and expects
    the SAME 409 code for both."""

    def _code(self, resp) -> str:
        self.assertEqual(resp.status_code, 409, resp.text)
        detail = resp.json()["detail"]
        return detail["code"] if isinstance(detail, dict) else detail

    def _declined(self, thread, *, version: int = 2, content: str = "declined text", title: str = "Declined edit"):
        return self._insert_revision(
            thread,
            version=version,
            status="rejected",
            content=content,
            title=title,
            reviewed_at=thread_service._utc_now(),
            reviewed_by_email=EDITOR,
            reviewed_by_name="editor",
        )

    def test_declined_edit_open_u5(self) -> None:
        widget = self._widget("g2-p-u5")
        thread = self._approved(widget)
        self._declined(thread)
        codes = {self._code(self._patch(thread.id, {"title": "T", "content": body})) for body in (OTHER_OVER, "ordinary")}
        self.assertEqual(codes, {"declined_edit_open"})

    def test_earlier_revisions_pending(self) -> None:
        widget = self._widget("g2-p-earlier")
        thread = self._approved(widget, author_email=EDITOR)
        self._insert_revision(thread, version=2, content="pending text", title="P")
        codes = {
            self._code(self._patch(thread.id, {"content": body}, email=EDITOR)) for body in (OTHER_OVER, "ordinary")
        }
        self.assertEqual(codes, {"earlier_revisions_pending"})

    def test_u10_unchanged_resubmission_on_a_pending_resubmitted_thread(self) -> None:
        widget = self._widget("g2-p-u10")
        for declined_text in (OVER, "ordinary declined text"):
            with self.subTest(over=declined_text == OVER):
                thread = self._rejected(widget, content=declined_text)
                resp = self._resubmit(thread.id, self._body(content="simpler rework"))
                self.assertEqual(resp.status_code, 200, resp.text)
                # Back to the declined text: U10, whatever its structure.
                resp = self._patch(thread.id, {"title": "Declined title", "content": declined_text, "mentions": []})
                self.assertEqual(self._code(resp), "unchanged_resubmission")
                self.assertEqual(self._live(thread.id).content, "simpler rework")

    def test_u4_on_updating_a_pending_rework(self) -> None:
        widget = self._widget("g2-p-u4")
        for declined_text in (OVER, "ordinary declined text"):
            with self.subTest(over=declined_text == OVER):
                thread = self._approved(widget)
                declined = self._declined(thread, content=declined_text)
                resp = self._rework(thread.id, declined.id, self._body(title="Declined edit", content="simpler rework"))
                self.assertEqual(resp.status_code, 200, resp.text)
                # Updating the pending rework back to the declined text.
                resp = self._patch(thread.id, {"title": "Declined edit", "content": declined_text, "mentions": []})
                self.assertEqual(self._code(resp), "unchanged_resubmission")

    def test_u4_no_change_on_updating_a_pending_rework(self) -> None:
        widget = self._widget("g2-p-u4-live")
        for live_text in (OVER, "ordinary live text"):
            with self.subTest(over=live_text == OVER):
                thread = self._approved(widget, content=live_text)
                declined = self._declined(thread)
                resp = self._rework(thread.id, declined.id, self._body(title="Declined edit", content="simpler rework"))
                self.assertEqual(resp.status_code, 200, resp.text)
                # Updating the pending rework to the live version.
                resp = self._patch(thread.id, {"title": thread.title, "content": live_text, "mentions": []})
                self.assertEqual(self._code(resp), "no_change")


class ReworkAndMentionPaths(_GuardFixture):
    """Second review: the editor-author rework path keeps its 409, is still
    checked (inside `_apply_editor_edit`), and a comment edit that adds a
    mention with an over-limit body writes no notification."""

    def _editor_declined(self, widget, *, content: str = OVER):
        thread = self._approved(widget, author_email=EDITOR)
        declined = self._insert_revision(
            thread,
            version=2,
            status="rejected",
            content=content,
            title="Declined edit",
            reviewed_at=thread_service._utc_now(),
            reviewed_by_email=EDITOR2,
            reviewed_by_name="editor2",
        )
        return thread, declined

    def test_editor_rework_keeps_earlier_revisions_pending_409(self) -> None:
        widget = self._widget("g2-rework-editor-409")
        thread, declined = self._editor_declined(widget)
        self._insert_revision(thread, version=3, content="someone's pending edit", title="P")
        codes = set()
        for body in (OTHER_OVER, "ordinary rework"):
            resp = self._rework(thread.id, declined.id, self._body(title="R", content=body), email=EDITOR)
            self.assertEqual(resp.status_code, 409, resp.text)
            codes.add(resp.json()["detail"]["code"])
        self.assertEqual(codes, {"earlier_revisions_pending"})

    def test_editor_rework_is_still_checked(self) -> None:
        widget = self._widget("g2-rework-editor")
        thread, declined = self._editor_declined(widget)
        self._assert_422(self._rework(thread.id, declined.id, self._body(title="R", content=OTHER_OVER), email=EDITOR))
        self.assertEqual(self._live(thread.id).content, "live body")
        self.assertEqual([r.id for r in self._revisions(thread.id)], [declined.id])
        # The declined edit's own text (CRLF variant) goes live.
        resp = self._rework(thread.id, declined.id, self._body(title="Fixed", content=OVER_CRLF), email=EDITOR)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._live(thread.id).title, "Fixed")

    def test_comment_edit_adding_a_mention_with_an_over_limit_body(self) -> None:
        widget = self._widget("g2-comment-mention")
        self._mentionables(widget)
        thread = self._approved(widget)
        comment = self._comment(thread, content="fine")
        before = self.db.query(NotificationV2).count()
        resp = self.client.patch(
            f"/data/threads/comments/{comment.id}",
            json={
                "content": OTHER_OVER + " @MentionedPerson",
                "mentions": [{"email": MENTION_EMAIL, "name": "Mentioned Person", "token": "MentionedPerson"}],
            },
            headers=self._auth(VIEWER),
        )
        self._assert_422(resp, COMMENT_MESSAGE)
        self.db.expire_all()
        self.assertEqual(self.db.query(NotificationV2).count(), before)
        row = self._comment_row(comment.id)
        self.assertEqual((row.content, row.mentions), ("fine", []))


class DecisionPaths(_GuardFixture):
    """Approve and decline never run the rule: proven twice, by deciding
    over-limit rows and by making the rule raise during the decision."""

    def _rule_must_not_run(self):
        return mock.patch.object(
            thread_service, "structure_violation", side_effect=AssertionError("rule ran")
        )

    def test_approve_and_decline_over_limit_pending_posts(self) -> None:
        widget = self._widget("g2-decide")
        first = self._pending(widget, content=OVER)
        second = self._pending(widget, content=OTHER_OVER)
        with self._rule_must_not_run():
            self.assertEqual(self._approve_thread(first.id).status_code, 200)
            self.assertEqual(self._reject_thread(second.id).status_code, 200)
        self.assertEqual(self._live(first.id).status, "approved")
        self.assertEqual(self._live(second.id).status, "rejected")

    def test_approve_and_decline_over_limit_pending_edits(self) -> None:
        widget = self._widget("g2-decide-rev")
        thread = self._approved(widget)
        rev = self._insert_revision(thread, version=2, content=OVER)
        with self._rule_must_not_run():
            self.assertEqual(self._approve(thread.id, rev.id).status_code, 200)
        self.assertEqual(self._live(thread.id).content, OVER)
        rev3 = self._insert_revision(thread, version=3, content=OTHER_OVER)
        with self._rule_must_not_run():
            self.assertEqual(self._reject(thread.id, rev3.id).status_code, 200)

    def test_votes_and_reads_never_run_the_rule(self) -> None:
        widget = self._widget("g2-votes")
        thread = self._approved(widget, content=OVER)
        comment = self._comment(thread, content=OVER)
        with self._rule_must_not_run():
            self.assertEqual(
                self.client.put(
                    f"/data/threads/{thread.id}/vote", json={"value": 1}, headers=self._auth(VIEWER)
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.put(
                    f"/data/threads/comments/{comment.id}/vote", json={"value": -1}, headers=self._auth(AUTHOR)
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.get(f"/data/threads/{thread.id}", headers=self._auth(VIEWER)).status_code, 200
            )
            self.assertEqual(
                self.client.get("/data/threads/component/g2-votes", headers=self._auth(VIEWER)).status_code, 200
            )


if __name__ == "__main__":
    unittest.main()
