"""
Encrypt the Airtable widget tokens already stored in clear (plan
plan_airtable_pat_encryption_2026-12-08.md, section 4.5, P3).

Scans every Table, Metric and Chart widget (`AIRTABLE_LIKE_WIDGET_TYPES`):
`page_content.content["pat"]`, and `components.props["pat"]` on EVERY such
row. Which copy is live follows `_raw_component_data`: the app reads
`page_content` when `page_content_id` is set (a `pat` left in `props` on such
a row is a STALE copy the app never reads), and `props` only on a row without
`page_content_id` (a PROPS-ONLY row). Out of scope: the Form widget's
`form_details.pat` (D3) and `settings.AIRTABLE_API_KEY`.

Never prints a token, a hint, a ciphertext or a key. Key ids (`kid`, the
first 8 hex of sha256 of a key, D9) and component ids are printed.

Modes
-----

    (default)               dry run, writes nothing. Encrypts and decrypts
                            every clear token in memory (round trip). With no
                            key configured it uses a throwaway key made in
                            this process (never printed).
    --commit                encrypts every clear live value in place with the
                            FIRST configured key; deletes stale props copies.
                            patUpdatedAt and every other field untouched.
                            Already encrypted values are skipped (idempotent).
    --verify                reads every value with the configured keys and
                            reports unreadable values and values still in
                            clear, per key id. Writes nothing.
    --decrypt --commit      the reverse, for a rollback to pre-encryption code.
    --rotate --commit       re-encrypts with the first key every value whose
                            key id is not the first key's.
    --expect-host TOKEN     required by every writing mode: the first label of
                            the target DB host (e.g. `ep-raspy-silence`, or
                            `localhost` for the Docker DB). A mismatch stops
                            the run before any write.

Owner rules (P3, 2026-12-09):
* A row changed between the script's read and its write (a config save
  mid-run) is skipped, the rest of the run is committed, and the row is
  listed as "changed during the run, run again" (exit 1). Writes are
  compare-and-swap (`UPDATE ... WHERE content = <as read>`, like
  `airtable_field_id_sync._conditional_write`), page_content first, then
  props; a miss on the props write after the page_content write leaves the
  stale copy for the next run.
* An unreadable value (no / wrong key, corrupt, malformed) is never touched,
  nor anything else on its row; it is listed with the key id it needs
  (exit 1). Same in --decrypt and --rotate.
* A non-string `pat` is its own category, never touched (exit 1).
* A whitespace-only `pat` is blank and never touched. A token with
  surrounding spaces is encrypted exactly as stored.
* A `pat` in `props` on a row with `page_content_id` is stale whether or not
  `page_content` holds one (the app never reads it): only --commit deletes it.

Exit codes: 0 nothing wrong; 1 something needs a look (unreadable or
non-string values, round-trip failures, rows changed during the run, an
error (rolled back); for --verify also any value still in clear); 2 refused
(bad arguments, settings that don't load, wrong dialect, --expect-host
missing or not matching, no key for a writing mode).

One transaction per run. The dry run and --verify end in a rollback (on
Postgres the transaction is also made READ ONLY first). Writes go straight to
`page_contents` / `components`, never through the service save paths, so
they queue no Agent re-index (the index snapshot never holds the token).

Order (plan section 6): on migration day, CODE then KEY then DATA. The P2
code must be live on every instance before the key is set on Render, and
the key before `--commit`. A code rollback once a DB holds `enc:v1:` values
needs `--decrypt --commit` on that DB FIRST, then the revert. Rotation: put
the new key first in AIRTABLE_PAT_ENCRYPTION_KEYS, keep the old one,
`--rotate --commit`, `--verify` (no value left on the old key id), then
remove the old key.

Usage, from renphil-hub-backend/, against DATABASE_URL_V2 (check the host
first, CLAUDE.md), output always piped through the masking filter (rule 1):

    MASK='s#postgres(ql)?(\\+[a-z0-9]+)?://[^[:space:]"'"'"']*#<REDACTED_URL>#g; s#npg_[A-Za-z0-9]+#<REDACTED>#g'
    PYTHONPATH=. .venv/Scripts/python.exe scripts/migrate_encrypt_airtable_pats.py 2>&1 | sed -E "$MASK"
    PYTHONPATH=. .venv/Scripts/python.exe scripts/migrate_encrypt_airtable_pats.py --commit --expect-host localhost 2>&1 | sed -E "$MASK"
    PYTHONPATH=. .venv/Scripts/python.exe scripts/migrate_encrypt_airtable_pats.py --verify 2>&1 | sed -E "$MASK"
"""
from __future__ import annotations

import argparse
import copy
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, TextIO

from sqlalchemy import update

from app.config import get_settings
from app.db_v2.models.tab import TabV2  # noqa: F401  (FK resolution)
from app.db_v2.models.gridstack import GridstackV2  # noqa: F401
from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2
from app.helpers import secret_box
from app.services.gridstack_service import AIRTABLE_LIKE_WIDGET_TYPES

EXIT_OK = 0
EXIT_LOOK = 1
EXIT_REFUSED = 2

# Value classes.
BLANK = "blank"
CLEAR = "clear"
ENCRYPTED = "encrypted"
UNREADABLE = "unreadable"
NOT_STRING = "not_string"

PAGE_CONTENT = "page_content"
PROPS = "props"

MODE_DRY_RUN = "dry run (writes nothing)"
MODE_COMMIT = "COMMIT: encrypt clear values (writes)"
MODE_VERIFY = "verify (writes nothing)"
MODE_DECRYPT = "DECRYPT --commit: back to clear values (writes)"
MODE_ROTATE = "ROTATE --commit: re-encrypt with the first key (writes)"
WRITING_MODES = (MODE_COMMIT, MODE_DECRYPT, MODE_ROTATE)


def _session() -> Any:
    from app.db_v2.database import SessionLocalV2

    return SessionLocalV2()


def database_host(db: Any) -> str:
    """The first label of the target DB host (`ep-raspy-silence`,
    `localhost`), never the URL."""
    host = db.get_bind().url.host or ""
    return host.split(".")[0] or "(no host)"


def _read_only(db: Any) -> None:
    from sqlalchemy import text

    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION READ ONLY"))


# ── arguments ───────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_encrypt_airtable_pats.py",
        description="Encrypt (or verify, decrypt, rotate) the Airtable widget tokens in the database. "
        "Default: dry run.",
    )
    parser.add_argument("--commit", action="store_true", help="write (encrypt clear values)")
    parser.add_argument("--verify", action="store_true", help="report unreadable and clear values; writes nothing")
    parser.add_argument("--decrypt", action="store_true", help="with --commit: decrypt every value (rollback)")
    parser.add_argument("--rotate", action="store_true", help="with --commit: re-encrypt with the first key")
    parser.add_argument(
        "--expect-host",
        metavar="HOST_TOKEN",
        default=None,
        help="first label of the target DB host (e.g. ep-raspy-silence, localhost); required to write",
    )
    return parser


def parse_args(argv: list[str] | None) -> tuple[argparse.Namespace, str]:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verify and (args.commit or args.decrypt or args.rotate):
        parser.error("--verify writes nothing: it can't be combined with --commit, --decrypt or --rotate.")
    if args.decrypt and args.rotate:
        parser.error("--decrypt and --rotate are separate runs: pick one.")
    if (args.decrypt or args.rotate) and not args.commit:
        parser.error(
            "--decrypt and --rotate write: add --commit. (The default run, with no "
            "option, is the encryption dry run.)"
        )
    if args.verify:
        mode = MODE_VERIFY
    elif args.decrypt:
        mode = MODE_DECRYPT
    elif args.rotate:
        mode = MODE_ROTATE
    elif args.commit:
        mode = MODE_COMMIT
    else:
        mode = MODE_DRY_RUN
    return args, mode


# ── reading ─────────────────────────────────────────────────────────────────


@dataclass
class Row:
    component_id: int
    # Where the app reads the token: PAGE_CONTENT, PROPS (props-only row), or
    # None (page_content_id set but no readable page_content dict).
    live_where: str | None
    live_value: Any
    page_content_id: int | None
    content: dict[str, Any] | None  # page_content.content as read
    props: dict[str, Any] | None  # components.props as read
    stale: bool  # props holds a non-blank pat the app never reads


@dataclass(frozen=True)
class Read:
    cls: str
    kid: str | None = None
    clear: str | None = None


def _non_blank(value: Any) -> bool:
    if value is None:
        return False
    return not (isinstance(value, str) and not value.strip())


def classify(value: Any, keys: list[str]) -> Read:
    """One stored value, read with explicit keys and clear values allowed
    (the script must see clear values whatever the flag says). No log."""
    if value is None:
        return Read(BLANK)
    if not isinstance(value, str):
        return Read(NOT_STRING)
    read = secret_box.read_with_keys(value, keys, allow_clear=True)
    if read.status == secret_box.ABSENT:
        return Read(BLANK)
    kid = secret_box.stored_key_id(value)
    if read.status == secret_box.UNREADABLE:
        return Read(UNREADABLE, kid)
    if secret_box.is_encrypted(value):
        return Read(ENCRYPTED, kid, read.value)
    return Read(CLEAR, None, read.value)


def scan(db: Any) -> tuple[list[Row], int]:
    """Every Airtable widget, oldest first: `(rows, widget count)`."""
    rows: list[Row] = []
    components = (
        db.query(ComponentV2)
        .filter(ComponentV2.type.in_(AIRTABLE_LIKE_WIDGET_TYPES))
        .order_by(ComponentV2.id.asc())
        .all()
    )
    for component in components:
        props = copy.deepcopy(component.props) if isinstance(component.props, dict) else None
        if component.page_content_id is not None:
            page_content = (
                db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first()
            )
            stored = page_content.content if page_content is not None else None
            content = copy.deepcopy(stored) if isinstance(stored, dict) else None
            rows.append(Row(
                component_id=component.id,
                live_where=PAGE_CONTENT if content is not None else None,
                live_value=content.get("pat") if content is not None else None,
                page_content_id=component.page_content_id,
                content=content,
                props=props,
                stale=props is not None and _non_blank(props.get("pat")),
            ))
        else:
            rows.append(Row(
                component_id=component.id,
                live_where=PROPS,
                live_value=props.get("pat") if props is not None else None,
                page_content_id=None,
                content=None,
                props=props,
                stale=False,
            ))
    return rows, len(components)


# ── writing (compare-and-swap) ──────────────────────────────────────────────


def _cas_page_content(db: Any, page_content_id: int, as_read: dict, new: dict) -> bool:
    """`UPDATE page_contents ... WHERE content = <as read>`: True when it
    applied (same as `airtable_field_id_sync._conditional_write`; JSONB
    equality on Postgres)."""
    result = db.execute(
        update(PageContentV2)
        .where(PageContentV2.id == page_content_id)
        .where(PageContentV2.content == as_read)
        .values(content=new)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def _cas_props(db: Any, component_id: int, as_read: dict, new: dict) -> bool:
    """The same for `components.props`."""
    result = db.execute(
        update(ComponentV2)
        .where(ComponentV2.id == component_id)
        .where(ComponentV2.props == as_read)
        .values(props=new)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


_KEEP = object()


def write_row(db: Any, row: Row, new_live: Any = _KEEP, *, delete_stale: bool = False) -> bool:
    """Write one row's change: False when the row changed since it was read
    (nothing more is written for it). Only `pat` is replaced or removed."""
    if new_live is not _KEEP:
        if row.live_where == PAGE_CONTENT:
            new = copy.deepcopy(row.content)
            new["pat"] = new_live
            if not _cas_page_content(db, row.page_content_id, row.content, new):
                return False
            row.content = new
        elif row.live_where == PROPS:
            new = copy.deepcopy(row.props)
            new["pat"] = new_live
            if not _cas_props(db, row.component_id, row.props, new):
                return False
            row.props = new
        else:  # pragma: no cover - callers only pass rows with a live value
            raise RuntimeError("no live value to write")
    if delete_stale:
        new = copy.deepcopy(row.props)
        new.pop("pat", None)
        if not _cas_props(db, row.component_id, row.props, new):
            return False
        row.props = new
    return True


def round_trip(clear: str, keys: list[str]) -> str | None:
    """The `enc:v1:` value of `clear` with the first key, once it decrypts
    back to exactly `clear`; None when it does not."""
    try:
        stored = secret_box.encrypt_with_keys(clear, keys)
        if secret_box.stored_key_id(stored) != secret_box.key_id(keys[0]):
            return None
        if secret_box.decrypt_with_keys(stored, keys) != clear:
            return None
    except (ValueError, secret_box.SecretUnreadable):
        return None
    return stored


# ── report ──────────────────────────────────────────────────────────────────


class Report:
    """Ordered categories of component labels, plus key id counts."""

    def __init__(self) -> None:
        self.items: dict[str, list[str]] = {}
        self.kids: dict[str, Counter] = {}
        self.look: set[str] = set()  # categories that make the exit code 1

    def category(self, name: str, *, look: bool = False, kids: bool = False) -> None:
        self.items.setdefault(name, [])
        if look:
            self.look.add(name)
        if kids:
            self.kids.setdefault(name, Counter())

    def add(self, name: str, label: str, kid: str | None = None) -> None:
        self.items[name].append(label)
        if name in self.kids:
            self.kids[name][f"key {kid}" if kid else "no key id"] += 1

    def needs_a_look(self) -> bool:
        return any(self.items[name] for name in self.look)

    def print(self, out: TextIO, widgets: int) -> None:
        print(f"Airtable widgets: {widgets}", file=out)
        for name, labels in self.items.items():
            line = f"{name}: {len(labels)}"
            if self.kids.get(name):
                line += " (" + ", ".join(f"{k}: {n}" for k, n in sorted(self.kids[name].items())) + ")"
            print(line, file=out)
        for name, labels in self.items.items():
            if labels:
                print(f"\n{name}:", file=out)
                for label in labels:
                    print(f"  {label}", file=out)


def _label(row: Row, where: str | None = None, kid: str | None = None, *, kid_note: bool = False) -> str:
    label = f"component {row.component_id}"
    if (where or row.live_where) == PROPS:
        label += " (props)" if row.live_where == PROPS else " (props, stale copy)"
    if kid_note:
        label += f" (needs key {kid})" if kid else " (no key id)"
    return label


# ── modes ───────────────────────────────────────────────────────────────────

ALREADY = "Already encrypted"
TO_ENCRYPT = "Clear, to encrypt"
ENCRYPTED_NOW = "Encrypted now"
BLANKS = "Blank (no token)"
UNREADABLES = "Unreadable (not touched)"
NOT_STRINGS = "Not a string (not touched)"
PROPS_ONLY = "Props-only rows"
STALE = "Stale props copies"
STALE_DELETED = "Stale props copies deleted"
ROUND_TRIP = "Round-trip failures (not written)"
CHANGED = "Changed during the run, run again"


def _encrypt_mode(db: Any, rows: list[Row], keys: list[str], *, commit: bool) -> Report:
    """The dry run (`commit` False, `keys` may be a throwaway key) and --commit."""
    report = Report()
    report.category(ALREADY, kids=True)
    report.category(ENCRYPTED_NOW if commit else TO_ENCRYPT)
    report.category(BLANKS)
    report.category(UNREADABLES, look=True, kids=True)
    report.category(NOT_STRINGS, look=True)
    report.category(PROPS_ONLY)
    report.category(STALE_DELETED if commit else STALE)
    report.category(ROUND_TRIP, look=True)
    if commit:
        report.category(CHANGED, look=True)

    for row in rows:
        read = classify(row.live_value, keys)
        if row.live_where == PROPS and read.cls != BLANK:
            report.add(PROPS_ONLY, _label(row))
        if read.cls == UNREADABLE:
            report.add(UNREADABLES, _label(row, kid=read.kid, kid_note=True), read.kid)
            continue  # nothing on this row is touched
        if read.cls == NOT_STRING:
            report.add(NOT_STRINGS, _label(row))
            continue
        new_live: Any = _KEEP
        if read.cls == ENCRYPTED:
            report.add(ALREADY, _label(row), read.kid)
        elif read.cls == BLANK:
            report.add(BLANKS, _label(row))
        else:  # CLEAR: encrypt exactly the stored string
            stored = round_trip(row.live_value, keys)
            if stored is None:
                report.add(ROUND_TRIP, _label(row))
            else:
                new_live = stored
        if not commit:
            if new_live is not _KEEP:
                report.add(TO_ENCRYPT, _label(row))
            if row.stale:
                report.add(STALE, _label(row, PROPS))
            continue
        if new_live is _KEEP and not row.stale:
            continue
        if not write_row(db, row, new_live, delete_stale=row.stale):
            report.add(CHANGED, _label(row))
            continue
        if new_live is not _KEEP:
            report.add(ENCRYPTED_NOW, _label(row))
        if row.stale:
            report.add(STALE_DELETED, _label(row, PROPS))
    return report


def _verify_mode(rows: list[Row], keys: list[str]) -> Report:
    report = Report()
    readable = "Encrypted and readable"
    in_clear = "Still in clear"
    report.category(readable, kids=True)
    report.category(in_clear, look=True)
    report.category("Unreadable", look=True, kids=True)
    report.category("Not a string", look=True)
    report.category(BLANKS)
    report.category(STALE)
    for row in rows:
        slots = [(row.live_where, row.live_value)]
        if row.stale:
            slots.append((PROPS, row.props.get("pat")))
            report.add(STALE, _label(row, PROPS))
        for where, value in slots:
            read = classify(value, keys)
            label = _label(row, where)
            if read.cls == ENCRYPTED:
                report.add(readable, label, read.kid)
            elif read.cls == CLEAR:
                report.add(in_clear, label)
            elif read.cls == UNREADABLE:
                report.add("Unreadable", _label(row, where, read.kid, kid_note=True), read.kid)
            elif read.cls == NOT_STRING:
                report.add("Not a string", label)
            else:
                report.add(BLANKS, label)
    return report


def _decrypt_or_rotate_mode(db: Any, rows: list[Row], keys: list[str], *, rotate: bool) -> Report:
    """--decrypt --commit and --rotate --commit: the live value only; stale
    props copies are counted, never changed (owner, P3)."""
    first = secret_box.key_id(keys[0])
    done = f"Re-encrypted to key {first}" if rotate else "Decrypted"
    skipped = f"Already on key {first}" if rotate else None
    report = Report()
    report.category(done)
    if rotate:
        report.category(skipped)
        report.category("In clear (not rotated; --commit encrypts them)")
    else:
        report.category("Already in clear")
    report.category(BLANKS)
    report.category(UNREADABLES, look=True, kids=True)
    report.category(NOT_STRINGS, look=True)
    report.category(STALE + " (not changed)")
    report.category(ROUND_TRIP, look=True)
    report.category(CHANGED, look=True)

    for row in rows:
        if row.stale:
            report.add(STALE + " (not changed)", _label(row, PROPS))
        read = classify(row.live_value, keys)
        if read.cls == UNREADABLE:
            report.add(UNREADABLES, _label(row, kid=read.kid, kid_note=True), read.kid)
            continue
        if read.cls == NOT_STRING:
            report.add(NOT_STRINGS, _label(row))
            continue
        if read.cls == BLANK:
            report.add(BLANKS, _label(row))
            continue
        if read.cls == CLEAR:
            report.add("In clear (not rotated; --commit encrypts them)" if rotate else "Already in clear", _label(row))
            continue
        # ENCRYPTED
        if rotate:
            if read.kid == first:
                report.add(skipped, _label(row))
                continue
            new_live = round_trip(read.clear, keys)
            if new_live is None:
                report.add(ROUND_TRIP, _label(row))
                continue
        else:
            new_live = read.clear
        if not write_row(db, row, new_live):
            report.add(CHANGED, _label(row))
            continue
        report.add(done, _label(row))
    return report


# ── main ────────────────────────────────────────────────────────────────────


def _refuse(out: TextIO, message: str) -> int:
    print(f"REFUSED: {message}", file=out)
    return EXIT_REFUSED


def run(db: Any, args: argparse.Namespace, mode: str, keys: list[str], out: TextIO, *, check_dialect: bool) -> int:
    host = database_host(db)
    print("Airtable token encryption (scripts/migrate_encrypt_airtable_pats.py)", file=out)
    print(f"Database host: {host}", file=out)
    print(f"Mode: {mode}", file=out)
    if keys:
        print(f"Keys: {len(keys)} configured, the first (key {secret_box.key_id(keys[0])}) encrypts", file=out)
    else:
        print("Keys: none configured (AIRTABLE_PAT_ENCRYPTION_KEYS)", file=out)
    print("", file=out)

    dialect = db.get_bind().dialect.name
    if check_dialect and dialect != "postgresql":
        return _refuse(out, f"the database dialect is {dialect!r}, not 'postgresql'.")
    writing = mode in WRITING_MODES
    if args.expect_host is not None and args.expect_host != host:
        return _refuse(
            out, f"--expect-host is {args.expect_host!r} but the database host is {host!r}. Nothing written."
        )
    if writing and args.expect_host is None:
        return _refuse(out, f"a writing mode needs --expect-host (this database: --expect-host {host}). Nothing written.")
    if writing and not keys:
        return _refuse(out, "no key configured (AIRTABLE_PAT_ENCRYPTION_KEYS). Nothing written.")

    try:
        if not writing:
            _read_only(db)
        rows, widgets = scan(db)
        if mode == MODE_VERIFY:
            report = _verify_mode(rows, keys)
        elif mode == MODE_DECRYPT:
            report = _decrypt_or_rotate_mode(db, rows, keys, rotate=False)
        elif mode == MODE_ROTATE:
            report = _decrypt_or_rotate_mode(db, rows, keys, rotate=True)
        else:
            commit = mode == MODE_COMMIT
            if not commit and not keys:
                print("Dry run round trip: a throwaway key made for this run (not printed).\n", file=out)
            encrypt_keys = keys or [secret_box.generate_throwaway_key()]
            report = _encrypt_mode(db, rows, encrypt_keys if not commit else keys, commit=commit)
        if writing:
            db.commit()
        else:
            db.rollback()
    except Exception as exc:  # noqa: BLE001 - the class only: a message can hold a value or a URL
        try:
            db.rollback()
        except Exception:  # noqa: BLE001 - a dead connection: nothing was committed either way
            pass
        print(f"ERROR: {type(exc).__name__}. Rolled back, nothing written.", file=out)
        return EXIT_LOOK

    report.print(out, widgets)
    print("", file=out)
    print("Committed." if writing else "Nothing written.", file=out)
    return EXIT_LOOK if report.needs_a_look() else EXIT_OK


def main(argv: list[str] | None = None, out: TextIO | None = None, db: Any = None) -> int:
    out = out if out is not None else sys.stdout
    try:
        args, mode = parse_args(argv)
    except SystemExit as exc:  # argparse: usage errors are 2, --help is 0
        return exc.code if isinstance(exc.code, int) else EXIT_REFUSED
    try:
        # Once for the run (`get_settings()` is not cached), never per row.
        keys = list(get_settings().airtable_pat_encryption_keys)
    except Exception as exc:  # noqa: BLE001 - Settings hides its input; the class is enough
        return _refuse(out, f"the settings could not be loaded ({type(exc).__name__}).")
    own_session = db is None
    db = _session() if own_session else db
    try:
        return run(db, args, mode, keys, out, check_dialect=own_session)
    finally:
        if own_session:
            db.close()


if __name__ == "__main__":
    sys.exit(main())
