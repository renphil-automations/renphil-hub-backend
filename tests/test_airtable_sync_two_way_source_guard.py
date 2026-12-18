"""2-way sync needs the middleware source (phase C-3; owner 2026-12-18).

Until C-3 the guard refused 2-way together with the middleware source. C-3
inverts it: the middleware source is the only path 2-way writes go through,
so it is the DIRECT source (or a source setting that can't be read) that is
refused now (`airtable_reader.two_way_source_problem`):

  - the writer: `two_way.make_writer` refuses before a sink is built, so no
    click and no run addition is sent. (Only the tests' in-memory sink,
    `two_way.SINK_FACTORY`, gets past on the direct source: every "direct
    source" test elsewhere that writes relies on it.)
  - Accept Hub: not offered on an item while no writer can be built
    (`two_way.accept_hub_problem`), and refused with the writer's own text
    if asked for anyway; every other choice still works
  - the mode switch: PUT /mode refuses switching TO `two_way`; switching to
    `one_way` is always allowed
  - the status: `config_error` names the problem when 2-way is already on
  - a run: NOT refused. A database left in 2-way on the direct source keeps
    its 1-way side; its additions stop once per run, at the first one
    (one `airtable_auto_write_stopped` row: test_airtable_sync_two_way_additions)

The middleware side (accepted on PUT /mode, at a run's start and in the
status; nothing sent while a switch is off) is in
test_airtable_sync_two_way_middleware.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

# First: the assignments module (through phase 6) sets the test environment
# before importing the app.
from tests.test_airtable_sync_two_way_assignments import CHANGED, AssignmentFixture, key  # isort: skip
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2  # noqa: E402
from app.services.airtable_sync import airtable_reader, middleware_sink, two_way  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError, get_settings_row  # noqa: E402

CODE = airtable_reader.TWO_WAY_SOURCE_CODE
DIRECT = airtable_reader.DIRECT_SOURCE_REFUSAL
MODE_URL = "/v2/airtable-sync/mode"


class ProblemTests(unittest.TestCase):
    # (Rewritten for C-3: was "direct sources are fine".)
    def test_direct_sources_are_the_problem(self) -> None:
        for value in (None, "", "  ", "airtable", " Airtable "):
            self.assertEqual(airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE=value)), DIRECT, value)
        self.assertEqual(airtable_reader.two_way_source_problem(SimpleNamespace()), DIRECT)

    # (Rewritten for C-3: was "the middleware source is a problem".)
    def test_the_middleware_source_is_fine(self) -> None:
        for value in ("middleware", " Middleware "):
            self.assertIsNone(airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE=value)), value)

    def test_an_unreadable_source_is_a_problem_too(self) -> None:
        problem = airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE="copies"))
        self.assertIn("AIRTABLE_SYNC_SOURCE", problem)

    def test_the_text_is_plain_and_defined_once(self) -> None:
        self.assertEqual(DIRECT, "2-way sync is not available while the sync reads Airtable directly.")
        self.assertIs(two_way.DIRECT_SOURCE_REFUSAL, DIRECT)
        self.assertNotIn("—", DIRECT)
        self.assertNotIn("§", DIRECT)
        self.assertFalse(hasattr(airtable_reader, "TWO_WAY_SOURCE_MESSAGE"))  # deleted in C-3


class GuardFixture(AssignmentFixture):
    def middleware(self) -> None:
        """The source switched to the middleware, fully configured."""
        self.settings.AIRTABLE_SYNC_SOURCE = "middleware"
        self.settings.AIRTABLE_MIDDLEWARE_URL = "https://middleware.example.test"
        self.settings.AIRTABLE_MIDDLEWARE_API_KEY = "test-key"

    def no_test_sink(self):
        """The direct source as production has it: no in-memory sink."""
        return mock.patch.object(two_way, "SINK_FACTORY", None)

    def mode(self) -> str:
        self.db.expire_all()
        return get_settings_row(self.db).sync_mode

    def put_mode(self, mode: str):
        body = {"mode": mode, "review_scopes": False, "review_assignments": False}
        return self.client.put(MODE_URL, json=body, headers=self.auth(ADMIN_EMAIL))

    def status(self) -> dict:
        res = self.client.get("/v2/airtable-sync/status", headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["data"]


class WriterTests(GuardFixture):
    # (Rewritten for C-3: was "no sink is built" on the middleware source.)
    def test_the_middleware_source_builds_the_real_sink_and_sends_nothing(self) -> None:
        self.middleware()
        with self.no_test_sink(), mock.patch("requests.Session.request", side_effect=AssertionError("a request was sent")):
            writer = two_way.make_writer(self.settings)
        self.assertIsInstance(writer.sink, middleware_sink.MiddlewareSink)
        self.assertFalse(writer.sink.config.writes_on)  # AIRTABLE_MIDDLEWARE_WRITES is not set

    def test_an_unreadable_source_builds_no_sink_either(self) -> None:
        self.settings.AIRTABLE_SYNC_SOURCE = "copies"
        with self.assertRaises(AirtableSyncError) as ctx:
            two_way.make_writer(self.settings)  # even with the test sink installed
        self.assertEqual(ctx.exception.code, CODE)
        self.assertEqual(self.sink.profiles, [])

    def test_the_direct_source_has_no_writer(self) -> None:
        with self.no_test_sink():
            for source in (None, "", "airtable", " Airtable "):
                self.settings.AIRTABLE_SYNC_SOURCE = source
                with self.assertRaises(AirtableSyncError) as ctx:
                    two_way.make_writer(self.settings)
                self.assertEqual((ctx.exception.code, ctx.exception.message), (CODE, DIRECT), source)
        self.assertEqual(self.sink.calls, [])

    def test_only_the_tests_in_memory_sink_gets_past(self) -> None:
        sink = two_way.make_writer(self.settings).sink
        self.assertIsInstance(sink, middleware_sink.MiddlewareSink)
        self.assertIs(sink._session, self.sink)  # the fake session: nothing leaves the process

    # (Rewritten for C-3: was "the guard comes before the in-memory sink".)
    def test_the_middleware_source_uses_the_installed_sink(self) -> None:
        self.middleware()
        two_way.make_writer(self.settings, profile=middleware_sink.PROFILE_RUN)
        self.assertEqual(self.sink.profiles, [middleware_sink.PROFILE_RUN])


class ClickTests(GuardFixture):
    # (Rewritten for C-3: was "Accept Hub is refused before any call" on the middleware.)
    def test_accept_hub_works_on_the_middleware_source(self) -> None:
        item = self.changed_item()
        self.switch()
        self.middleware()
        self.settings.AIRTABLE_MIDDLEWARE_WRITES = "on"  # the test sink follows the app's own switches
        self.assertEqual(self.listed_choices(item.id)[0], "accept_hub")
        self.answer_ok(item.id)
        self.assertEqual([c[0] for c in self.sink.calls if c[0] != "GET"], ["PATCH"])

    # (Rewritten for C-3: was "a simulated write is refused too" on the middleware.)
    def test_a_simulated_write_on_the_middleware_source_only_reads(self) -> None:
        item = self.changed_item()  # the table's switch is off
        self.middleware()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        self.assertEqual({c[0] for c in self.sink.calls}, {"GET"})

    def test_keep_in_hub_only_needs_no_writer(self) -> None:
        item = self.changed_item()
        with self.no_test_sink():
            self.answer_ok(item.id, "keep_hub")
        self.assertEqual(self.sink.calls, [])

    def test_accept_hub_is_not_offered_on_the_direct_source(self) -> None:
        item = self.changed_item()
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])  # the test sink is there
        with self.no_test_sink():
            self.assertEqual(self.listed_choices(item.id), ["keep_hub"])
        self.middleware()
        with self.no_test_sink():
            self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])

    def test_a_click_on_the_direct_source_is_refused_with_the_writers_text(self) -> None:
        item = self.changed_item()
        self.switch()
        with self.no_test_sink():
            detail = self.refused(item.id, CODE)
        self.assertEqual(detail["message"], DIRECT)
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_a_simulated_write_on_the_direct_source_is_refused_too(self) -> None:
        item = self.changed_item()  # the switch is off
        with self.no_test_sink():
            self.refused(item.id, CODE)
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    # (Rewritten for C-3: was "back on the direct source the click works".)
    def test_an_item_raised_with_accept_hub_is_answered_after_it_was_hidden(self) -> None:
        item = self.changed_item()
        self.middleware()
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.settings.AIRTABLE_SYNC_SOURCE = "airtable"  # back on the direct source
        with self.no_test_sink():
            self.assertEqual(self.listed_choices(item.id), ["keep_hub"])
            self.refused(item.id, CODE)
            out = self.answer_ok(item.id, "keep_hub")
        self.assertEqual(out["item"]["resolution"], "keep_hub")
        self.assertEqual(self.sink.calls, [])
        # Keep in Hub only is remembered as in any 2-way click: the next run asks nothing.
        with self.no_test_sink():
            self.sync()
        self.assertEqual(self.items(CHANGED, rid=key(1)), [])

    def test_an_unreadable_source_hides_accept_hub_even_with_the_test_sink(self) -> None:
        item = self.changed_item()
        self.settings.AIRTABLE_SYNC_SOURCE = "copies"
        self.assertEqual(self.listed_choices(item.id), ["keep_hub"])
        detail = self.refused(item.id, CODE)
        self.assertIn("AIRTABLE_SYNC_SOURCE", detail["message"])


class RunTests(GuardFixture):
    # (Rewritten for C-3: was "a 2-way run fails before anything is read" on
    # the middleware; that side is in test_airtable_sync_two_way_middleware.)
    def test_a_two_way_run_on_the_direct_source_still_runs(self) -> None:
        self.ready()
        with self.no_test_sink():
            run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertIsNotNone(run.summary.get("read"))

    def test_a_two_way_run_on_the_direct_source_raises_its_items(self) -> None:
        self.ready()
        self.set_hub_role(1, self.lead_role)
        with self.no_test_sink():
            self.sync()
        self.assertEqual(len(self.items(CHANGED, rid=key(1))), 1)  # still asked about, Keep in Hub only offered


class ModeTests(GuardFixture):
    # (Rewritten for C-3: was "two_way cannot be switched on" with the middleware.)
    def test_two_way_cannot_be_switched_on_with_the_direct_source(self) -> None:
        for source in (None, "airtable", "copies"):
            with self.subTest(source=source):
                self.settings.AIRTABLE_SYNC_SOURCE = source
                res = self.put_mode("two_way")
                self.assertEqual(res.status_code, 409, res.text)
                self.assertEqual(res.json()["detail"]["code"], CODE)
                self.assertEqual(self.mode(), "one_way")
                self.assertIsNone(get_settings_row(self.db).two_way_since)
        self.settings.AIRTABLE_SYNC_SOURCE = "airtable"
        self.assertEqual(self.put_mode("two_way").json()["detail"]["message"], DIRECT)

    def test_one_way_is_always_allowed(self) -> None:
        for source in ("airtable", "middleware", "copies"):
            with self.subTest(source=source):
                self.set_mode("two_way")
                self.settings.AIRTABLE_SYNC_SOURCE = source
                self.assertEqual(self.put_mode("one_way").status_code, 200)
                self.assertEqual(self.mode(), "one_way")

    # (Rewritten for C-3: was "two_way is allowed on the direct source".)
    def test_two_way_is_allowed_on_the_middleware_source(self) -> None:
        self.middleware()
        self.assertEqual(self.put_mode("two_way").status_code, 200)
        self.assertEqual(self.mode(), "two_way")
        self.assertIsNotNone(get_settings_row(self.db).two_way_since)


class StatusTests(GuardFixture):
    # (Rewritten for C-3: the problem is now the direct source.)
    def test_the_status_names_the_problem(self) -> None:
        self.set_mode("two_way")
        self.assertEqual(self.status()["config_error"], DIRECT)
        self.middleware()
        self.assertIsNone(self.status()["config_error"])

    def test_one_way_on_the_direct_source_is_no_problem(self) -> None:
        self.assertIsNone(self.status()["config_error"])


if __name__ == "__main__":
    unittest.main()
