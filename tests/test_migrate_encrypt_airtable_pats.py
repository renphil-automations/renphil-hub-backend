"""P3 of plan_airtable_pat_encryption_2026-12-08.md: the migration script
`scripts/migrate_encrypt_airtable_pats.py` (section 4.5).

* `DryRunTests`: writes nothing (stored bytes compared in a fresh query),
  the round trip with a configured key and with a throwaway key, settings
  resolved once, no per-row settings read or log.
* `CommitTests`: clear values encrypted with the first key, every other
  field byte-identical, idempotent; props-only rows encrypted in place, stale
  props copies deleted (orphans too); blank, encrypted, non-Airtable and Form
  values untouched; unreadable and non-string rows never touched; a row
  changed during the run is skipped and the rest committed; an error rolls
  everything back; the app reads every migrated widget.
* `VerifyTests`, `DecryptTests`, `RotateTests`: the other modes.
* `GuardTests`: --expect-host, no key, conflicting arguments, the dialect,
  settings that don't load.
* `OutsideTests`, `RecheckTests`, `HostTests`, `ExpectTests` (security review
  2026-12-10, findings 3 to 7): a token outside an Airtable widget is found
  by content, listed, exit 1, never written; a write undone by a save during
  the run is caught by the re-read after the commit; the host guard (query
  string redirects, IP hosts, case, Neon endpoint names); `--verify
  --expect-first-key` / `--expect-clear`.
* `LeakTests`: no output line or log record holds a token, a hint, a
  ciphertext or a key, in any mode.

Owner answers (P3, 2026-12-09): CAS miss = skip the row, commit the rest,
exit 1; unreadable = never touched, listed with its key id, exit 1; exit
codes 0 / 1 / 2; non-string = own category, exit 1; whitespace-only = blank;
a props `pat` on a row with page_content_id is stale even when page_content
has none; only --commit deletes stale copies.

In-memory SQLite, same fixture convention as `test_airtable_pat_encryption`.
Never reaches the developer database: the script is always given the test
session, and the CLI's own-session path is patched.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import unittest
import uuid
from unittest import mock

from sqlalchemy import create_engine, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg2://validation:validation@localhost/validation",
)
os.environ.setdefault(
    "DATABASE_URL_V2",
    "postgresql+psycopg2://validation:validation@localhost/validation_v2",
)
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-pat-migration-script-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2  # noqa: E402
from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.form_details import FormDetailsV2  # noqa: E402
from app.db_v2.models.gridstack import GridstackV2  # noqa: E402
from app.db_v2.models.hub import HubV2  # noqa: E402
from app.db_v2.models.page_content import PageContentV2  # noqa: E402
from app.db_v2.models.tab import TabV2  # noqa: E402
from app.helpers import secret_box  # noqa: E402
from app.main import create_app  # noqa: E402,F401  (registers every model on BaseV2)
from app.services import gridstack_service as gs  # noqa: E402
from app.services.nav_tab_service import create_nav_tab_v2, get_nav_tab_by_document_id  # noqa: E402
from scripts import migrate_encrypt_airtable_pats as script  # noqa: E402
from tests import _pat_keys as keys  # noqa: E402

setUpModule, tearDownModule = keys.module_key_fixtures()

URL = "https://airtable.com/appFAKE00000000AA/tblFAKE00000000BB/viwFAKE00000000CC"
STAMP = "2026-11-01T10:00:00+00:00"

T_TABLE = "patMIGTEST0001.secretTABLE0123456789abcdef"
T_METRIC = " patMIGTEST0002.secretMETRIC0123456789abcd "  # padded: encrypted exactly
T_CHART = "patMIGTEST0003.secretCHART0123456789abcdef"  # seeded encrypted
T_PROPS = "patMIGTEST0004.secretPROPSONLY0123456789ab"
T_LIVE = "patMIGTEST0005.secretLIVECOPY0123456789abc"
T_STALE = "patMIGTEST0006.secretSTALECOPY0123456789ab"
T_ORPHAN = "patMIGTEST0007.secretORPHAN0123456789abcde"
T_OTHER_WIDGET = "patMIGTEST0008.secretNOTAIRTABLE012345678"
T_FORM = "patMIGTEST0009.secretFORMWIDGET0123456789a"
T_OTHER_KEY = "patMIGTEST0010.secretOTHERKEY0123456789abc"
ALL_TOKENS = (
    T_TABLE, T_METRIC, T_CHART, T_PROPS, T_LIVE, T_STALE, T_ORPHAN,
    T_OTHER_WIDGET, T_FORM, T_OTHER_KEY,
)
HINTS = [t.strip().partition(".")[0] for t in ALL_TOKENS]

HOST = "localhost"
COMMIT = ["--commit", "--expect-host", HOST]
DECRYPT = ["--decrypt", "--commit", "--expect-host", HOST]
ROTATE = ["--rotate", "--commit", "--expect-host", HOST]


def kid(key: str) -> str:
    return secret_box.key_id(key)


def data(**extra) -> dict:
    return {
        "title": "Grants",
        "sourceUrl": URL,
        "selectedColumns": ["Name", "Status"],
        "filters": [],
        "personalizeEnabled": False,
        **extra,
    }


class _Fixture(unittest.TestCase):
    PAT_ENV = keys.key_env()

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, self.PAT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        secret_box.reset_log_state()
        self.addCleanup(secret_box.reset_log_state)
        # The host token of the test session (SQLite has none). Each
        # patcher stopped on its own: never `mock.patch.stopall` here.
        patcher = mock.patch.object(script, "database_host", return_value=HOST)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The CLI's own session must never be built in these tests.
        patcher = mock.patch.object(script, "_session", side_effect=AssertionError("own session"))
        patcher.start()
        self.addCleanup(patcher.stop)

        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        BaseV2.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self._session_factory = sessionmaker(bind=self.engine)
        self.db = self._session_factory()
        self.addCleanup(self.db.close)
        self.db.add(HubV2(document_id="hub-doc"))
        self.db.commit()
        nav = create_nav_tab_v2(self.db, title="Nav MIG")
        nav_id = get_nav_tab_by_document_id(self.db, nav["documentId"]).id
        root = gs.create_tab_v2(self.db, title="Root MIG", nav_tab_id=nav_id)
        tab_id = self.db.query(TabV2).filter(TabV2.document_id == root["documentId"]).first().id
        self.gridstack_id = (
            self.db.query(GridstackV2)
            .filter(GridstackV2.parent_tab_id == tab_id, GridstackV2.parent_id.is_(None))
            .first()
            .id
        )
        self.chart_cipher = keys.encrypt_for_test(T_CHART)
        self.ids: dict[str, int] = {}
        self.ids["table"] = self._widget("table", data(pat=T_TABLE, patUpdatedAt=STAMP))
        self.ids["metric"] = self._widget(
            "metric", data(pat=T_METRIC, patUpdatedAt=STAMP, metric={"op": "count"}),
            type_=gs.AIRTABLE_METRIC_WIDGET_TYPE,
        )
        self.ids["chart"] = self._widget(
            "chart", data(pat=self.chart_cipher, patUpdatedAt=STAMP), type_=gs.AIRTABLE_CHART_WIDGET_TYPE
        )
        self.ids["blank"] = self._widget("blank", data(pat="   "))
        self.ids["none"] = self._widget("none", data())
        self.ids["props_only"] = self._widget(
            "props-only", None, props={"pat": T_PROPS, "sourceUrl": URL, "patUpdatedAt": STAMP, "min_w": 2}
        )
        self.ids["stale"] = self._widget(
            "stale", data(pat=T_LIVE, patUpdatedAt=STAMP), props={"pat": T_STALE, "min_w": 3}
        )
        self.ids["orphan"] = self._widget("orphan", data(), props={"pat": T_ORPHAN, "order": 1})
        self.ids["form"] = self._widget("form", None, type_="form")
        self.db.add(FormDetailsV2(component_id=self.ids["form"], form_id=uuid.uuid4(), pat=T_FORM))
        self.db.commit()

    # ── helpers ──────────────────────────────────────────────────────────

    def _add_not_airtable(self) -> None:
        """A non-Airtable widget holding a `pat` in both places. Not in the
        base fixture: it makes every mode exit 1 (see `OutsideTests`)."""
        self.ids["not_airtable"] = self._widget(
            "quick", {"pat": T_OTHER_WIDGET}, type_="quick_actions", props={"pat": T_OTHER_WIDGET}
        )

    def _widget(self, link: str, content: dict | None, *, type_: str = gs.AIRTABLE_WIDGET_TYPE,
                props: dict | None = None) -> int:
        component = ComponentV2(link=link, title=link, type=type_, gridstack_id=self.gridstack_id, props=props)
        self.db.add(component)
        self.db.commit()
        if content is not None:
            page_content = PageContentV2(content=content)
            self.db.add(page_content)
            self.db.flush()
            component.page_content_id = page_content.id
            self.db.commit()
        return component.id

    def run_script(self, argv: list[str], env: dict | None = None) -> tuple[int, str]:
        out = io.StringIO()
        err = io.StringIO()
        ctx = mock.patch.dict(os.environ, env) if env is not None else contextlib.nullcontext()
        with ctx, contextlib.redirect_stderr(err):
            code = script.main(argv, out=out, db=self.db)
        self.last_stderr = err.getvalue()
        return code, out.getvalue()

    def snapshot(self) -> dict:
        """Stored bytes of every row, read in a fresh session."""
        other = self._session_factory()
        try:
            return {
                "components": other.execute(
                    text("SELECT id, page_content_id, CAST(props AS TEXT) FROM components ORDER BY id")
                ).fetchall(),
                "page_contents": other.execute(
                    text("SELECT id, CAST(content AS TEXT) FROM page_contents ORDER BY id")
                ).fetchall(),
                "form_details": other.execute(text("SELECT id, pat FROM form_details ORDER BY id")).fetchall(),
            }
        finally:
            other.close()

    def row_bytes(self, name: str) -> tuple:
        other = self._session_factory()
        try:
            cid = self.ids[name]
            props, pc_id = other.execute(
                text("SELECT CAST(props AS TEXT), page_content_id FROM components WHERE id = :i"), {"i": cid}
            ).one()
            content = None
            if pc_id is not None:
                content = other.execute(
                    text("SELECT CAST(content AS TEXT) FROM page_contents WHERE id = :i"), {"i": pc_id}
                ).scalar()
            return props, content
        finally:
            other.close()

    def stored(self, name: str) -> tuple[dict | None, dict | None]:
        """(props, page_content.content) of a widget, fresh."""
        other = self._session_factory()
        try:
            component = other.query(ComponentV2).filter(ComponentV2.id == self.ids[name]).one()
            content = None
            if component.page_content_id is not None:
                content = other.query(PageContentV2).filter(
                    PageContentV2.id == component.page_content_id
                ).one().content
            return component.props, content
        finally:
            other.close()

    def assert_encrypted(self, stored, clear: str, key: str = keys.TEST_KEY) -> None:
        self.assertIsInstance(stored, str)
        self.assertTrue(stored.startswith(f"enc:v1:{kid(key)}:"), "not encrypted with the expected key")
        self.assertEqual(secret_box.decrypt_with_keys(stored, [key]), clear)

    def count(self, output: str, name: str) -> int:
        for line in output.splitlines():
            if line.startswith(name + ": "):
                return int(line[len(name) + 2:].split()[0])
        self.fail(f"no line {name!r} in the output")

    def listed(self, output: str, name: str) -> list[str]:
        lines = output.splitlines()
        try:
            start = lines.index(name + ":")
        except ValueError:
            return []
        out = []
        for line in lines[start + 1:]:
            if not line.startswith("  "):
                break
            out.append(line.strip())
        return out

    def label(self, name: str, suffix: str = "") -> str:
        return f"component {self.ids[name]}{suffix}"

    def all_secrets(self, *extra: str) -> list[str]:
        values = [*ALL_TOKENS, self.chart_cipher, *extra]
        # Every stored value now (ciphertexts included).
        snap = self.snapshot()
        for _cid, _pc, props in snap["components"]:
            values += _pats_in(props)
        for _id, content in snap["page_contents"]:
            values += _pats_in(content)
        return keys.secrets_of(*[v for v in values if v.strip()]) + HINTS


def _pats_in(blob: str | None) -> list[str]:
    import json

    if not blob:
        return []
    value = json.loads(blob)
    pat = value.get("pat") if isinstance(value, dict) else None
    return [pat] if isinstance(pat, str) else []


# ══════════════════════════════════════════════════════════════════════
#   dry run
# ══════════════════════════════════════════════════════════════════════


class DryRunTests(_Fixture):
    def test_the_dry_run_writes_nothing_and_counts_with_a_key(self) -> None:
        before = self.snapshot()
        code, out = self.run_script([])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(code, 0)
        self.assertIn("Database host: localhost", out)
        self.assertIn("Mode: dry run (writes nothing)", out)
        self.assertIn(f"first (key {kid(keys.TEST_KEY)}) encrypts", out)
        self.assertIn("Airtable widgets: 8", out)
        self.assertEqual(self.count(out, "Already encrypted"), 1)
        self.assertIn(f"Already encrypted: 1 (key {kid(keys.TEST_KEY)}: 1)", out)
        self.assertEqual(self.count(out, "Clear, to encrypt"), 4)
        self.assertEqual(
            self.listed(out, "Clear, to encrypt"),
            [self.label("table"), self.label("metric"), self.label("props_only", " (props)"), self.label("stale")],
        )
        self.assertEqual(self.count(out, "Blank (no token)"), 3)  # blank, none, orphan
        self.assertEqual(self.count(out, "Unreadable (not touched)"), 0)
        self.assertEqual(self.count(out, "Props-only rows"), 1)
        self.assertEqual(self.count(out, "Stale props copies"), 2)
        self.assertEqual(
            self.listed(out, "Stale props copies"),
            [self.label("stale", " (props, stale copy)"), self.label("orphan", " (props, stale copy)")],
        )
        self.assertEqual(self.count(out, "Round-trip failures (not written)"), 0)
        self.assertIn("Nothing written.", out)

    def test_the_dry_run_without_a_key_uses_a_throwaway_key(self) -> None:
        before = self.snapshot()
        with mock.patch.object(
            secret_box, "generate_throwaway_key", wraps=secret_box.generate_throwaway_key
        ) as throwaway:
            code, out = self.run_script([], env=keys.NO_KEY_ENV)
        self.assertEqual(throwaway.call_count, 1)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("Keys: none configured", out)
        self.assertIn("throwaway key", out)
        self.assertEqual(self.count(out, "Clear, to encrypt"), 4)
        self.assertEqual(self.count(out, "Round-trip failures (not written)"), 0)
        # The seeded ciphertext can't be read without its key: listed, exit 1.
        self.assertEqual(self.listed(out, "Unreadable (not touched)"),
                         [self.label("chart", f" (needs key {kid(keys.TEST_KEY)})")])
        self.assertEqual(code, 1)

    def test_the_round_trip_is_checked(self) -> None:
        real = secret_box.decrypt_with_keys

        def _wrong(stored, key_list):
            return real(stored, key_list) + "x"

        with mock.patch.object(script.secret_box, "decrypt_with_keys", _wrong):
            code, out = self.run_script([])
        self.assertEqual(self.count(out, "Round-trip failures (not written)"), 4)
        self.assertEqual(self.count(out, "Clear, to encrypt"), 0)
        self.assertEqual(code, 1)

    def test_settings_are_resolved_once_and_nothing_reads_them_per_row(self) -> None:
        forbidden = AssertionError("per-row settings read or log")
        with mock.patch.object(script, "get_settings", wraps=script.get_settings) as settings, \
                mock.patch.object(secret_box, "read_secret", side_effect=forbidden), \
                mock.patch.object(secret_box, "decrypt_secret", side_effect=forbidden), \
                mock.patch.object(secret_box, "encrypt_secret", side_effect=forbidden):
            for argv in ([], COMMIT, ["--verify"], ROTATE, DECRYPT):
                self.run_script(argv)
        self.assertEqual(settings.call_count, 5, "one settings read per run")


# ══════════════════════════════════════════════════════════════════════
#   --commit
# ══════════════════════════════════════════════════════════════════════


class CommitTests(_Fixture):
    def test_commit_encrypts_every_clear_value_and_nothing_else(self) -> None:
        before = {name: self.stored(name) for name in self.ids}
        code, out = self.run_script(COMMIT)
        self.assertEqual(code, 0, out)
        self.assertIn("Committed.", out)
        self.assertEqual(self.count(out, "Encrypted now"), 4)
        for name, token in (("table", T_TABLE), ("metric", T_METRIC), ("stale", T_LIVE)):
            props, content = self.stored(name)
            self.assert_encrypted(content["pat"], token)  # padded metric: exact string
            old_content = before[name][1]
            self.assertEqual({k: v for k, v in content.items() if k != "pat"},
                             {k: v for k, v in old_content.items() if k != "pat"})
            self.assertEqual(content["patUpdatedAt"], STAMP)
            self.assertEqual(list(content), list(old_content), "key order kept")

    def test_a_second_run_changes_nothing(self) -> None:
        self.run_script(COMMIT)
        after_first = self.snapshot()
        code, out = self.run_script(COMMIT)
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), after_first)
        self.assertEqual(self.count(out, "Encrypted now"), 0)
        self.assertEqual(self.count(out, "Stale props copies deleted"), 0)
        self.assertEqual(self.count(out, "Already encrypted"), 5)

    def test_props_only_rows_are_encrypted_in_place(self) -> None:
        self.run_script(COMMIT)
        props, content = self.stored("props_only")
        self.assertIsNone(content)
        self.assert_encrypted(props["pat"], T_PROPS)
        self.assertEqual({k: v for k, v in props.items() if k != "pat"},
                         {"sourceUrl": URL, "patUpdatedAt": STAMP, "min_w": 2})
        other = self._session_factory()
        try:
            component = other.query(ComponentV2).filter(ComponentV2.id == self.ids["props_only"]).one()
            self.assertIsNone(component.page_content_id)
        finally:
            other.close()

    def test_stale_props_copies_are_deleted_and_the_live_value_encrypted(self) -> None:
        code, out = self.run_script(COMMIT)
        props, content = self.stored("stale")
        self.assertEqual(props, {"min_w": 3})
        self.assert_encrypted(content["pat"], T_LIVE)
        props, content = self.stored("orphan")
        self.assertEqual(props, {"order": 1})
        self.assertNotIn("pat", content)
        self.assertEqual(
            self.listed(out, "Stale props copies deleted"),
            [self.label("stale", " (props, stale copy)"), self.label("orphan", " (props, stale copy)")],
        )

    def test_blank_encrypted_non_airtable_and_form_values_are_untouched(self) -> None:
        self._add_not_airtable()
        before = {name: self.row_bytes(name) for name in ("blank", "none", "chart", "not_airtable", "form")}
        form_before = self.snapshot()["form_details"]
        self.run_script(COMMIT)
        for name, value in before.items():
            self.assertEqual(self.row_bytes(name), value, name)
        self.assertEqual(self.snapshot()["form_details"], form_before)

    def test_unreadable_and_non_string_rows_are_never_touched(self) -> None:
        other_cipher = keys.encrypt_for_test(T_OTHER_KEY, keys.OTHER_KEY)
        self.ids["other_key"] = self._widget(
            "other-key", data(pat=other_cipher), props={"pat": T_STALE}
        )
        self.ids["corrupt"] = self._widget("corrupt", data(pat=f"enc:v1:{kid(keys.TEST_KEY)}:notfernet"))
        self.ids["number"] = self._widget("number", data(pat=12345), props={"pat": T_STALE})
        before = {name: self.row_bytes(name) for name in ("other_key", "corrupt", "number")}
        code, out = self.run_script(COMMIT)
        self.assertEqual(code, 1)
        for name, value in before.items():
            self.assertEqual(self.row_bytes(name), value, f"{name} touched (stale copy included)")
        self.assertEqual(self.listed(out, "Unreadable (not touched)"), [
            self.label("other_key", f" (needs key {kid(keys.OTHER_KEY)})"),
            self.label("corrupt", f" (needs key {kid(keys.TEST_KEY)})"),
        ])
        by_kid = ", ".join(f"key {k}: 1" for k in sorted((kid(keys.OTHER_KEY), kid(keys.TEST_KEY))))
        self.assertIn(f"Unreadable (not touched): 2 ({by_kid})", out)
        self.assertEqual(self.listed(out, "Not a string (not touched)"), [self.label("number")])
        # The rest of the run went through.
        self.assert_encrypted(self.stored("table")[1]["pat"], T_TABLE)

    def test_a_row_changed_during_the_run_is_skipped_and_the_rest_committed(self) -> None:
        real = script._cas_page_content
        table_pc = self._pc_id("table")

        def _concurrent_save_first(db, pc_id, as_read, new):
            if pc_id == table_pc:
                # An editor's config save lands between the read and the write.
                db.execute(update(PageContentV2).where(PageContentV2.id == pc_id)
                           .values(content={**as_read, "note": "saved meanwhile"}))
            return real(db, pc_id, as_read, new)

        with mock.patch.object(script, "_cas_page_content", _concurrent_save_first):
            code, out = self.run_script(COMMIT)
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, "Changed during the run, run again"), [self.label("table")])
        _props, content = self.stored("table")
        self.assertEqual(content["pat"], T_TABLE, "the concurrent save is kept")
        self.assertEqual(content["note"], "saved meanwhile")
        self.assert_encrypted(self.stored("metric")[1]["pat"], T_METRIC)
        self.assertIn("Committed.", out)
        # Run again: the row is migrated, the concurrent change kept.
        code, _out = self.run_script(COMMIT)
        self.assertEqual(code, 0)
        _props, content = self.stored("table")
        self.assert_encrypted(content["pat"], T_TABLE)
        self.assertEqual(content["note"], "saved meanwhile")

    def test_a_props_row_changed_during_the_run_is_skipped(self) -> None:
        real = script._cas_props
        target = self.ids["props_only"]

        def _concurrent(db, component_id, as_read, new):
            if component_id == target:
                db.execute(update(ComponentV2).where(ComponentV2.id == component_id)
                           .values(props={**as_read, "min_w": 9}))
            return real(db, component_id, as_read, new)

        with mock.patch.object(script, "_cas_props", _concurrent):
            code, out = self.run_script(COMMIT)
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, "Changed during the run, run again"), [self.label("props_only", " (props)")])
        props, _ = self.stored("props_only")
        self.assertEqual(props["pat"], T_PROPS)
        self.assertEqual(props["min_w"], 9)

    def test_an_error_rolls_the_whole_run_back(self) -> None:
        before = self.snapshot()
        real = script._cas_page_content
        calls = []

        def _boom(db, pc_id, as_read, new):
            calls.append(pc_id)
            if len(calls) == 2:
                raise RuntimeError(f"connection lost while writing {T_TABLE} {new.get('pat')}")
            return real(db, pc_id, as_read, new)

        with mock.patch.object(script, "_cas_page_content", _boom):
            code, out = self.run_script(COMMIT)
        self.assertEqual(code, 1)
        self.assertEqual(self.snapshot(), before, "the first write was rolled back")
        self.assertIn("ERROR: RuntimeError. Rolled back, nothing written.", out)
        keys.assert_no_secret(self, out, self.all_secrets(), "error output")

    def test_the_app_reads_every_migrated_widget(self) -> None:
        self.run_script(COMMIT)
        for name, token in (("table", T_TABLE), ("metric", T_METRIC), ("chart", T_CHART),
                            ("props_only", T_PROPS), ("stale", T_LIVE)):
            bundle = gs.get_airtable_component_bundle(self.db, self._link(name))
            self.assertEqual(bundle.pat, token.strip(), name)
            config = gs.get_airtable_component_config(self.db, self._link(name))
            self.assertTrue(config["hasPat"])
            self.assertFalse(config["patUnreadable"])
            self.assertEqual(config["patHint"], token.strip().partition(".")[0])
            self.assertEqual(gs.get_airtable_pat_for_component(self.db, self._link(name)), token.strip())

    def _pc_id(self, name: str) -> int:
        return self.db.query(ComponentV2).filter(ComponentV2.id == self.ids[name]).one().page_content_id

    def _link(self, name: str) -> str:
        return self.db.query(ComponentV2).filter(ComponentV2.id == self.ids[name]).one().link


# ══════════════════════════════════════════════════════════════════════
#   --verify
# ══════════════════════════════════════════════════════════════════════


class VerifyTests(_Fixture):
    def test_verify_before_the_migration_reports_clear_values(self) -> None:
        before = self.snapshot()
        code, out = self.run_script(["--verify"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(code, 1)
        self.assertIn("Mode: verify (writes nothing)", out)
        # 4 live clear values + 2 stale clear copies.
        self.assertEqual(self.count(out, "Still in clear"), 6)
        self.assertIn(self.label("orphan", " (props, stale copy)"), self.listed(out, "Still in clear"))
        self.assertIn(f"Encrypted and readable: 1 (key {kid(keys.TEST_KEY)}: 1)", out)
        self.assertEqual(self.count(out, "Unreadable"), 0)

    def test_verify_after_the_migration_is_clean(self) -> None:
        self.run_script(COMMIT)
        after = self.snapshot()
        code, out = self.run_script(["--verify"])
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.count(out, "Still in clear"), 0)
        self.assertEqual(self.count(out, "Unreadable"), 0)
        self.assertIn(f"Encrypted and readable: 5 (key {kid(keys.TEST_KEY)}: 5)", out)
        self.assertEqual(self.count(out, "Stale props copies"), 0)

    def test_verify_counts_per_key_id(self) -> None:
        self.run_script(COMMIT)
        self._widget("other-key", data(pat=keys.encrypt_for_test(T_OTHER_KEY, keys.OTHER_KEY)))
        code, out = self.run_script(["--verify"])
        self.assertEqual(code, 1)
        self.assertIn(f"Unreadable: 1 (key {kid(keys.OTHER_KEY)}: 1)", out)
        code, out = self.run_script(
            ["--verify"], env=keys.key_env(f"{keys.TEST_KEY},{keys.OTHER_KEY}")
        )
        self.assertEqual(code, 0, out)
        counts = {kid(keys.OTHER_KEY): 1, kid(keys.TEST_KEY): 5}
        by_kid = ", ".join(f"key {k}: {counts[k]}" for k in sorted(counts))
        self.assertIn(f"Encrypted and readable: 6 ({by_kid})", out)

    def test_verify_reports_a_non_string_value(self) -> None:
        self.run_script(COMMIT)
        self._widget("number", data(pat=12345))
        code, out = self.run_script(["--verify"])
        self.assertEqual(code, 1)
        self.assertEqual(self.count(out, "Not a string"), 1)


# ══════════════════════════════════════════════════════════════════════
#   --decrypt --commit
# ══════════════════════════════════════════════════════════════════════


class DecryptTests(_Fixture):
    def test_decrypt_gives_back_the_exact_clear_values(self) -> None:
        self.run_script(COMMIT)
        code, out = self.run_script(DECRYPT)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.count(out, "Decrypted"), 5)
        for name, token in (("table", T_TABLE), ("metric", T_METRIC), ("chart", T_CHART), ("stale", T_LIVE)):
            self.assertEqual(self.stored(name)[1]["pat"], token, name)
            self.assertEqual(self.stored(name)[1]["patUpdatedAt"], STAMP)
        self.assertEqual(self.stored("props_only")[0]["pat"], T_PROPS)
        code, out = self.run_script(DECRYPT)
        self.assertEqual(self.count(out, "Decrypted"), 0)
        self.assertEqual(self.count(out, "Already in clear"), 5)

    def test_decrypt_leaves_stale_copies_and_unreadable_values(self) -> None:
        other_cipher = keys.encrypt_for_test(T_OTHER_KEY, keys.OTHER_KEY)
        self.ids["other_key"] = self._widget("other-key", data(pat=other_cipher))
        # A stale copy on a row whose live value IS decrypted by this run.
        self.ids["enc_stale"] = self._widget(
            "enc-stale", data(pat=keys.encrypt_for_test(T_LIVE)), props={"pat": T_STALE, "min_w": 4}
        )
        before = self.row_bytes("other_key")
        stale_before = self.stored("stale")[0]
        code, out = self.run_script(DECRYPT)
        self.assertEqual(code, 1)
        self.assertEqual(self.row_bytes("other_key"), before)
        self.assertEqual(self.stored("stale")[0], stale_before)
        props, content = self.stored("enc_stale")
        self.assertEqual(content["pat"], T_LIVE)
        self.assertEqual(props, {"pat": T_STALE, "min_w": 4}, "--decrypt never deletes a stale copy")
        self.assertEqual(self.count(out, "Stale props copies (not changed)"), 3)
        self.assertEqual(self.stored("chart")[1]["pat"], T_CHART)


# ══════════════════════════════════════════════════════════════════════
#   --rotate --commit
# ══════════════════════════════════════════════════════════════════════


class RotateTests(_Fixture):
    def test_rotate_moves_every_value_to_the_first_key(self) -> None:
        old, new = keys.TEST_KEY, secret_box.generate_throwaway_key()
        self.run_script(COMMIT)  # everything on OLD
        self.ids["on_new"] = self._widget("on-new", data(pat=keys.encrypt_for_test(T_OTHER_KEY, new)))
        on_new_before = self.row_bytes("on_new")
        env = keys.key_env(f"{new},{old}")
        code, out = self.run_script(ROTATE, env=env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.count(out, f"Re-encrypted to key {kid(new)}"), 5)
        self.assertEqual(self.listed(out, f"Already on key {kid(new)}"), [self.label("on_new")])
        self.assertEqual(self.row_bytes("on_new"), on_new_before)
        for name, token in (("table", T_TABLE), ("metric", T_METRIC), ("chart", T_CHART), ("stale", T_LIVE),
                            ("on_new", T_OTHER_KEY)):
            self.assert_encrypted(self.stored(name)[1]["pat"], token, key=new)  # NEW alone decrypts
        self.assert_encrypted(self.stored("props_only")[0]["pat"], T_PROPS, key=new)
        self.assertEqual(self.stored("table")[1]["patUpdatedAt"], STAMP)
        after = self.snapshot()
        code, out = self.run_script(ROTATE, env=env)
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), after, "a second rotation changes nothing")
        self.assertEqual(self.count(out, f"Re-encrypted to key {kid(new)}"), 0)

    def test_rotate_skips_clear_values_and_leaves_unreadable_ones(self) -> None:
        other_cipher = keys.encrypt_for_test(T_OTHER_KEY, keys.OTHER_KEY)
        self.ids["other_key"] = self._widget("other-key", data(pat=other_cipher))
        before = self.row_bytes("other_key")
        new = secret_box.generate_throwaway_key()
        code, out = self.run_script(ROTATE, env=keys.key_env(f"{new},{keys.TEST_KEY}"))
        self.assertEqual(code, 1)
        self.assertEqual(self.row_bytes("other_key"), before)
        self.assertEqual(self.count(out, "In clear (not rotated; --commit encrypts them)"), 4)
        self.assertEqual(self.stored("table")[1]["pat"], T_TABLE)
        self.assert_encrypted(self.stored("chart")[1]["pat"], T_CHART, key=new)


# ══════════════════════════════════════════════════════════════════════
#   guards
# ══════════════════════════════════════════════════════════════════════


class GuardTests(_Fixture):
    def test_a_writing_mode_without_expect_host_writes_nothing(self) -> None:
        before = self.snapshot()
        for argv in (["--commit"], ["--decrypt", "--commit"], ["--rotate", "--commit"]):
            with mock.patch.object(script, "scan", side_effect=AssertionError("scanned")):
                code, out = self.run_script(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("a writing mode needs --expect-host", out)
            self.assertNotIn("--expect-host localhost", out, "no value to paste back")
        self.assertEqual(self.snapshot(), before)

    def test_a_host_mismatch_writes_nothing(self) -> None:
        before = self.snapshot()
        for argv in (["--commit"], ["--decrypt", "--commit"], ["--rotate", "--commit"]):
            with mock.patch.object(script, "scan", side_effect=AssertionError("scanned")):
                code, out = self.run_script([*argv, "--expect-host", "ep-raspy-silence"])
            self.assertEqual(code, 2)
            self.assertIn("--expect-host is 'ep-raspy-silence' but the database host is 'localhost'", out)
        self.assertEqual(self.snapshot(), before)

    def test_the_dry_run_and_verify_do_not_need_expect_host(self) -> None:
        self.assertEqual(self.run_script([])[0], 0)
        self.assertEqual(self.run_script(["--verify"])[0], 1)  # clear values: needs a look

    def test_commit_without_a_key_refuses_and_makes_no_throwaway_key(self) -> None:
        before = self.snapshot()
        with mock.patch.object(secret_box, "generate_throwaway_key", side_effect=AssertionError("throwaway")):
            for argv in (COMMIT, DECRYPT, ROTATE):
                code, out = self.run_script(argv, env=keys.NO_KEY_ENV)
                self.assertEqual(code, 2)
                self.assertIn("no key configured", out)
        self.assertEqual(self.snapshot(), before)

    def test_conflicting_arguments_are_rejected(self) -> None:
        cases = {
            ("--verify", "--commit"): "--verify writes nothing",
            ("--verify", "--decrypt"): "--verify writes nothing",
            ("--verify", "--rotate", "--commit"): "--verify writes nothing",
            ("--decrypt",): "--decrypt and --rotate write: add --commit",
            ("--rotate",): "--decrypt and --rotate write: add --commit",
            ("--rotate", "--decrypt", "--commit"): "separate runs",
            ("--expect-first-key",): "only go with --verify",
            ("--commit", "--expect-clear"): "only go with --verify",
            ("--verify", "--expect-first-key", "--expect-clear"): "opposite states",
            ("--bogus",): "unrecognized arguments",
        }
        before = self.snapshot()
        for argv, message in cases.items():
            with mock.patch.object(script, "get_settings", side_effect=AssertionError("settings")):
                code, _out = self.run_script(list(argv))
            self.assertEqual(code, 2, argv)
            self.assertIn(message, self.last_stderr, argv)
        self.assertEqual(self.snapshot(), before)

    def test_a_non_postgresql_database_is_refused_on_the_cli_path(self) -> None:
        own = self._session_factory()
        out = io.StringIO()
        with mock.patch.object(script, "_session", return_value=own), \
                mock.patch.object(script, "scan", side_effect=AssertionError("scanned")):
            code = script.main(["--verify"], out=out)
        self.assertEqual(code, 2)
        self.assertIn("REFUSED: the database dialect is 'sqlite'", out.getvalue())

    def test_settings_that_do_not_load_are_refused_without_the_value(self) -> None:
        code, out = self.run_script([], env=keys.key_env("not-a-fernet-key-SECRETVALUE"))
        self.assertEqual(code, 2)
        self.assertIn("REFUSED: the settings could not be loaded", out)
        self.assertNotIn("SECRETVALUE", out)

    def test_the_host_token_is_the_first_label_only(self) -> None:
        bind = mock.Mock()
        bind.url.host = "ep-raspy-silence-a1b2c3.eu-central-1.aws.neon.tech"
        db = mock.Mock()
        db.get_bind.return_value = bind
        self.assertEqual(_real_database_host(db), "ep-raspy-silence-a1b2c3")
        bind.url.host = None
        self.assertEqual(_real_database_host(db), "(no host)")
        # Lower case; an IP whole, never its first octet.
        for raw_host, expected in (
            ("LOCALHOST", "localhost"), ("EP-Raspy-Silence-A1.neon.tech", "ep-raspy-silence-a1"),
            ("127.0.0.1", "127.0.0.1"), ("10.2.3.4", "10.2.3.4"), ("::1", "::1"), ("[::1]", "[::1]"),
        ):
            bind.url.host = raw_host
            self.assertEqual(_real_database_host(db), expected, raw_host)


_real_database_host = script.database_host


# ══════════════════════════════════════════════════════════════════════
#   a token outside an Airtable widget (review finding 3)
# ══════════════════════════════════════════════════════════════════════

OUTSIDE = "Outside an Airtable widget (never read by the app, not touched)"


class OutsideTests(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        self._add_not_airtable()
        # An Airtable widget whose type was changed to a mirror by a canvas
        # save: its old content row, token included, stays attached.
        self.ids["was_airtable"] = self._widget("was-airtable", data(pat=T_OTHER_KEY), type_="mirror")
        # A content row no component points at.
        orphan = PageContentV2(content={"pat": T_ORPHAN, "title": "left behind"})
        self.db.add(orphan)
        # Not tokens: a nested `pat`, a list, a blank one.
        self.ids["nested"] = self._widget("nested", {"cards": [{"pat": "x"}], "note": '"pat"'}, type_="detail_cards")
        self.ids["list"] = self._widget("list", None, type_="block_note")
        self.db.add(PageContentV2(content=[{"pat": "in a list"}]))
        self.ids["blank_other"] = self._widget("blank-other", {"pat": "  "}, type_="text", props={"pat": None})
        self.db.commit()
        self.orphan_id = orphan.id
        self.expected = [
            self.label("not_airtable", " (quick_actions)"),
            self.label("was_airtable", " (mirror)"),
            f"page_content {self.orphan_id} (no component)",
            self.label("not_airtable", " (quick_actions, props)"),
        ]

    def test_every_mode_lists_them_exits_1_and_writes_none_of_them(self) -> None:
        names = ("not_airtable", "was_airtable", "nested", "blank_other")
        new = secret_box.generate_throwaway_key()
        runs = [
            ([], None), (COMMIT, None), (["--verify"], None),
            (ROTATE, keys.key_env(f"{new},{keys.TEST_KEY}")),
            (DECRYPT, keys.key_env(f"{new},{keys.TEST_KEY}")),
        ]
        before = {name: self.row_bytes(name) for name in names}
        orphan_before = [row for row in self.snapshot()["page_contents"] if row[0] == self.orphan_id]
        for argv, env in runs:
            with self.subTest(argv=argv):
                code, out = self.run_script(argv, env=env)
                self.assertEqual(code, 1, out)
                self.assertEqual(self.listed(out, OUTSIDE), self.expected)
                self.assertEqual(self.count(out, OUTSIDE), 4)
                for name in names:
                    self.assertEqual(self.row_bytes(name), before[name], name)
                self.assertEqual(
                    [row for row in self.snapshot()["page_contents"] if row[0] == self.orphan_id], orphan_before
                )

    def test_verify_is_not_clean_while_one_is_in_clear(self) -> None:
        self.run_script(COMMIT)
        code, out = self.run_script(["--verify"])
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, "Still in clear"), self.expected)

    def test_verify_reads_them_like_any_other_value(self) -> None:
        self.ids["enc_mirror"] = self._widget(
            "enc-mirror", {"pat": keys.encrypt_for_test(T_LIVE)}, type_="mirror"
        )
        self.ids["bad_mirror"] = self._widget(
            "bad-mirror", {"pat": keys.encrypt_for_test(T_LIVE, keys.OTHER_KEY)}, type_="mirror"
        )
        self.ids["number"] = self._widget("number-text", {"pat": 12345}, type_="text")
        code, out = self.run_script(["--verify"])
        self.assertEqual(code, 1)
        self.assertIn(self.label("enc_mirror", " (mirror)"), self.listed(out, "Encrypted and readable"))
        self.assertIn(
            self.label("bad_mirror", f" (mirror) (needs key {kid(keys.OTHER_KEY)})"), self.listed(out, "Unreadable")
        )
        self.assertIn(self.label("number", " (text)"), self.listed(out, "Not a string"))

    def test_a_clean_database_has_none(self) -> None:
        for name in ("not_airtable", "was_airtable"):
            component = self.db.query(ComponentV2).filter(ComponentV2.id == self.ids[name]).one()
            self.db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).delete()
            self.db.delete(component)
        self.db.query(PageContentV2).filter(PageContentV2.id == self.orphan_id).delete()
        self.db.commit()
        code, out = self.run_script([])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.count(out, OUTSIDE), 0)

    def test_a_component_type_that_is_not_a_type_name_is_not_printed(self) -> None:
        self.ids["odd"] = self._widget("odd", {"pat": T_LIVE}, type_="Not A Type " + T_FORM)
        code, out = self.run_script([])
        self.assertIn(self.label("odd", " (another type)"), self.listed(out, OUTSIDE))
        keys.assert_no_secret(self, out, self.all_secrets(), "outside labels")


# ══════════════════════════════════════════════════════════════════════
#   a write undone by a save during the run (review finding 4)
# ══════════════════════════════════════════════════════════════════════

CHANGED_AFTER = "Changed after the write (a save during the run), run again"


class RecheckTests(_Fixture):
    def _stale_save_after_commit(self, name: str, *, props: bool = False):
        """Patch the session's commit so that, right after the script's own
        commit, a save that had read the row BEFORE the run writes its old
        blob back (what the app's read, modify, write does when its UPDATE
        was waiting on the script's row lock)."""
        old_props, old_content = self.stored(name)
        component = self.db.query(ComponentV2).filter(ComponentV2.id == self.ids[name]).one()
        component_id, pc_id = component.id, component.page_content_id
        real_commit = self.db.commit
        done = []

        def _commit():
            real_commit()
            if done:
                return
            done.append(True)
            if props:
                self.db.execute(update(ComponentV2).where(ComponentV2.id == component_id).values(props=old_props))
            else:
                self.db.execute(update(PageContentV2).where(PageContentV2.id == pc_id).values(content=old_content))
            real_commit()

        return mock.patch.object(self.db, "commit", _commit)

    def test_a_clean_run_reads_every_written_row_again(self) -> None:
        code, out = self.run_script(COMMIT)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.count(out, CHANGED_AFTER), 0)
        # table, metric, props_only, stale (live + stale copy), orphan (stale copy).
        self.assertIn("Committed. Read again after the commit: 5.", out)
        self.assertIn("Run --verify again in a few minutes", out)

    def test_commit_reports_a_value_written_back_in_clear(self) -> None:
        with self._stale_save_after_commit("table"):
            code, out = self.run_script(COMMIT)
        self.assertEqual(self.stored("table")[1]["pat"], T_TABLE, "the old value is back")
        self.assertEqual(code, 1, "not reported as a success")
        self.assertEqual(self.listed(out, CHANGED_AFTER), [self.label("table")])
        self.assertIn(self.label("table"), self.listed(out, "Encrypted now"))
        self.assert_encrypted(self.stored("metric")[1]["pat"], T_METRIC)
        # Run again: done.
        code, out = self.run_script(COMMIT)
        self.assertEqual(code, 0, out)
        self.assert_encrypted(self.stored("table")[1]["pat"], T_TABLE)

    def test_a_props_only_row_and_a_stale_copy_are_checked_too(self) -> None:
        with self._stale_save_after_commit("props_only", props=True):
            code, out = self.run_script(COMMIT)
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, CHANGED_AFTER), [self.label("props_only", " (props)")])
        self.run_script(COMMIT)  # everything migrated, stale copies gone
        self.ids["stale2"] = self._widget("stale2", data(pat=T_LIVE), props={"pat": T_STALE, "min_w": 1})
        with self._stale_save_after_commit("stale2", props=True):
            code, out = self.run_script(COMMIT)
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, CHANGED_AFTER), [self.label("stale2", " (props, stale copy)")])

    def test_rotate_and_decrypt_report_it_too(self) -> None:
        self.run_script(COMMIT)
        new = secret_box.generate_throwaway_key()
        env = keys.key_env(f"{new},{keys.TEST_KEY}")
        with self._stale_save_after_commit("table"):
            code, out = self.run_script(ROTATE, env=env)
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, CHANGED_AFTER), [self.label("table")])
        self.assert_encrypted(self.stored("table")[1]["pat"], T_TABLE, key=keys.TEST_KEY)  # still the old key
        with self._stale_save_after_commit("metric"):
            code, out = self.run_script(DECRYPT, env=env)
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, CHANGED_AFTER), [self.label("metric")])

    def test_a_token_replaced_or_a_widget_deleted_after_the_write(self) -> None:
        component = self.db.query(ComponentV2).filter(ComponentV2.id == self.ids["metric"]).one()
        metric_pc = component.page_content_id
        metric_id = component.id
        real_commit = self.db.commit
        done = []

        def _commit():
            real_commit()
            if done:
                return
            done.append(True)
            self.db.execute(text("DELETE FROM components WHERE id = :i"), {"i": metric_id})
            self.db.execute(text("DELETE FROM page_contents WHERE id = :i"), {"i": metric_pc})
            real_commit()

        with mock.patch.object(self.db, "commit", _commit):
            code, out = self.run_script(COMMIT)
        self.assertEqual(code, 0, out)  # a deleted widget is not a problem
        self.assertEqual(self.count(out, CHANGED_AFTER), 0)

    def test_a_failed_re_read_says_the_writes_are_committed(self) -> None:
        boom = RuntimeError(f"connection lost {T_TABLE}")
        with mock.patch.object(script, "recheck", side_effect=boom):
            code, out = self.run_script(COMMIT)
        self.assertEqual(code, 1)
        self.assertIn("ERROR after the commit: RuntimeError. The writes below ARE committed", out)
        self.assertNotIn("nothing written", out)
        self.assert_encrypted(self.stored("table")[1]["pat"], T_TABLE)
        keys.assert_no_secret(self, out, self.all_secrets(), "recheck error output")

    def test_the_read_only_modes_do_not_re_read(self) -> None:
        with mock.patch.object(script, "recheck", side_effect=AssertionError("recheck")):
            self.assertEqual(self.run_script([])[0], 0)
            self.assertEqual(self.run_script(["--verify"])[0], 1)


# ══════════════════════════════════════════════════════════════════════
#   the host guard (review finding 5)
# ══════════════════════════════════════════════════════════════════════


class HostTests(_Fixture):
    def test_what_expect_host_accepts(self) -> None:
        neon = "ep-raspy-silence-a1b2c3"
        cases = [
            ("localhost", "localhost", True),
            ("LocalHost ", "localhost", True),
            ("ep-raspy-silence", neon, True),  # the endpoint name the operator knows
            ("ep-raspy-silence", neon + "-pooler", True),
            (neon, neon, True),
            ("EP-Raspy-Silence", neon, True),
            ("ep-raspy", neon, False),  # never a prefix
            ("raspy-silence", neon, False),
            ("ep-raspy-silence-a1", neon, False),
            ("ep-lively-tooth", neon, False),
            ("ep-raspy-silence", "ep-raspy-silence-a1b2c3-other-x", False),
            ("ep-raspy-silence", "xep-raspy-silence-a1b2c3", False),
            ("10", "10.2.3.4", False),
            ("10.2.3.4", "10.2.3.4", True),
            ("", "localhost", False),
            ("(no host)", "(no host)", False),
        ]
        for expected, host, ok in cases:
            self.assertEqual(script.host_matches(expected, host), ok, (expected, host))

    def test_a_neon_endpoint_name_lets_a_writing_mode_run(self) -> None:
        with mock.patch.object(script, "database_host", return_value="ep-raspy-silence-a1b2c3-pooler"):
            code, out = self.run_script(["--commit", "--expect-host", "ep-raspy-silence"])
            self.assertEqual(code, 0, out)
            code, out = self.run_script(["--commit", "--expect-host", "ep-lively-tooth"])
            self.assertEqual(code, 2)
            self.assertIn("--expect-host is 'ep-lively-tooth' but the database host is", out)

    def test_a_host_in_the_query_string_is_refused_in_every_mode(self) -> None:
        before = self.snapshot()
        secret_host = "ep-other-place-zz99.neon.tech"
        for key in ("host", "hostaddr", "service", "HOST"):
            bind = mock.Mock()
            bind.url.query = {key: secret_host, "sslmode": "require"}
            bind.dialect.name = "postgresql"
            for argv in ([], ["--verify"], COMMIT, DECRYPT, ROTATE):
                with mock.patch.object(self.db, "get_bind", return_value=bind), \
                        mock.patch.object(script, "scan", side_effect=AssertionError("scanned")):
                    code, out = self.run_script(argv)
                self.assertEqual(code, 2, (key, argv))
                self.assertIn(f"names its host in the query string ({key.lower()})", out)
                self.assertNotIn("other-place", out, "the parameter's value is not printed")
        self.assertEqual(self.snapshot(), before)

    def test_other_query_parameters_are_fine(self) -> None:
        bind = mock.Mock()
        bind.url.query = {"sslmode": "require", "options": "endpoint=x"}
        db = mock.Mock()
        db.get_bind.return_value = bind
        self.assertEqual(script.host_query_keys(db), [])
        bind.url.query = {}
        self.assertEqual(script.host_query_keys(db), [])

    def test_a_url_without_a_host_cannot_be_written_to(self) -> None:
        before = self.snapshot()
        with mock.patch.object(script, "database_host", return_value="(no host)"):
            for argv in (["--commit", "--expect-host", "(no host)"], ["--commit"], ["--verify", "--expect-host", "x"]):
                with mock.patch.object(script, "scan", side_effect=AssertionError("scanned")):
                    code, out = self.run_script(argv)
                self.assertEqual(code, 2, argv)
                self.assertIn("has no host to check", out)
        self.assertEqual(self.snapshot(), before)


# ══════════════════════════════════════════════════════════════════════
#   --verify --expect-first-key / --expect-clear (review finding 7)
# ══════════════════════════════════════════════════════════════════════


class ExpectTests(_Fixture):
    def test_expect_first_key_fails_while_a_value_is_on_the_old_key(self) -> None:
        old, new = keys.TEST_KEY, secret_box.generate_throwaway_key()
        self.run_script(COMMIT)  # everything on OLD
        env = keys.key_env(f"{new},{old}")
        other = f"Not on the first key ({kid(new)})"
        # Plain --verify can't tell: both keys read everything.
        self.assertEqual(self.run_script(["--verify"], env=env)[0], 0)
        code, out = self.run_script(["--verify", "--expect-first-key"], env=env)
        self.assertEqual(code, 1)
        self.assertIn(f"{other}: 5 (key {kid(old)}: 5)", out)
        self.run_script(ROTATE, env=env)
        code, out = self.run_script(["--verify", "--expect-first-key"], env=env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.count(out, other), 0)
        # One row put back on the old key (a save during the rotation).
        self.ids["back"] = self._widget("back", data(pat=keys.encrypt_for_test(T_OTHER_KEY, old)))
        code, out = self.run_script(["--verify", "--expect-first-key"], env=env)
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, other), [self.label("back")])

    def test_expect_first_key_needs_a_key(self) -> None:
        code, out = self.run_script(["--verify", "--expect-first-key"], env=keys.NO_KEY_ENV)
        self.assertEqual(code, 2)
        self.assertIn("--expect-first-key needs a configured key", out)

    def test_expect_clear_passes_only_when_nothing_is_encrypted(self) -> None:
        self.run_script(COMMIT)
        code, out = self.run_script(["--verify", "--expect-clear"])
        self.assertEqual(code, 1)
        self.assertEqual(self.count(out, "Still encrypted"), 5)
        self.run_script(DECRYPT)
        self.assertEqual(self.run_script(["--verify"])[0], 1, "plain --verify can't confirm a decrypt")
        code, out = self.run_script(["--verify", "--expect-clear"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.count(out, "In clear (expected)"), 5)
        self.assertEqual(self.count(out, "Still encrypted"), 0)
        # A token encrypted between the decrypt and the code revert.
        self.ids["late"] = self._widget("late", data(pat=keys.encrypt_for_test(T_OTHER_KEY)))
        code, out = self.run_script(["--verify", "--expect-clear"])
        self.assertEqual(code, 1)
        self.assertEqual(self.listed(out, "Still encrypted"), [self.label("late")])

    def test_expect_clear_still_fails_on_an_unreadable_value(self) -> None:
        self.ids["other_key"] = self._widget(
            "other-key", data(pat=keys.encrypt_for_test(T_OTHER_KEY, keys.OTHER_KEY))
        )
        code, out = self.run_script(["--verify", "--expect-clear"])
        self.assertEqual(code, 1)
        self.assertEqual(self.count(out, "Unreadable"), 1)

    def test_the_documented_usage_keeps_the_exit_code(self) -> None:
        doc = script.__doc__
        self.assertIn("set -o pipefail", doc)
        self.assertLess(doc.index("set -o pipefail"), doc.index("| sed -E"))


# ══════════════════════════════════════════════════════════════════════
#   leaks
# ══════════════════════════════════════════════════════════════════════


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


class LeakTests(_Fixture):
    def test_no_mode_prints_or_logs_a_secret(self) -> None:
        new = secret_box.generate_throwaway_key()
        self._widget("other-key", data(pat=keys.encrypt_for_test(T_OTHER_KEY, keys.OTHER_KEY)))
        self._widget("number", data(pat=12345))
        # Values outside an Airtable widget: clear, encrypted, unreadable, and
        # a component type made of a token (free text from a canvas save).
        self._add_not_airtable()
        self._widget("mirror-enc", {"pat": keys.encrypt_for_test(T_OTHER_WIDGET)}, type_="mirror")
        self._widget("mirror-bad", {"pat": keys.encrypt_for_test(T_OTHER_KEY, keys.OTHER_KEY)}, type_="mirror")
        self._widget("typed", {"pat": T_OTHER_WIDGET}, type_=T_FORM)
        self.db.add(PageContentV2(content={"pat": T_ORPHAN}))
        self.db.commit()
        capture = _Capture()
        app_logger = logging.getLogger("app")
        root = logging.getLogger()
        old_level = app_logger.level
        app_logger.setLevel(logging.DEBUG)
        app_logger.addHandler(capture)
        root.addHandler(capture)
        self.addCleanup(root.removeHandler, capture)
        self.addCleanup(app_logger.removeHandler, capture)
        self.addCleanup(app_logger.setLevel, old_level)
        outputs = []
        seen_values: list[str] = []
        runs = [
            ([], None), ([], keys.NO_KEY_ENV), (["--verify"], None), (COMMIT, None),
            (["--verify"], None), (ROTATE, keys.key_env(f"{new},{keys.TEST_KEY}")),
            (DECRYPT, keys.key_env(f"{new},{keys.TEST_KEY}")), (COMMIT, None),
            (["--verify", "--expect-first-key"], keys.key_env(f"{new},{keys.TEST_KEY}")),
            (["--verify", "--expect-clear"], None),
        ]
        for argv, env in runs:
            code, out = self.run_script(argv, env=env)
            outputs.append(out + self.last_stderr)
            seen_values += self.all_secrets(new)
        text_out = "\n".join(outputs)
        secrets = sorted(set(seen_values))
        keys.assert_no_secret(self, text_out, secrets, "script output")
        keys.assert_no_secret(self, "\n".join(capture.records), secrets, "log records")
        for hint in HINTS:
            self.assertFalse(hint in text_out, "a token hint was printed")
        self.assertFalse("enc:v1:" in text_out, "a ciphertext was printed")


if __name__ == "__main__":
    unittest.main()
