"""2-way sync is refused while the sync reads through the middleware.

Until the 2-way writer goes through the middleware too, it calls Airtable
directly (even with every write switch off: it still locates the row and
reads the schema) and tells the rows it sent apart by the copy's row id. So
2-way and `AIRTABLE_SYNC_SOURCE=middleware` are refused together:

  - the writer: `two_way.make_writer` raises before a sink is built, so no
    click and no run addition reaches Airtable;
  - the run: a 2-way run fails before anything is read;
  - the mode switch: PUT /mode refuses `two_way`, and still lets 1-way in;
  - the status: `config_error` names the problem when both are already set.

Direct mode (the source blank or `airtable`) is untouched.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

# First: the assignments module (through phase 6) sets the test environment
# before importing the app.
from tests.test_airtable_sync_two_way_assignments import AssignmentFixture  # isort: skip
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncRunV2  # noqa: E402
from app.services.airtable_sync import airtable_reader, two_way  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError, get_settings_row  # noqa: E402

CODE = airtable_reader.TWO_WAY_SOURCE_CODE
MESSAGE = airtable_reader.TWO_WAY_SOURCE_MESSAGE
MODE_URL = "/v2/airtable-sync/mode"


class ProblemTests(unittest.TestCase):
    def test_direct_sources_are_fine(self) -> None:
        for value in (None, "", "  ", "airtable", " Airtable "):
            self.assertIsNone(airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE=value)), value)
        self.assertIsNone(airtable_reader.two_way_source_problem(SimpleNamespace()))

    def test_the_middleware_source_is_a_problem(self) -> None:
        for value in ("middleware", " Middleware "):
            self.assertEqual(airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE=value)), MESSAGE)

    def test_an_unreadable_source_is_a_problem_too(self) -> None:
        problem = airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE="copies"))
        self.assertIn("AIRTABLE_SYNC_SOURCE", problem)

    def test_the_text_is_plain(self) -> None:
        self.assertNotIn("—", MESSAGE)
        self.assertNotIn("§", MESSAGE)


class GuardFixture(AssignmentFixture):
    def middleware(self) -> None:
        """The source switched to the middleware, fully configured."""
        self.settings.AIRTABLE_SYNC_SOURCE = "middleware"
        self.settings.AIRTABLE_MIDDLEWARE_URL = "https://middleware.example.test"
        self.settings.AIRTABLE_MIDDLEWARE_API_KEY = "test-key"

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
    def test_no_sink_is_built(self) -> None:
        self.middleware()

        def never(_config):
            raise AssertionError("a sink was built")

        two_way.SINK_FACTORY = never  # the fixture restores it
        with self.assertRaises(AirtableSyncError) as ctx:
            two_way.make_writer(self.settings)
        self.assertEqual((ctx.exception.code, ctx.exception.message), (CODE, MESSAGE))

    def test_an_unreadable_source_builds_no_sink_either(self) -> None:
        self.settings.AIRTABLE_SYNC_SOURCE = "copies"
        with self.assertRaises(AirtableSyncError) as ctx:
            two_way.make_writer(self.settings)
        self.assertEqual(ctx.exception.code, CODE)

    def test_the_direct_source_still_gets_its_writer(self) -> None:
        self.assertIs(two_way.make_writer(self.settings).sink, self.sink)


class ClickTests(GuardFixture):
    def test_accept_hub_is_refused_before_any_call(self) -> None:
        item = self.changed_item()
        self.switch()
        self.middleware()
        detail = self.refused(item.id, CODE)
        self.assertEqual(detail["message"], MESSAGE)
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_a_simulated_write_is_refused_too(self) -> None:
        # With the switch off the writer would still locate the row in Airtable.
        item = self.changed_item()
        self.middleware()
        self.refused(item.id, CODE)
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_keep_in_hub_only_needs_no_writer(self) -> None:
        item = self.changed_item()
        self.middleware()
        self.answer_ok(item.id, "keep_hub")
        self.assertEqual(self.sink.calls, [])

    def test_back_on_the_direct_source_the_click_works(self) -> None:
        item = self.changed_item()
        self.switch()
        self.middleware()
        self.refused(item.id, CODE)
        self.settings.AIRTABLE_SYNC_SOURCE = "airtable"
        self.answer_ok(item.id)
        self.assertEqual(self.air(1)["Designation"], "Program Lead")


class RunTests(GuardFixture):
    def start(self, preview: bool = False) -> AirtableSyncRunV2:
        runner = self.make_runner()
        db = self.Session()
        try:
            started = runner.start(db, steps=list(self.all_steps()), preview=preview, started_by_email=ADMIN_EMAIL)
            db.commit()
        finally:
            db.close()
        runner.launch(started)
        self.db.expire_all()
        return self.db.get(AirtableSyncRunV2, started.run_id)

    def all_steps(self):
        from tests.test_airtable_sync_phase6 import ALL_STEPS

        return ALL_STEPS

    def test_a_two_way_run_fails_before_anything_is_read(self) -> None:
        self.ready()
        self.middleware()
        for preview in (False, True):
            run = self.start(preview=preview)
            self.assertEqual((run.status, run.error), ("failed", MESSAGE), preview)
            self.assertEqual(run.summary.get("source"), "middleware")
            self.assertIsNone(run.summary.get("read"))
            self.assertEqual(run.summary.get("steps"), {})
        self.assertEqual(self.sink.calls, [])

    def test_a_two_way_run_on_the_direct_source_still_runs(self) -> None:
        self.ready()
        self.assertEqual(self.sync().status, "succeeded")


class ModeTests(GuardFixture):
    def test_two_way_cannot_be_switched_on(self) -> None:
        self.middleware()
        res = self.put_mode("two_way")
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual((detail["code"], detail["message"]), (CODE, MESSAGE))
        self.assertEqual(self.mode(), "one_way")
        self.assertIsNone(get_settings_row(self.db).two_way_since)

    def test_one_way_is_always_allowed(self) -> None:
        self.set_mode("two_way")
        self.middleware()
        self.assertEqual(self.put_mode("one_way").status_code, 200)
        self.assertEqual(self.mode(), "one_way")

    def test_two_way_is_allowed_on_the_direct_source(self) -> None:
        self.assertEqual(self.put_mode("two_way").status_code, 200)
        self.assertEqual(self.mode(), "two_way")


class StatusTests(GuardFixture):
    def test_the_status_names_the_problem(self) -> None:
        self.set_mode("two_way")
        self.assertIsNone(self.status()["config_error"])
        self.middleware()
        self.assertEqual(self.status()["config_error"], MESSAGE)

    def test_one_way_on_the_middleware_is_no_problem(self) -> None:
        self.middleware()
        self.assertIsNone(self.status()["config_error"])


if __name__ == "__main__":
    unittest.main()
