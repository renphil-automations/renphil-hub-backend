"""Airtable sync, 2-way through the middleware, phase C-4
(AI Docs/plan_airtable_middleware_2026-12-10.md §5.9, MW46 to MW50, C-d; the
spec it adapts: plan_airtable_two_way_sync_2026-11-14.md §5.18): a person made
in the Hub gets a Users row in Airtable.

  - the scan (`user_hub_added`, entity `user`, on `hub:<user id>`): raised in
    2-way only, for a live person with a Work Email and no Airtable record
    whose addresses are in no Users row this run read and whom no match item
    names; its payload and count; never for a deleted or linked person, one
    with no Work Email, or one whose "Sync to Airtable" is off (counted); a
    person whose setting is on is created by the run (C-5: the module
    test_airtable_sync_two_way_people_runs); missing names (no Accept Hub);
    holds nothing; closed by a 1-way run; a preview logs `would_raise_...`;
    the run note counts it as a Hub change
  - Accept Hub: one POST to /users with First Name, Last Name, Work Email and
    (only when there is one) Alias Email, never Name, never a PATCH or DELETE;
    linked at the click by the id the create returns, the sync record's base,
    the setting on, the log rows; the next run (linked, quiet, no
    `no_program_roles`, MW46; a hand-given role is offered and sent; a
    different Name in Airtable is applied to the Hub)
  - the switches: simulated while the environment's or the Users table's is
    off (only reads, a `simulated` marker, pending, not asked again); both on,
    the run reopens the item and the click sends one POST
  - a create whose answer never came: the `unknown` marker in its own commit,
    never sent again, settled by the next run through the address
  - refusals with nothing committed: an address the last run read or a row
    made since, Hub state changed since the item, the middleware's 403 / 405
    / 422; the direct source
  - Keep in Hub only (the setting goes off, nothing is remembered by the item)
  - C-d: Keep and Remove synced access on `user_deleted` set the setting off
  - units: the writer's `user_values`, `find_addresses`, `create_user`; the
    person's marker; `offers_accept_hub`

Reuses 2W-8's fixture (Users and Program Roles in 2-way; real runner, steps
and router) with the middleware source and the app's own sink config
(test_airtable_sync_two_way_middleware.MiddlewareMode). Reads and writes go
to the in-memory middleware: nothing leaves the process.

Airtable's "Name" is a formula. The in-memory middleware has none, so the
fixture fills it in on a created row (`People.formula`).

Run (from renphil-hub-backend/, with the venv python):
    PYTHONPATH=. .venv/Scripts/python.exe -m unittest tests.test_airtable_sync_two_way_people
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import T_ROLES, T_USERS  # noqa: E402
from tests.test_airtable_sync_two_way_assignment_rows import ADDED, EMPLOYEE, PROGRAM, RowsFixture  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import DESIGNATION, P1, P2, ROLES  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R  # noqa: E402
from tests.test_airtable_sync_two_way_middleware import MiddlewareMode, methods  # noqa: E402

from datetime import datetime  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

import requests  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
from app.services.airtable_sync import (  # noqa: E402
    airtable_reader,
    airtable_writer,
    middleware_sink,
    notifications,
    resolutions,
    sent_markers,
    two_way,
    users_step,
)
from app.services.airtable_sync.settings_service import AirtableSyncError  # noqa: E402

KIND = users_step.USER_HUB_ADDED
USERS = "users"  # the sink's entity of the Users table
DEE = "dee.hubmade@renphil.org"
NEW = R(9)  # the Record ID of a Users row made in Airtable by hand
# The middleware's field keys.
FIRST, LAST, WORK, ALIAS, NAME = (
    airtable_writer.field_name(USERS, n) for n in ("first_name", "last_name", "work_email", "alias_email", "name")
)
DEE_CELLS = {FIRST: "Dee", LAST: "Hubmade", WORK: DEE}
FORBIDDEN_FIELDS = (403, {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": [FIRST]}})


class People:
    """Mixed in BEFORE a fixture with Users in 2-way. The fixture's own Admin
    and Member rows are people made in the Hub too: their "Sync to Airtable"
    is off here (`OFF`), so a test's own people are the only ones asked about."""

    OFF = 2

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        for uid in (self.admin, self.member):
            self.edit_user(uid, send_to_airtable=False)

    # ── setup ────────────────────────────────────────────────────────────

    def switch_users(self, on: bool = True) -> None:
        self.settings.AIRTABLE_SYNC_WRITE_USERS = on

    def make_person(
        self, first: str = "Dee", last: str = "Hubmade", email: str = DEE, *, alias: str | None = None, send: bool | None = None
    ) -> int:
        """Add user, as an admin does it: both names, the default pair."""
        row = rbac_assignment_service.create_hub_user(self.db, email=email, first_name=first, last_name=last, send_to_airtable=send)
        self.db.commit()
        if alias is not None:
            self.edit_user(row["id"], alias_email=alias)
        return row["id"]

    def admin_edit(self, user_id: int, **changes) -> None:
        self.db.expire_all()
        rbac_assignment_service.update_hub_user(self.db, user_id, changes)
        self.db.commit()

    def add_air_person(
        self, n: int, name: str, *, work: str | None = None, alias: str | None = None, first: str | None = None, last: str | None = None
    ) -> str:
        """A Users row made in Airtable."""
        fields = {"Record ID": R(n), "Name": name, "Work Email": work, "Alias Email": alias, "First Name": first, "Last Name": last}
        self.tables[T_USERS]["records"].append({"id": f"recAPIu{n}", "fields": {k: v for k, v in fields.items() if v is not None}})
        return R(n)

    def air_person(self, row_id: str) -> dict:
        return next(r for r in self.tables[T_USERS]["records"] if r["id"] == row_id)["fields"]

    def formula(self) -> None:
        """Airtable's "Name" formula, for the rows a create made."""
        for r in self.tables[T_USERS]["records"]:
            f = r["fields"]
            if "Name" not in f and f.get("First Name") and f.get("Last Name"):
                f["Name"] = f"{f['First Name']} {f['Last Name']}"

    def raised(self, **person) -> tuple[int, AirtableSyncItemV2]:
        """Synced, 2-way, then a person made in the Hub and their item."""
        self.ready()
        uid = self.make_person(**person)
        self.sync()
        self.sink.calls.clear()
        return uid, self.hub_item(uid)

    def accept(self, user_id: int) -> dict:
        out = self.answer_ok(self.hub_item(user_id).id)
        self.formula()
        return out

    # ── reading ──────────────────────────────────────────────────────────

    def hub_items(self, user_id: int, status: str | None = "open") -> list[AirtableSyncItemV2]:
        return self.items(KIND, status=status, rid=users_step.hub_key(user_id))

    def hub_item(self, user_id: int) -> AirtableSyncItemV2:
        return self.item(KIND, users_step.hub_key(user_id))

    def fresh(self, item_id: int) -> AirtableSyncItemV2:
        self.db.expire_all()
        return self.db.get(AirtableSyncItemV2, item_id)

    def person_rec(self, user_id: int) -> AirtableSyncRecordV2 | None:
        self.db.expire_all()
        return (
            self.db.query(AirtableSyncRecordV2)
            .filter_by(entity=users_step.USER_HUB, airtable_record_id=users_step.hub_key(user_id))
            .one_or_none()
        )

    def person_marker(self, user_id: int) -> dict | None:
        rec = self.person_rec(user_id)
        return sent_markers.marker_of(rec.hub_sent) if rec is not None else None

    def us(self, run) -> dict:
        return run.summary["steps"]["users"]

    def run_logs(self, run, action: str, rid: str | None = None) -> list[AirtableSyncLogV2]:
        return self.logs(run, action, rid, entity=None)

    def item_logs(self, item_id: int) -> list[str]:
        """Every log row of the item's answers, in order (an answer that
        went through ends with `item_resolved`)."""
        self.db.expire_all()
        rows = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item_id).order_by(AirtableSyncLogV2.id)
        return [r.action for r in rows]

    def user_posts(self) -> list[tuple]:
        return [c for c in self.sink.calls if c[0] == "POST" and c[1] == USERS]

    def user_writes(self) -> list[tuple]:
        return [c for c in self.sink.writes() if c[1] == USERS]

    def assert_click_left_nothing(
        self, item_id: int, user_id: int, *, send: bool | None = None, linked: str | None = None, posts: int = 0
    ) -> None:
        """A refused click: the item is open, nothing was sent (`posts`: the
        creates the middleware itself refused), marked, logged or linked, and
        the person's setting is what it was."""
        item = self.fresh(item_id)
        self.assertEqual((item.status, item.resolution), ("open", None))
        self.assertEqual(len(self.user_posts()), posts)
        self.assertIsNone(self.person_rec(user_id))
        self.assertEqual(self.item_logs(item_id), [])
        user = self.user(user_id)
        self.assertEqual((user.airtable_record_id, user.send_to_airtable), (linked, send))
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter_by(entity="user", hub_id=user_id).count(), 0)


class PeopleFixture(People, MiddlewareMode, RowsFixture):
    def live(self) -> None:
        """Both switches on: a create is really sent."""
        self.env()
        self.switch_users()


# ─────────────────────────────────────────────────────────────────────────────
# The scan
# ─────────────────────────────────────────────────────────────────────────────


class ScanTests(PeopleFixture):
    def test_two_way_raises_it_for_a_person_made_in_the_hub(self) -> None:
        self.ready()
        uid = self.make_person()
        run = self.sync()
        item = self.hub_item(uid)
        self.assertEqual((item.entity, item.hub_id, item.subject, item.airtable_record_id), ("user", uid, "Dee Hubmade", f"hub:{uid}"))
        self.assertEqual(
            item.payload,
            {
                "user_id": uid, "hub": "Dee Hubmade", "first_name": "Dee", "last_name": "Hubmade", "work_email": DEE,
                "alias_email": None, "send_to_airtable": None, "missing": [], "seen_in_airtable": None,
                "airtable_table": "Users",
                "choices": ["accept_hub", "keep_hub"],
            },
        )
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertEqual(self.us(run)["hub_people_added"], 1)
        self.assertEqual(self.sink.writes(), [])  # a run sends nobody by itself

    def test_the_alias_is_in_the_payload(self) -> None:
        uid, item = self.raised(alias="dee@elsewhere.org")
        self.assertEqual((item.payload["work_email"], item.payload["alias_email"]), (DEE, "dee@elsewhere.org"))

    def test_it_holds_nothing(self) -> None:
        self.ready()
        uid = self.make_person()
        # A person Airtable got meanwhile is created, with their pair, by the same run.
        self.add_air_person(9, "Eve", work="eve@renphil.org", first="Eve")
        self.add_row(9, NEW, P1, "Member")
        run = self.sync()
        self.hub_item(uid)
        self.assertEqual(self.us(run).get("held", 0), 0)
        self.assertEqual(self.pr(run).get("held", 0), 0)
        self.assertIsNotNone(self.by_rid(NEW))
        self.assertEqual(self.roles_of(9, P1), [(self.member_role, "airtable_sync")])
        self.assertEqual(self.items("user_deleted"), [])

    def test_one_way_raises_nothing(self) -> None:
        self.ready("one_way")
        uid = self.make_person()
        run = self.sync()
        self.assertEqual(self.items(KIND), [])
        self.assertEqual(self.run_logs(run, f"would_raise_{KIND}"), [])
        self.assertNotIn("hub_people_added", self.us(run))
        self.assertIsNone(self.person_rec(uid))

    def test_the_next_one_way_run_closes_it(self) -> None:
        uid, item = self.raised()
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(item.id), ["keep_hub"])  # Accept Hub only in 2-way
        self.sync()
        self.assertEqual(self.fresh(item.id).resolution, "auto_closed")
        self.assertEqual(self.hub_items(uid), [])

    def test_never_for_a_linked_person(self) -> None:
        self.ready()
        run = self.sync()  # Ada, Bo and Cy are linked; Admin and Member are off
        self.assertEqual(self.items(KIND), [])
        self.assertNotIn("hub_people_added", self.us(run))

    def test_never_for_a_deleted_person_and_an_open_item_closes(self) -> None:
        uid, item = self.raised()
        self.edit_user(uid, is_deleted=True)
        run = self.sync()
        self.assertEqual(self.hub_items(uid), [])
        self.assertEqual(self.fresh(item.id).resolution, "auto_closed")
        self.assertNotIn("hub_people_added", self.us(run))

    def test_never_for_a_person_with_no_work_email(self) -> None:
        self.ready()
        uid = self.add_user("Nomail", None, alias="nomail@elsewhere.org", first_name="No", last_name="Mail")
        run = self.sync()
        self.assertEqual(self.hub_items(uid), [])
        self.assertNotIn("hub_people_added", self.us(run))

    def test_not_while_a_row_the_run_read_has_their_address_even_a_held_one(self) -> None:
        self.ready()
        uid = self.make_person()
        # Their Work Email as another row's Alias Email. That row has no Work
        # Email, so its own item holds it and nobody is linked.
        self.add_air_person(9, "Someone Else", alias=" Dee.Hubmade@RenPhil.org ")
        run = self.sync()
        self.item("no_work_email", NEW)
        self.assertEqual(self.hub_items(uid), [])
        self.assertIsNone(self.user(uid).airtable_record_id)
        self.assertNotIn("hub_people_added", self.us(run))

    def test_not_while_a_row_the_run_read_has_their_alias(self) -> None:
        self.ready()
        uid = self.make_person(alias="dee@elsewhere.org")
        # Two rows with the address: both are held by `duplicate_work_email`.
        self.add_air_person(8, "Dee One", work="dee@elsewhere.org")
        self.add_air_person(9, "Dee Two", work="dee@elsewhere.org")
        self.sync()
        self.assertEqual(len(self.items("duplicate_work_email")), 2)
        self.assertEqual(self.hub_items(uid), [])
        self.assertIsNone(self.user(uid).airtable_record_id)

    def test_a_row_with_their_address_closes_an_open_item(self) -> None:
        uid, item = self.raised()
        self.add_air_person(9, "Someone Else", alias=DEE)
        self.sync()
        self.assertEqual(self.fresh(item.id).resolution, "auto_closed")
        self.assertEqual(self.hub_items(uid), [])

    def test_not_while_a_match_item_names_them(self) -> None:
        self.ready()
        uid = self.make_person()
        self.add_air_person(9, "Dee Hubmade", work="dee.other@renphil.org", first="Dee", last="Hubmade")
        self.add_row(9, NEW, P1, "Member")
        self.sync()
        match = self.item("possible_match", NEW)
        self.assertEqual(match.payload["candidate"]["user_id"], uid)
        self.assertEqual(self.hub_items(uid), [])

    def test_a_person_switched_off_is_counted_not_asked(self) -> None:
        self.ready()
        uid = self.make_person(send=False)
        run = self.sync()
        self.assertEqual(self.hub_items(uid), [])
        self.assertEqual(self.us(run)["hub_people_not_sent"], self.OFF + 1)
        self.assertNotIn("hub_people_added", self.us(run))
        self.assertEqual(self.sink.writes(), [])

    def test_switching_a_person_off_closes_their_item(self) -> None:
        uid, item = self.raised()
        self.admin_edit(uid, send_to_airtable=False)
        self.sync()
        self.assertEqual(self.fresh(item.id).resolution, "auto_closed")

    def test_a_person_switched_on_is_created_not_asked(self) -> None:
        # MW55. The rest is in test_airtable_sync_two_way_people_runs.
        self.ready()
        self.live()
        uid = self.make_person(send=True)
        run = self.sync()
        self.assertEqual(self.hub_items(uid), [])
        self.assertNotIn("hub_people_added", self.us(run))
        self.assertEqual(self.us(run)["hub_people_not_sent"], self.OFF)
        self.assertEqual(self.sink.writes(), [("POST", USERS, [DEE_CELLS])])
        self.assertIsNotNone(self.user(uid).airtable_record_id)

    def test_a_preview_logs_would_raise_and_writes_nothing(self) -> None:
        self.ready()
        uid = self.make_person()
        before = self.hub_counts()
        self.sink.calls.clear()
        run = self.sync(preview=True)
        self.assertEqual(self.items(KIND), [])
        self.assertEqual([r.airtable_record_id for r in self.run_logs(run, f"would_raise_{KIND}")], [f"hub:{uid}"])
        self.assertEqual(self.hub_counts(), before)
        self.assertEqual(self.sink.writes(), [])

    def test_the_run_note_counts_it_as_a_hub_change(self) -> None:
        self.assertIn(KIND, notifications.HUB_CHANGE_KINDS)
        self.ready()
        run = self.sync()
        self.db.expire_all()
        self.assertNotIn("Hub changes", notifications.finished_line(self.db, run))
        self.make_person()
        run = self.sync()
        self.db.expire_all()
        line = notifications.finished_line(self.db, run)
        self.assertTrue(line.endswith(", 1 Hub changes"), line)


class MissingNameTests(PeopleFixture):
    def nameless(self) -> tuple[int, AirtableSyncItemV2]:
        """A row with a `name` only, like one made before Add user asked for
        the two names, or at a sign-in without them."""
        self.ready()
        uid = self.make_person()
        self.edit_user(uid, first_name=None, last_name=None)
        self.sync()
        self.sink.calls.clear()
        return uid, self.hub_item(uid)

    def test_the_item_lists_what_is_missing_and_does_not_offer_accept_hub(self) -> None:
        uid, item = self.nameless()
        payload = item.payload
        self.assertEqual((payload["hub"], payload["first_name"], payload["last_name"]), ("Dee Hubmade", None, None))
        self.assertEqual(payload["missing"], ["first_name", "last_name"])
        self.assertEqual(self.listed_choices(item.id), ["keep_hub"])

    def test_one_missing_name_is_enough(self) -> None:
        uid, _item = self.nameless()
        self.edit_user(uid, first_name="Dee", last_name="   ")
        self.sync()
        item = self.hub_item(uid)
        self.assertEqual((item.payload["first_name"], item.payload["last_name"], item.payload["missing"]), ("Dee", None, ["last_name"]))
        self.assertEqual(self.listed_choices(item.id), ["keep_hub"])

    def test_accept_hub_sent_anyway_is_refused_and_nothing_is_sent(self) -> None:
        uid, item = self.nameless()
        self.live()
        self.refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])
        self.assert_click_left_nothing(item.id, uid)

    def test_the_names_are_never_guessed_from_the_full_name(self) -> None:
        # Past the offer: the service itself refuses, before any writer is made.
        uid, item = self.nameless()
        self.live()
        writers: list = []
        with self.assertRaises(AirtableSyncError) as ctx:
            two_way.send_user_added(
                self.db,
                user_id=uid,
                shown={"first_name": None, "last_name": None, "work_email": DEE, "alias_email": None},
                key=item.airtable_record_id,
                subject=item.subject,
                get_writer=lambda: writers.append(1),
                log=lambda *a, **kw: None,
                actor=two_way.Actor.click(item, phase6.ADMIN_EMAIL),
            )
        self.db.rollback()
        self.assertEqual(ctx.exception.code, two_way.NAMES_MISSING)
        self.assertEqual(ctx.exception.details.get("missing"), ["first_name", "last_name"])
        self.assertEqual((writers, self.sink.calls), ([], []))

    def test_once_an_admin_fills_the_names_in_the_next_run_offers_it(self) -> None:
        uid, _item = self.nameless()
        self.admin_edit(uid, first_name="Dee", last_name="Hubmade")
        self.sync()
        item = self.hub_item(uid)
        self.assertEqual(item.payload["missing"], [])
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.live()
        self.sink.calls.clear()
        self.accept(uid)
        self.assertEqual(self.user_posts(), [("POST", USERS, [DEE_CELLS])])


# ─────────────────────────────────────────────────────────────────────────────
# Accept Hub (the click)
# ─────────────────────────────────────────────────────────────────────────────


class ClickTests(PeopleFixture):
    def created(self, **person) -> tuple[int, str]:
        """Accept Hub with both switches on: the person and their new row."""
        uid, _item = self.raised(**person)
        self.live()
        row_id = self.accept(uid)["outcome"]["airtable"]["row_id"]
        return uid, row_id

    def test_one_post_with_the_three_values_and_the_person_is_linked(self) -> None:
        uid, item = self.raised()
        self.live()
        out = self.accept(uid)
        self.assertEqual(self.sink.writes(), [("POST", USERS, [DEE_CELLS])])  # exactly one request, a create
        row_id = self.tables[T_USERS]["records"][-1]["id"]
        self.assertEqual(
            out["outcome"]["airtable"],
            {"write": "written", "row_id": row_id, "created": True, "table": airtable_writer.LABELS[USERS], "linked": True},
        )
        user = self.user(uid)
        self.assertEqual((user.airtable_record_id, user.send_to_airtable), (row_id, True))
        self.assertIsNone(self.person_rec(uid))  # linked: the `hub:` record is gone
        rec = self.record(row_id)
        self.assertEqual(rec.hub_id, uid)
        self.assertEqual(
            rec.base,
            {"name": "Dee Hubmade", "first_name": "Dee", "last_name": "Hubmade", "work_email": DEE, "alias_email": None},
        )
        self.assertEqual(
            rec.latest_airtable,
            {"record_id": row_id, "name": "Dee Hubmade", "first_name": "Dee", "last_name": "Hubmade", "work_email": DEE},
        )
        self.assertEqual(self.item_logs(item.id), ["airtable_written", "linked", "item_resolved"])
        self.db.expire_all()
        linked = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="linked").one()
        self.assertEqual((linked.entity, linked.airtable_record_id, linked.hub_id, linked.new_value), ("user", row_id, uid, row_id))
        done = self.fresh(item.id)
        self.assertEqual((done.status, done.resolution), ("resolved", "accept_hub"))
        self.assertIs(done.resolution_data["linked"], True)

    def test_the_alias_is_sent_only_when_there_is_one(self) -> None:
        uid, row_id = self.created(alias="Dee@Elsewhere.org")
        self.assertEqual(self.sink.writes(), [("POST", USERS, [{**DEE_CELLS, ALIAS: "dee@elsewhere.org"}])])
        rec = self.record(row_id)
        self.assertEqual(rec.base["alias_email"], "dee@elsewhere.org")
        self.assertEqual(rec.latest_airtable["alias_email"], "dee@elsewhere.org")

    def test_the_name_is_never_sent_and_nothing_else_is(self) -> None:
        self.created()
        (post,) = self.user_posts()
        (row,) = post[2]
        self.assertEqual(sorted(row), sorted([FIRST, LAST, WORK]))
        self.assertNotIn(NAME, row)

    def test_the_users_table_takes_no_change_and_no_delete(self) -> None:
        spec = middleware_sink.ENTITIES[USERS]
        self.assertEqual((dict(spec.update), spec.deletable), ({}, False))
        self.assertEqual(sorted(spec.create), sorted([FIRST, LAST, WORK, ALIAS]))

    def test_the_person_is_linked_after_the_create(self) -> None:
        uid, _item = self.raised()
        self.live()
        seen: list = []

        def before_the_write() -> None:
            db = self.Session()
            try:
                user = db.get(UserV2, uid)
                seen.append((user.airtable_record_id, user.send_to_airtable, db.query(AirtableSyncRecordV2).filter_by(hub_id=uid).count()))
            finally:
                db.close()

        self.sink.on_write = before_the_write
        self.accept(uid)
        self.assertEqual(seen, [(None, None, 0)])
        self.assertIsNotNone(self.user(uid).airtable_record_id)

    def test_the_next_runs_read_them_as_linked_and_ask_nothing(self) -> None:
        uid, row_id = self.created()
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.by_rid(row_id).id, uid)
            self.assertEqual(self.hub_items(uid), [])
            # MW46: no Program Roles row, but they hold the default pair.
            self.assertEqual(self.items("no_program_roles"), [])
            self.assertEqual(self.items("field_conflict", rid=row_id), [])
            self.assertEqual(self.items(rid=row_id), [])  # nothing at all, never "deleted"
            self.assertNotIn("hub_people_added", self.us(run))
            self.assertEqual(self.us(run).get("held", 0), 0)
            self.assertNotIn("airtable_writes_pending", self.us(run))
            self.assertIsNone(self.person_rec(uid))
        self.assertEqual(self.user(uid).name, "Dee Hubmade")
        self.assertEqual(self.sink.writes(), [("POST", USERS, [DEE_CELLS])])  # the click's, and nothing since

    def test_a_hand_given_role_is_offered_then_sent(self) -> None:
        uid, row_id = self.created()
        self.sync()
        self.db.add(
            RoleAssignmentV2(user_id=uid, role_id=self.lead_role, scope_id=self.scope_of(P2), source="manual", created_at=phase6._now())
        )
        self.db.commit()
        self.sync()
        self.assertEqual(self.items("no_program_roles"), [])
        item = self.item(ADDED, f"{row_id}|{P2}")
        self.switch()  # the Program Roles table's switch
        self.sink.calls.clear()
        self.answer_ok(item.id)
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [{EMPLOYEE: [row_id], PROGRAM: [P2], DESIGNATION: "Program Lead"}])])

    def test_a_different_name_in_airtable_is_applied_to_the_hub(self) -> None:
        uid, row_id = self.created()
        self.air_person(row_id)["Name"] = "Dee A. Hubmade"  # the formula's own result
        run = self.sync()
        self.assertEqual(self.user(uid).name, "Dee A. Hubmade")
        self.assertEqual(self.items(rid=row_id), [])
        self.assertEqual(self.us(run).get("held", 0), 0)
        self.assertEqual(self.record(row_id).base["name"], "Dee A. Hubmade")
        self.assertEqual(methods(self.user_writes()), ["POST"])

    def test_a_hub_change_after_the_link_is_never_sent(self) -> None:
        uid, row_id = self.created()
        self.sync()
        self.edit_user(uid, first_name="Deanna", name="Deanna Hubmade")
        self.sync()
        self.sync()
        self.assertEqual(methods(self.user_writes()), ["POST"])  # no PATCH, no DELETE, no second create
        self.assertEqual(self.air_person(row_id)["First Name"], "Dee")

    def test_accept_hub_is_refused_in_one_way(self) -> None:
        uid, item = self.raised()
        self.live()
        self.set_mode("one_way")
        self.refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])
        self.assert_click_left_nothing(item.id, uid)


# ─────────────────────────────────────────────────────────────────────────────
# The switches: simulated, pending, reopened
# ─────────────────────────────────────────────────────────────────────────────


class SwitchTests(PeopleFixture):
    def simulated(self, *, environment: bool = False, table: bool = True) -> tuple[int, AirtableSyncItemV2, dict]:
        uid, item = self.raised()
        self.env(environment)
        self.switch_users(table)
        out = self.accept(uid)
        return uid, item, out

    def assert_simulated(self, uid: int, item: AirtableSyncItemV2, out: dict) -> None:
        self.assertEqual(
            out["outcome"]["airtable"],
            {"write": "simulated", "row_id": None, "created": True, "table": airtable_writer.LABELS[USERS], "linked": False},
        )
        self.assertTrue(self.sink.calls)  # the address is looked for even when simulated
        self.assertEqual(set(methods(self.sink.calls)), {"GET"})
        entry = self.person_marker(uid)
        self.assertEqual(
            (entry["outcome"], entry["table"], entry["type"], entry["value"], entry["user_id"], entry["work_email"], entry["alias_email"]),
            ("simulated", USERS, "user", "Dee Hubmade", uid, DEE, None),
        )
        self.assertEqual(entry["sent"], DEE_CELLS)
        self.assertEqual(entry["item_id"], item.id)
        self.assertNotIn("row_id", entry)
        self.assertNotIn("cause", entry)
        user = self.user(uid)
        self.assertEqual((user.airtable_record_id, user.send_to_airtable), (None, None))  # MW56: the setting stays
        self.assertEqual(self.item_logs(item.id), ["airtable_write_simulated", "item_resolved"])
        self.assertEqual(self.fresh(item.id).status, "resolved")
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter_by(entity="user", hub_id=uid).count(), 0)

    def test_the_environment_off_only_reads_and_leaves_a_simulated_marker(self) -> None:
        self.assert_simulated(*self.simulated(environment=False, table=True))

    def test_the_users_table_off_only_reads_and_leaves_a_simulated_marker(self) -> None:
        self.assert_simulated(*self.simulated(environment=True, table=False))

    def test_both_off_only_reads_too(self) -> None:
        self.assert_simulated(*self.simulated(environment=False, table=False))

    def assert_pending(self, uid: int) -> None:
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.us(run)["airtable_writes_pending"], 1)
            self.assertNotIn("hub_people_added", self.us(run))
            self.assertNotIn("simulated_writes_reopened", self.us(run))
            self.assertEqual(self.hub_items(uid), [])  # not asked again
        self.assertEqual(self.person_marker(uid)["outcome"], "simulated")
        self.assertEqual(self.sink.writes(), [])

    def test_with_the_environment_off_the_next_run_counts_it_pending(self) -> None:
        uid, _item, _out = self.simulated(environment=False, table=True)
        self.assert_pending(uid)

    def test_with_the_users_table_off_the_next_run_counts_it_pending(self) -> None:
        uid, _item, _out = self.simulated(environment=True, table=False)
        self.assert_pending(uid)

    def test_a_second_click_while_still_switched_off_is_refused(self) -> None:
        uid, first, _out = self.simulated()
        self.live()
        self.sync()  # the item is back (both switches were on for this run)
        again = self.hub_item(uid)
        self.switch_users(False)
        self.sink.calls.clear()
        detail = self.refused(again.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("hub", "already_sent"))
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(self.fresh(again.id).status, "open")
        self.assertEqual(self.person_marker(uid)["item_id"], first.id)  # still the first send's marker

    def test_switched_off_since_a_simulated_one_is_no_longer_counted(self) -> None:
        uid, _item, _out = self.simulated()
        self.edit_user(uid, send_to_airtable=False)
        run = self.sync()
        self.assertNotIn("airtable_writes_pending", self.us(run))
        self.assertEqual(self.run_logs(run, "airtable_write_pending", f"hub:{uid}"), [])
        self.assertEqual(self.hub_items(uid), [])
        self.assertEqual(self.sink.writes(), [])

    def test_both_on_the_run_reopens_it_and_the_click_sends_one_post(self) -> None:
        uid, first, _out = self.simulated()
        self.live()
        run = self.sync()
        self.assertEqual(self.us(run)["simulated_writes_reopened"], 1)
        self.assertEqual([r.hub_id for r in self.run_logs(run, "simulated_write_reopened", f"hub:{uid}")], [uid])
        self.assertEqual(self.sink.writes(), [])  # never sent by the run itself
        again = self.hub_item(uid)
        self.assertNotEqual(again.id, first.id)
        self.assertEqual(self.listed_choices(again.id), ["accept_hub", "keep_hub"])
        self.sink.calls.clear()
        out = self.accept(uid)
        self.assertEqual(self.sink.writes(), [("POST", USERS, [DEE_CELLS])])
        self.assertEqual(self.user(uid).airtable_record_id, out["outcome"]["airtable"]["row_id"])
        self.assertIsNone(self.person_rec(uid))  # the simulated marker is gone

    def test_a_simulated_marker_is_over_once_the_person_is_linked_by_their_address(self) -> None:
        uid, _item, _out = self.simulated()
        self.add_air_person(9, "Dee Hubmade", work=DEE, first="Dee", last="Hubmade")
        run = self.sync()
        self.assertEqual(self.user(uid).airtable_record_id, NEW)
        self.assertIsNone(self.person_rec(uid))
        self.assertEqual(len(self.run_logs(run, "hub_record_dropped", NEW)), 1)
        self.assertEqual(self.sink.writes(), [])


# ─────────────────────────────────────────────────────────────────────────────
# A create whose answer never came
# ─────────────────────────────────────────────────────────────────────────────


class OutcomeUnknownTests(PeopleFixture):
    def unknown(self, failure=None) -> tuple[int, AirtableSyncItemV2, dict]:
        uid, item = self.raised()
        self.live()
        self.sink.fail["POST"] = failure if failure is not None else requests.Timeout("no answer")
        detail = self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        return uid, item, detail

    def test_the_click_is_refused_and_the_marker_is_kept_in_its_own_commit(self) -> None:
        uid, item, _detail = self.unknown()
        self.assertEqual(self.user_posts(), [("POST", USERS, [DEE_CELLS])])  # a POST is never retried
        # The click itself left nothing: the item is open, nobody is linked.
        fresh = self.fresh(item.id)
        self.assertEqual((fresh.status, fresh.resolution), ("open", None))
        user = self.user(uid)
        self.assertEqual((user.airtable_record_id, user.send_to_airtable), (None, None))
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter_by(entity="user", hub_id=uid).count(), 0)
        # ... but the marker and its log row are there.
        entry = self.person_marker(uid)
        self.assertEqual(
            (entry["outcome"], entry["cause"], entry["table"], entry["type"], entry["value"], entry["user_id"], entry["work_email"],
             entry["item_id"]),
            ("unknown", "timeout", USERS, "user", "Dee Hubmade", uid, DEE, item.id),
        )
        self.assertEqual(entry["sent"], DEE_CELLS)
        self.assertNotIn("row_id", entry)
        self.assertEqual(self.item_logs(item.id), [sent_markers.ACTION_OUTCOME_UNKNOWN])

    def test_a_broken_connection_is_unknown_too(self) -> None:
        uid, _item, _detail = self.unknown(requests.ConnectionError("reset"))
        self.assertEqual((self.person_marker(uid)["outcome"], self.person_marker(uid)["cause"]), ("unknown", "connection"))

    def test_a_server_error_is_unknown_too(self) -> None:
        uid, _item, detail = self.unknown(500)
        self.assertEqual((detail["cause"], detail["status"]), ("status", 500))
        self.assertEqual(self.person_marker(uid)["outcome"], "unknown")

    def test_a_later_click_never_sends_it_again(self) -> None:
        uid, item, _detail = self.unknown()
        self.sink.calls.clear()
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("hub", "already_sent"))
        self.assertEqual(self.sink.calls, [])
        self.assertEqual(self.person_marker(uid)["outcome"], "unknown")

    def test_a_row_with_the_address_in_the_next_run_links_the_person(self) -> None:
        uid, item, _detail = self.unknown()
        self.add_air_person(9, "Dee Hubmade", work=DEE, first="Dee", last="Hubmade")  # the row was made after all
        run = self.sync()
        self.assertEqual(self.user(uid).airtable_record_id, NEW)  # by email
        self.assertEqual(self.record(NEW).hub_id, uid)
        self.assertIsNone(self.person_rec(uid))
        dropped = self.run_logs(run, "hub_record_dropped", NEW)
        self.assertEqual([(r.hub_id, r.old_value) for r in dropped], [(uid, "unknown")])
        self.assertEqual(self.run_logs(run, sent_markers.ACTION_NOT_CREATED), [])
        self.assertEqual(self.fresh(item.id).resolution, "auto_closed")
        self.assertEqual(self.hub_items(uid), [])
        self.assertEqual(self.items(rid=NEW), [])  # MW46: no `no_program_roles` either
        self.assertEqual(len(self.user_posts()), 1)

    def test_no_such_row_in_the_next_run_ends_it_and_asks_again(self) -> None:
        uid, _item, _detail = self.unknown()
        run = self.sync()
        (row,) = self.run_logs(run, sent_markers.ACTION_NOT_CREATED)
        self.assertEqual((row.airtable_record_id, row.hub_id, row.old_value), (f"hub:{uid}", uid, DEE))
        self.assertIsNone(self.person_marker(uid))
        sent = self.person_rec(uid).hub_sent
        self.assertEqual(list(sent), [sent_markers.SENT_ONCE])  # only the "sent once" marker stays
        self.assertEqual(sent[sent_markers.SENT_ONCE]["reason"], sent_markers.REASON_NOT_CREATED)
        self.assertNotIn(sent_markers.COUNT_UNKNOWN, self.us(run))
        self.assertNotIn("airtable_writes_pending", self.us(run))
        again = self.hub_item(uid)
        self.assertEqual(self.listed_choices(again.id), ["accept_hub", "keep_hub"])
        self.assertIsNone(self.user(uid).airtable_record_id)
        self.assertEqual(len(self.user_posts()), 1)  # a run never sends it
        run = self.sync()
        self.assertEqual(self.run_logs(run, sent_markers.ACTION_NOT_CREATED), [])
        self.assertEqual(len(self.user_posts()), 1)

    def test_a_row_with_the_address_that_was_sent_keeps_it_waiting(self) -> None:
        """The person's address and name changed after the send: the row the
        create may have made holds the address that was SENT, so the marker
        is not ended as "not created" and nothing is asked again."""
        uid, _item, _detail = self.unknown()
        self.edit_user(uid, work_email="renamed@renphil.org", name="Renamed Person", first_name="Renamed", last_name="Person")
        self.add_air_person(9, "Dee Hubmade", work=DEE, first="Dee", last="Hubmade")
        run = self.sync()
        self.assertEqual(self.run_logs(run, sent_markers.ACTION_NOT_CREATED), [])
        self.assertEqual(self.person_marker(uid)["outcome"], "unknown")
        self.assertEqual(self.us(run)[sent_markers.COUNT_UNKNOWN], 1)
        self.assertEqual(self.hub_items(uid), [])
        self.assertEqual(len(self.user_posts()), 1)

    def test_accept_hub_after_it_ended_sends_it(self) -> None:
        uid, _item, _detail = self.unknown()
        self.sync()
        out = self.accept(uid)
        self.assertEqual(len(self.user_posts()), 2)
        self.assertEqual(self.user(uid).airtable_record_id, out["outcome"]["airtable"]["row_id"])
        self.assertIsNone(self.person_rec(uid))

    def test_a_preview_settles_nothing(self) -> None:
        uid, _item, _detail = self.unknown()
        run = self.sync(preview=True)
        self.assertEqual(self.person_marker(uid)["outcome"], "unknown")
        self.assertEqual(self.us(run)[sent_markers.COUNT_UNKNOWN], 1)
        self.assertEqual(self.run_logs(run, sent_markers.ACTION_NOT_CREATED), [])

    def test_a_row_that_could_not_be_linked_is_linked_by_the_next_run(self) -> None:
        # The Record ID safety rule: the row says another Record ID than its id.
        uid, item = self.raised()
        self.live()
        self.sink.created_record_id = NEW
        out = self.accept(uid)
        self.assertEqual((out["outcome"]["airtable"]["write"], out["outcome"]["airtable"]["linked"]), ("written", False))
        user = self.user(uid)
        self.assertEqual((user.airtable_record_id, user.send_to_airtable), (None, True))
        entry = self.person_marker(uid)
        self.assertEqual((entry["outcome"], entry["cause"], entry["work_email"]), ("unknown", sent_markers.CAUSE_NOT_LINKED, DEE))
        self.assertEqual(self.item_logs(item.id), ["airtable_written", "item_resolved"])
        self.sync()
        self.assertEqual(len(self.user_posts()), 1)  # a run never sends it again
        self.assertIsNotNone(self.user(uid).airtable_record_id)  # by email, to the row
        self.assertIsNone(self.person_rec(uid))
        self.assertEqual(self.hub_items(uid), [])


    def test_a_row_id_already_on_another_user_is_not_linked(self) -> None:
        uid, _item = self.raised()
        self.live()
        coming = f"recNEW{self.sink._counter + 1:011d}"  # the id the fake gives the next row
        self.edit_user(self.member, airtable_record_id=coming)
        out = self.accept(uid)
        self.assertEqual((out["outcome"]["airtable"]["row_id"], out["outcome"]["airtable"]["linked"]), (coming, False))
        self.assertIsNone(self.user(uid).airtable_record_id)
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter_by(entity="user", hub_id=uid).count(), 0)
        entry = self.person_marker(uid)
        self.assertEqual((entry["outcome"], entry["cause"]), ("unknown", sent_markers.CAUSE_NOT_LINKED))
        self.assertEqual(self.user(self.member).airtable_record_id, coming)  # untouched

    def test_a_row_id_the_hub_already_has_a_record_for_is_not_linked(self) -> None:
        uid, _item = self.raised()
        self.live()
        coming = f"recNEW{self.sink._counter + 1:011d}"
        self.db.add(AirtableSyncRecordV2(entity="user", airtable_record_id=coming))
        self.db.commit()
        out = self.accept(uid)
        self.assertIs(out["outcome"]["airtable"]["linked"], False)
        self.assertIsNone(self.user(uid).airtable_record_id)
        self.assertEqual(self.person_marker(uid)["cause"], sent_markers.CAUSE_NOT_LINKED)


# ─────────────────────────────────────────────────────────────────────────────
# Refusals: nothing is sent, nothing is committed
# ─────────────────────────────────────────────────────────────────────────────


class RefusalTests(PeopleFixture):
    def live_item(self, **person) -> tuple[int, AirtableSyncItemV2]:
        uid, item = self.raised(**person)
        self.live()
        return uid, item

    def test_an_address_the_last_run_read_is_refused_before_any_call(self) -> None:
        uid, item = self.live_item()
        rec = self.record(R(1))  # Ada's row, as the last run read it
        rec.latest_airtable = {**rec.latest_airtable, "alias_email": " Dee.Hubmade@RenPhil.org "}
        self.db.commit()
        detail = self.refused(item.id, two_way.EMAIL_IN_USE_IN_AIRTABLE)
        self.assertEqual(detail["airtable_record_id"], R(1))
        self.assertEqual(self.sink.calls, [])  # no call at all
        self.assert_click_left_nothing(item.id, uid)

    def test_the_persons_alias_on_a_row_the_last_run_read_is_refused_too(self) -> None:
        uid, item = self.live_item()
        # A run does not raise the item for an address in its read, so this
        # is the click's own guard: the item as an earlier run left it, for a
        # person whose alias is Ada's Work Email.
        self.edit_user(uid, alias_email="ada@renphil.org")
        row = self.fresh(item.id)
        row.payload = {**row.payload, "alias_email": "ada@renphil.org"}
        self.db.commit()
        detail = self.refused(item.id, two_way.EMAIL_IN_USE_IN_AIRTABLE)
        self.assertEqual(detail["airtable_record_id"], R(1))
        self.assertEqual(self.sink.calls, [])
        self.assert_click_left_nothing(item.id, uid)

    def test_a_row_with_the_address_made_since_the_run_refuses_the_create(self) -> None:
        uid, item = self.live_item()
        self.add_air_person(9, "Dee H.", work="dee.h@renphil.org", alias=" DEE.Hubmade@renphil.org ")
        detail = self.refused(item.id, airtable_writer.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(detail["row_ids"], [NEW])
        self.assertEqual(set(methods(self.sink.calls)), {"GET"})  # after the read, before any write
        self.assert_click_left_nothing(item.id, uid)

    def stale(self, change, *, send: bool | None = None, linked: str | None = None, **person) -> dict:
        uid, item = self.live_item(**person)
        change(uid)
        detail = self.refused(item.id, "item_stale")
        self.assertEqual(detail["side"], "hub")
        self.assertEqual(self.sink.calls, [])
        self.assert_click_left_nothing(item.id, uid, send=send, linked=linked)
        return detail

    def test_a_name_changed_since_the_item_is_stale(self) -> None:
        # The name alone (the item's `hub`), both name parts as they were.
        self.stale(lambda uid: self.edit_user(uid, name="Dee H. Hubmade"))

    def test_a_first_name_changed_since_the_item_is_stale(self) -> None:
        detail = self.stale(lambda uid: self.admin_edit(uid, first_name="Deanna"))
        self.assertEqual((detail["field"], detail["shown"], detail["now"]), ("first_name", "Dee", "Deanna"))

    def test_a_last_name_changed_since_the_item_is_stale(self) -> None:
        detail = self.stale(lambda uid: self.admin_edit(uid, last_name="Handmade"))
        self.assertEqual((detail["field"], detail["now"]), ("last_name", "Handmade"))

    def test_a_work_email_changed_since_the_item_is_stale(self) -> None:
        detail = self.stale(lambda uid: self.edit_user(uid, work_email="dee.new@renphil.org"))
        self.assertEqual((detail["field"], detail["now"]), ("work_email", "dee.new@renphil.org"))

    def test_an_alias_added_since_the_item_is_stale(self) -> None:
        detail = self.stale(lambda uid: self.edit_user(uid, alias_email="dee@elsewhere.org"))
        self.assertEqual((detail["field"], detail["shown"], detail["now"]), ("alias_email", None, "dee@elsewhere.org"))

    def test_an_alias_removed_since_the_item_is_stale(self) -> None:
        detail = self.stale(lambda uid: self.edit_user(uid, alias_email=None), alias="dee@elsewhere.org")
        self.assertEqual((detail["field"], detail["now"]), ("alias_email", None))

    def test_a_person_deleted_since_the_item_is_stale(self) -> None:
        self.stale(lambda uid: self.edit_user(uid, is_deleted=True))

    def test_a_person_linked_since_the_item_is_stale(self) -> None:
        self.stale(lambda uid: self.edit_user(uid, airtable_record_id=NEW), linked=NEW)

    def test_a_person_switched_off_since_the_item_is_stale(self) -> None:
        detail = self.stale(lambda uid: self.admin_edit(uid, send_to_airtable=False), send=False)
        self.assertEqual(detail["reason"], "switched_off")

    def test_a_403_fields_not_allowed_is_field_not_writable_and_the_item_stays_open(self) -> None:
        uid, item = self.live_item()
        self.sink.fail["POST"] = FORBIDDEN_FIELDS
        detail = self.refused(item.id, middleware_sink.FIELD_NOT_WRITABLE)
        self.assertEqual(detail.get("fields"), [FIRST])
        self.assertIn("'First Name'", detail["message"])  # the label, never the key
        self.assert_click_left_nothing(item.id, uid, posts=1)  # it was asked, and answered no
        self.assertEqual(len(self.tables[T_USERS]["records"]), 3)

    def test_a_405_is_operation_not_allowed_and_the_item_stays_open(self) -> None:
        uid, item = self.live_item()
        self.sink.fail["POST"] = 405
        self.refused(item.id, middleware_sink.OPERATION_NOT_ALLOWED)
        self.assert_click_left_nothing(item.id, uid, posts=1)

    def test_a_422_is_invalid_value_and_the_item_stays_open(self) -> None:
        uid, item = self.live_item()
        self.sink.fail["POST"] = 422
        detail = self.refused(item.id, airtable_writer.INVALID_VALUE)
        self.assertEqual(detail["status"], 422)
        self.assert_click_left_nothing(item.id, uid, posts=1)
        # The item is still there to answer once the cause is gone.
        self.sink.fail.clear()
        self.accept(uid)
        self.assertIsNotNone(self.user(uid).airtable_record_id)


# ─────────────────────────────────────────────────────────────────────────────
# The direct source
# ─────────────────────────────────────────────────────────────────────────────


class DirectSourceTests(People, RowsFixture):
    def no_test_sink(self):
        """The direct source as production has it: no in-memory sink."""
        return mock.patch.object(two_way, "SINK_FACTORY", None)

    def test_accept_hub_is_not_offered_and_is_refused(self) -> None:
        uid, item = self.raised()  # the run still lists the person
        self.switch_users()
        with self.no_test_sink():
            self.assertEqual(self.listed_choices(item.id), ["keep_hub"])
            detail = self.refused(item.id, airtable_reader.TWO_WAY_SOURCE_CODE)
        self.assertEqual(detail["message"], airtable_reader.DIRECT_SOURCE_REFUSAL)
        self.assertEqual(self.sink.calls, [])
        self.assert_click_left_nothing(item.id, uid)

    def test_keep_in_hub_only_still_works(self) -> None:
        uid, item = self.raised()
        with self.no_test_sink():
            self.answer_ok(item.id, "keep_hub")
        self.assertIs(self.user(uid).send_to_airtable, False)
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# Keep in Hub only
# ─────────────────────────────────────────────────────────────────────────────


class KeepTests(PeopleFixture):
    def test_it_sets_the_setting_off_and_the_next_run_counts_them(self) -> None:
        uid, item = self.raised()
        self.live()
        out = self.answer_ok(item.id, "keep_hub")
        self.assertEqual(out["outcome"], {"applied": True, "user_id": uid})
        user = self.user(uid)
        self.assertEqual((user.send_to_airtable, user.airtable_record_id), (False, None))
        self.assertEqual(self.item_logs(item.id), ["send_to_airtable_set", "item_resolved"])
        self.db.expire_all()
        log = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="send_to_airtable_set").one()
        self.assertEqual((log.entity, log.hub_id, log.field, log.airtable_record_id), ("user", uid, "send_to_airtable", f"hub:{uid}"))
        self.assertIsNone(self.person_rec(uid))  # nothing sent, nothing recorded
        self.assertEqual(self.sink.calls, [])
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.hub_items(uid), [])
            self.assertEqual(self.us(run)["hub_people_not_sent"], self.OFF + 1)
            self.assertNotIn("hub_people_added", self.us(run))
        self.assertEqual(self.sink.writes(), [])

    def test_the_answer_is_not_remembered_once_the_setting_is_undecided_again(self) -> None:
        uid, first = self.raised()
        self.answer_ok(first.id, "keep_hub")
        self.sync()
        self.admin_edit(uid, send_to_airtable=None)
        run = self.sync()
        again = self.hub_item(uid)
        self.assertNotEqual(again.id, first.id)
        self.assertIsNone(again.payload["send_to_airtable"])
        self.assertEqual(self.us(run)["hub_people_added"], 1)
        self.assertEqual(self.listed_choices(again.id), ["accept_hub", "keep_hub"])

    def test_a_person_deleted_or_linked_since_the_item_is_stale(self) -> None:
        uid, item = self.raised()
        self.edit_user(uid, airtable_record_id=NEW)
        self.refused(item.id, "item_stale", choice="keep_hub")
        self.assertIsNone(self.user(uid).send_to_airtable)
        self.edit_user(uid, airtable_record_id=None, is_deleted=True)
        self.refused(item.id, "item_stale", choice="keep_hub")
        self.assertIsNone(self.user(uid).send_to_airtable)
        self.assertEqual(self.item_logs(item.id), [])


# ─────────────────────────────────────────────────────────────────────────────
# C-d: people kept after "deleted from Airtable"
# ─────────────────────────────────────────────────────────────────────────────


class KeptAfterDeletedTests(PeopleFixture):
    def deleted(self, n: int = 3) -> tuple[int, AirtableSyncItemV2]:
        """Cy's Users row (and their Program Roles row) gone from Airtable."""
        self.ready()
        uid = self.user_id(n)
        self.tables[T_USERS]["records"] = [r for r in self.tables[T_USERS]["records"] if r["fields"].get("Record ID") != R(n)]
        self.tables[T_ROLES]["records"] = [r for r in self.tables[T_ROLES]["records"] if r["fields"].get("Employee Record ID") != R(n)]
        self.sync()
        self.assertEqual(self.hub_items(uid), [])  # still linked: asked about as deleted, nothing else
        return uid, self.item("user_deleted", R(n))

    def assert_not_offered(self, uid: int) -> None:
        user = self.user(uid)
        self.assertEqual((user.airtable_record_id, user.send_to_airtable, user.is_deleted), (None, False, False))
        run = self.sync()
        self.assertEqual(self.hub_items(uid), [])
        self.assertEqual(self.us(run)["hub_people_not_sent"], self.OFF + 1)
        self.assertNotIn("hub_people_added", self.us(run))
        self.assertEqual(self.sink.writes(), [])

    def test_keep_unlinks_and_switches_the_person_off(self) -> None:
        uid, item = self.deleted()
        self.answer_ok(item.id, "keep")
        self.assert_not_offered(uid)

    def test_remove_synced_access_unlinks_and_switches_the_person_off(self) -> None:
        uid, item = self.deleted()
        self.answer_ok(item.id, "remove_synced_access")
        self.assert_not_offered(uid)

    def test_an_admin_can_still_switch_them_on_by_hand(self) -> None:
        uid, item = self.deleted()
        self.answer_ok(item.id, "keep")
        self.admin_edit(uid, send_to_airtable=True)
        self.sync()
        self.assertIs(self.hub_item(uid).payload["send_to_airtable"], True)

    def test_switched_on_again_they_are_asked_about_without_accept_hub(self) -> None:
        """The Hub read their address in Airtable once (their old record is
        kept): they may still be there, hidden from the Hub, so creating
        them is not offered. Keep in Hub only still works."""
        uid, item = self.deleted()
        self.answer_ok(item.id, "keep")
        self.admin_edit(uid, send_to_airtable=True, first_name="Cy", last_name="Kept")
        self.live()
        self.sync()
        again = self.hub_item(uid)
        self.assertEqual(again.payload["seen_in_airtable"], R(3))
        self.assertEqual(again.payload["missing"], [])
        self.assertEqual(self.listed_choices(again.id), ["keep_hub"])
        self.sink.calls.clear()
        detail = self.refused(again.id, "invalid_choice")
        self.assertEqual(detail["choices"], ["keep_hub"])
        self.assertEqual(self.sink.calls, [])  # no call at all
        self.answer_ok(again.id, "keep_hub")
        self.assertIs(self.user(uid).send_to_airtable, False)

    def test_someone_else_with_a_departed_rows_address_is_not_offered_either(self) -> None:
        _uid, item = self.deleted()
        self.answer_ok(item.id, "delete_user")
        address = self.record(R(3)).latest_airtable["work_email"]
        self.edit_user(_uid, work_email="gone@renphil.org")  # the address is free in the Hub again
        other = self.make_person("Re", "Hire", address)
        self.sync()
        again = self.hub_item(other)
        self.assertEqual(again.payload["seen_in_airtable"], R(3))
        self.assertEqual(self.listed_choices(again.id), ["keep_hub"])

    def test_delete_user_is_unchanged(self) -> None:
        uid, item = self.deleted()
        self.answer_ok(item.id, "delete_user")
        user = self.user(uid)
        self.assertEqual((user.is_deleted, user.airtable_record_id, user.send_to_airtable), (True, R(3), None))
        run = self.sync()
        self.assertEqual(self.hub_items(uid), [])
        self.assertEqual(self.us(run)["hub_people_not_sent"], self.OFF)


# ─────────────────────────────────────────────────────────────────────────────
# The writer
# ─────────────────────────────────────────────────────────────────────────────


class WriterTests(PeopleFixture):
    def writer(self, live: bool = True) -> airtable_writer.AirtableWriter:
        if live:
            self.live()
        return two_way.make_writer(self.settings)

    def code(self, fn) -> str:
        with self.assertRaises(AirtableSyncError) as ctx:
            fn()
        return ctx.exception.code

    def test_user_values_leave_a_blank_alias_out(self) -> None:
        values = self.writer().user_values
        three = {"first_name": "Dee", "last_name": "Hubmade", "work_email": DEE}
        self.assertEqual(values("Dee", "Hubmade", DEE), three)
        for blank in (None, "", "   "):
            self.assertEqual(values("Dee", "Hubmade", DEE, blank), three, blank)
        self.assertEqual(values("Dee", "Hubmade", DEE, "dee@elsewhere.org"), {**three, "alias_email": "dee@elsewhere.org"})
        self.assertNotIn("name", values("Dee", "Hubmade", DEE, "dee@elsewhere.org"))

    def test_find_addresses_matches_work_or_alias_whatever_the_case_and_spaces(self) -> None:
        writer = self.writer()
        self.air_user(2)["Alias Email"] = "Bobby@RenPhil.org"
        self.assertEqual([r.row_id for r in writer.find_addresses("  ADA@renphil.ORG ")], [R(1)])
        self.assertEqual([r.row_id for r in writer.find_addresses(None, " bobby@renphil.org")], [R(2)])
        self.assertEqual(sorted(r.row_id for r in writer.find_addresses("ada@renphil.org", "BOBBY@RENPHIL.ORG")), [R(1), R(2)])
        self.assertEqual(writer.find_addresses(DEE, "dee@elsewhere.org"), [])
        self.assertEqual(self.sink.writes(), [])

    def test_find_addresses_needs_an_address(self) -> None:
        writer = self.writer()
        for none in ((), (None,), ("", "  "), (None, None)):
            self.assertEqual(self.code(lambda: writer.find_addresses(*none)), airtable_writer.INVALID_VALUE, none)
        self.assertEqual(self.sink.calls, [])

    def test_a_create_posts_the_values_after_one_read(self) -> None:
        result = self.writer().create_user("Dee", "Hubmade", DEE, "dee@elsewhere.org")
        self.assertEqual(result.status, "written")
        self.assertEqual(methods(self.sink.calls), ["GET", "POST"])
        self.assertEqual(self.sink.writes(), [("POST", USERS, [{**DEE_CELLS, ALIAS: "dee@elsewhere.org"}])])
        self.assertEqual(result.row_id, self.tables[T_USERS]["records"][-1]["id"])
        self.assertEqual(self.air_person(result.row_id)["Work Email"], DEE)

    def test_a_create_is_simulated_while_a_switch_is_off(self) -> None:
        result = self.writer(live=False).create_user("Dee", "Hubmade", DEE)
        self.assertEqual((result.status, result.row_id, self.sink.writes()), ("simulated", None, []))
        self.assertEqual(len(self.sink.gets(USERS)), 1)  # the duplicate check is made even so

    def test_a_row_with_one_of_the_addresses_refuses_the_create(self) -> None:
        writer = self.writer()
        exists = airtable_writer.AIRTABLE_RECORD_EXISTS
        self.assertEqual(self.code(lambda: writer.create_user("Ada", "Again", " ADA@renphil.org ")), exists)
        self.assertEqual(self.code(lambda: writer.create_user("Ada", "Again", "ada.new@renphil.org", "ada@renphil.org")), exists)
        self.air_user(2)["Alias Email"] = "bobby@renphil.org"
        self.assertEqual(self.code(lambda: writer.create_user("Bo", "Again", "bobby@renphil.org")), exists)
        self.assertEqual(self.sink.writes(), [])

    def test_the_refusal_names_the_address_that_is_taken(self) -> None:
        writer = self.writer()
        self.air_user(2)["Alias Email"] = " Bobby@RenPhil.org "

        def message(work: str, alias: str | None = None) -> str:
            with self.assertRaises(AirtableSyncError) as ctx:
                writer.create_user("Dee", "Hubmade", work, alias)
            return str(ctx.exception)

        start = "The Airtable Users table already has a row for the address"
        self.assertEqual(message("ada@renphil.org", "dee@elsewhere.org"), f"{start} ada@renphil.org.")
        self.assertEqual(message(DEE, "ada@renphil.org"), f"{start} ada@renphil.org.")
        self.assertEqual(message(" ADA@renphil.org "), f"{start} ADA@renphil.org.")
        self.assertEqual(message(DEE, "bobby@renphil.org"), f"{start} bobby@renphil.org.")
        self.assertEqual(message("ada@renphil.org", "bobby@renphil.org"), f"{start}es ada@renphil.org and bobby@renphil.org.")

    def test_a_second_create_of_the_person_is_refused(self) -> None:
        writer = self.writer()
        writer.create_user("Dee", "Hubmade", DEE)
        self.assertEqual(self.code(lambda: writer.create_user("Dee", "Hubmade", DEE)), airtable_writer.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(len(self.user_posts()), 1)

    def test_values_are_checked_before_the_read(self) -> None:
        writer = self.writer()
        invalid = airtable_writer.INVALID_VALUE
        self.assertEqual(self.code(lambda: writer.create_user(" ", "Hubmade", DEE)), invalid)
        self.assertEqual(self.code(lambda: writer.create_user("Dee", "", DEE)), invalid)
        self.assertEqual(self.code(lambda: writer.create_user("Dee", "Hubmade", "  ")), invalid)
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# The marker, and what is offered (pure)
# ─────────────────────────────────────────────────────────────────────────────


class MarkerTests(phase6.unittest.TestCase):
    def entry(self, outcome: str = "unknown", **kw) -> dict:
        values = {
            "name": "Dee Hubmade", "user_id": 7, "work_email": DEE, "alias_email": None, "sent": DEE_CELLS,
            "stamp": {"by": "admin@renphil.org", "item_id": 3},
        }
        return sent_markers.user_marker(outcome, **{**values, **kw})

    def test_the_shape(self) -> None:
        entry = self.entry(cause="timeout")
        datetime.fromisoformat(entry.pop("at"))
        self.assertEqual(
            entry,
            {
                "outcome": "unknown", "table": "users", "sent": DEE_CELLS, "by": "admin@renphil.org", "item_id": 3,
                "cause": "timeout", "type": "user", "value": "Dee Hubmade", "user_id": 7, "work_email": DEE, "alias_email": None,
            },
        )
        self.assertIsNot(entry["sent"], DEE_CELLS)  # a copy

    def test_a_simulated_one_has_no_cause_and_a_runs_has_its_run(self) -> None:
        self.assertNotIn("cause", self.entry("simulated", cause="timeout"))
        self.assertNotIn("run_id", self.entry())
        self.assertEqual(self.entry(stamp={"by": "sync run", "item_id": None, "run_id": 12})["run_id"], 12)
        self.assertEqual(self.entry(alias_email="dee@elsewhere.org")["alias_email"], "dee@elsewhere.org")

    def test_it_never_holds_a_row_id_and_needs_an_outcome(self) -> None:
        self.assertNotIn("row_id", self.entry())
        with self.assertRaises(ValueError):
            self.entry("written")

    def test_set_marker_accepts_it(self) -> None:
        record = SimpleNamespace(hub_sent={sent_markers.SENT_ONCE: {"reason": "not_created", "at": "2026-12-19T10:00:00+00:00"}})
        entry = self.entry("simulated")
        sent_markers.set_marker(record, entry)
        self.assertEqual(sent_markers.marker_of(record.hub_sent), entry)
        self.assertTrue(sent_markers.is_simulated(sent_markers.marker_of(record.hub_sent)))
        self.assertIn(sent_markers.SENT_ONCE, record.hub_sent)  # the "sent once" marker stays
        unknown = SimpleNamespace(hub_sent=None)
        sent_markers.set_marker(unknown, self.entry())
        self.assertTrue(sent_markers.is_unknown(sent_markers.marker_of(unknown.hub_sent)))


class OfferTests(phase6.unittest.TestCase):
    PAYLOAD = {"first_name": "Dee", "last_name": "Hubmade", "work_email": DEE, "alias_email": None}

    def offered(self, entity: str = "user", **payload) -> bool:
        return two_way.offers_accept_hub(AirtableSyncItemV2(kind=KIND, entity=entity, payload={**self.PAYLOAD, **payload}))

    def test_offered_with_both_names_and_the_address(self) -> None:
        self.assertTrue(self.offered())
        self.assertTrue(self.offered(alias_email="dee@elsewhere.org"))  # the alias is not needed

    def test_every_one_of_the_three_is_needed(self) -> None:
        for key in ("first_name", "last_name", "work_email"):
            for missing in (None, "", "   ", 7):
                self.assertFalse(self.offered(**{key: missing}), (key, missing))
        self.assertFalse(two_way.offers_accept_hub(AirtableSyncItemV2(kind=KIND, entity="user", payload=None)))

    def test_only_on_the_users_entity(self) -> None:
        for entity in ("cluster", "program", "program_role", "user_hub", ""):
            self.assertFalse(self.offered(entity), entity)

    def test_the_kinds_own_choice_is_keep_in_hub_only(self) -> None:
        self.assertEqual(resolutions.CHOICES[KIND], ("keep_hub",))
        self.assertEqual((KIND, users_step.USER_HUB, users_step.hub_key(12)), ("user_hub_added", "user_hub", "hub:12"))


if __name__ == "__main__":
    phase6.unittest.main()
