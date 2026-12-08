"""
Shared by the two field ID scripts (plan_airtable_field_ids_2026-11-26.md
§4.6, FI-5; plan_airtable_field_ids_gap_fixes_2026-12-04.md §4, GF-2):
`airtable_field_ids_convert.py` and `airtable_field_ids_to_names.py`. Not a
script itself.

What they share:

* the header printed BEFORE anything else (owner, 2026-12-02): the database
  host (never the connection string, a password or a token), the value of
  AIRTABLE_FIELD_ID_CONVERSION this environment file gives, and the value
  the operator says the DEPLOYED backend has (`--server-flag`, GF-2 G2.2:
  the script can't see the deployed backend, so --apply needs the operator
  to look it up and say it);
* the list of Airtable widgets (Table, Metric, Chart), with each one's raw
  stored data, read through the same reader the bundle uses (legacy
  widgets whose data is still in `props` included and marked);
* the live field list reads (`ListReads`): one schema read per base and
  token per run, with each widget's OWN token. A dry run writes nothing to
  the shared cache either (G2.7);
* the per-widget failure rule (G2.3): a widget that raises is rolled back,
  reported `failed` with the exception's CLASS only (its message can hold a
  token or a connection detail), and the run goes on; it stops early only
  after `CONNECTION_FAILURE_LIMIT` connection errors in a row;
* the report helpers (ASCII only: the Windows console mangles anything
  else).
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, TextIO

from app.config import get_settings
from app.db_v2.models.tab import TabV2  # noqa: F401  (FK resolution)
from app.db_v2.models.gridstack import GridstackV2  # noqa: F401
from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2  # noqa: F401
from app.helpers import secret_box
from app.helpers.airtable_field_ids import FieldList
from app.services.gridstack_service import (
    AIRTABLE_LIKE_WIDGET_TYPES,
    _raw_component_data,
    airtable_tables_in_use,
)

FLAG = "AIRTABLE_FIELD_ID_CONVERSION"
FAILED = "failed"

# G2.3: stop the run after this many connection errors in a row (the
# database is gone; every next widget would fail the same way).
CONNECTION_FAILURE_LIMIT = 3


def database_host() -> str:
    """The host's first label only (e.g. `ep-raspy-silence-...`), like the
    migration scripts print it. Imported lazily so tests can run the
    scripts' logic without the app's database engine."""
    from app.db_v2.database import engine_v2

    return (engine_v2.url.host or "").split(".")[0] or "(no host)"


def conversion_flag() -> bool:
    """The flag in THIS environment (the local `.env`), not the deployed
    backend's: see `--server-flag`."""
    return bool(get_settings().AIRTABLE_FIELD_ID_CONVERSION)


def read_only(db: Any) -> None:
    """A dry run's session: on Postgres the transaction is made read-only
    before the first query, so a dry run can't write even by mistake. It
    lasts one transaction: call it again after a rollback."""
    from sqlalchemy import text

    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION READ ONLY"))


def _on_off(value: bool | None) -> str:
    if value is None:
        return "not given"
    return "on" if value else "off"


def print_header(
    out: TextIO,
    title: str,
    *,
    host: str,
    flag: bool,
    apply: bool,
    server_flag: bool | None = None,
) -> None:
    print(title, file=out)
    print(f"Database host: {host}", file=out)
    print(f"Flag in THIS environment file ({FLAG}): {_on_off(flag)}", file=out)
    print(
        f"Flag you say the deployed backend has (--server-flag): {_on_off(server_flag)}",
        file=out,
    )
    print(f"Mode: {'APPLY (writes)' if apply else 'dry run (writes nothing)'}", file=out)
    print("", file=out)


# ── --server-flag (GF-2 G2.2, owner D4 2026-12-04) ─────────────────────────


def add_common_arguments(parser: argparse.ArgumentParser, *, apply_help: str) -> None:
    parser.add_argument("--apply", action="store_true", help=apply_help)
    parser.add_argument("--link", default=None, help="only this widget")
    parser.add_argument(
        "--server-flag",
        choices=("on", "off"),
        default=None,
        help=(
            f"the {FLAG} value the DEPLOYED backend has (look it up on Render, the "
            "service's Environment tab). Required with --apply."
        ),
    )


def parse_server_flag(value: str | None) -> bool | None:
    return None if value is None else value == "on"


def refuse_apply(
    out: TextIO, *, local_flag: bool, server_flag: bool | None, needed: bool
) -> bool:
    """--apply's flag checks: True (and the reason printed) when it must
    refuse. `needed` is the value the script needs (convert: on, reverse:
    off). The script can't see the deployed backend: `--server-flag` is the
    operator's statement of what it has, and it must match both."""
    if local_flag != needed:
        if needed:
            print(
                f"{FLAG} is off. Turn it on first (no field ID may be saved while it is off).",
                file=out,
            )
        else:
            print(f"{FLAG} is on. Turn it off first.", file=out)
        return True
    if server_flag is None:
        print(
            f"--apply needs --server-flag on|off: look up {FLAG} on the deployed backend "
            "(Render, the service's Environment tab) and pass what it says.",
            file=out,
        )
        return True
    if server_flag != local_flag:
        print(
            f"--server-flag says the deployed backend has {FLAG} {_on_off(server_flag)}, "
            f"but this environment file has it {_on_off(local_flag)}. Both must be "
            f"{_on_off(needed)}: change the deployed backend first, or check the value again.",
            file=out,
        )
        return True
    return False


# ── the widgets ─────────────────────────────────────────────────────────────


@dataclass
class Widget:
    id: int
    link: str
    type: str
    # No `page_content_id`: the data is still in `props`. `sync_field_ids`
    # can't write these (outcome `failed`); the scripts report them.
    legacy: bool
    # The stored data as read, secrets included: never printed. Its `pat`
    # may be ciphertext (plan_airtable_pat_encryption_2026-12-08.md): use
    # `token`, never `content["pat"]`, for the token.
    content: dict[str, Any]
    # The token in clear (decrypted by `load_widgets`), "" when none is
    # stored or it can't be read. Never printed.
    token: str = ""
    # A token is stored but can't be read (another environment's key, no
    # key, corrupt): reported instead of "no token saved".
    token_unreadable: bool = False


def load_widgets(db: Any, link: str | None = None) -> list[Widget]:
    """Every Airtable widget (or only `link`), oldest first, with its token
    decrypted. The keys are resolved ONCE for the run (`get_settings()` is
    not cached), not per row; nothing is logged per row."""
    settings = get_settings()
    keys = settings.airtable_pat_encryption_keys
    allow_clear = settings.AIRTABLE_PAT_ALLOW_CLEAR
    query = db.query(ComponentV2).filter(ComponentV2.type.in_(AIRTABLE_LIKE_WIDGET_TYPES))
    if link is not None:
        query = query.filter(ComponentV2.link == link.strip())
    out: list[Widget] = []
    for component in query.order_by(ComponentV2.id.asc()).all():
        raw = _raw_component_data(db, component)
        content = dict(raw) if isinstance(raw, dict) else {}
        read = secret_box.read_with_keys(content.get("pat"), keys, allow_clear=allow_clear)
        out.append(
            Widget(
                id=component.id,
                link=component.link or "",
                type=component.type,
                legacy=component.page_content_id is None,
                content=content,
                token=read.value.strip() if read.value else "",
                token_unreadable=read.status == secret_box.UNREADABLE,
            )
        )
    return out


# ── live field list reads (shared by both scripts) ─────────────────────────


def _pause_seconds() -> float:
    from app.services.airtable_service import AirtableService

    return float(AirtableService._WALK_THROTTLE_SECONDS)


class ListReads:
    """The field lists of this run: one schema read per base and token
    (`refresh_field_list` with `also_cache` / `also_lists`, the tables of
    the base that any Airtable widget uses), kept in memory, so it works
    with the local cache off too. A pause before every read but the first.

    Token rule (plan §4.2): each widget's list is read with its OWN token;
    a list read with another token is never handed to it.

    `write_cache` False (a dry run, G2.7): the read writes nothing to the
    shared cache, no list entry and no failure marker."""

    def __init__(self, db: Any, service: Any, sleep: Any, *, write_cache: bool) -> None:
        self._db = db
        self._service = service
        self._sleep = sleep
        self._write_cache = write_cache
        self._reads: dict[tuple[str, str], tuple[str, dict[str, FieldList]]] = {}
        self._used: dict[str, set[str]] = {}
        self.calls = 0

    async def get(self, base_id: str, table_id: str, token: str) -> tuple[FieldList | None, str]:
        key = (base_id, token)
        if key not in self._reads:
            if base_id not in self._used:
                self._used[base_id] = airtable_tables_in_use(self._db, base_id)
            if self.calls:
                await self._sleep(_pause_seconds())
            self.calls += 1
            lists: dict[str, FieldList] = {}
            field_list, status = await self._service.refresh_field_list(
                base_id=base_id,
                table_id=table_id,
                api_key=token,
                also_cache=sorted(self._used[base_id] - {table_id}),
                also_lists=lists,
                write_cache=self._write_cache,
            )
            if field_list is not None:
                lists[table_id] = field_list
            self._reads[key] = (status, lists)
        status, lists = self._reads[key]
        if table_id in lists:
            return lists[table_id], "ok"
        # Refused or failed for the whole base, or this table was not in
        # the base's schema.
        return None, status if status != "ok" else FAILED


# ── per-widget failures (G2.3) ──────────────────────────────────────────────


def is_connection_error(exc: BaseException) -> bool:
    """A lost or refused database connection (as opposed to one bad row)."""
    from sqlalchemy import exc as sa_exc

    if isinstance(exc, sa_exc.DBAPIError) and getattr(exc, "connection_invalidated", False):
        return True
    return isinstance(
        exc,
        (
            sa_exc.OperationalError,
            sa_exc.InterfaceError,
            sa_exc.DisconnectionError,
            ConnectionError,
        ),
    )


def error_line(exc: BaseException, *, run: bool = False) -> str:
    """The one line printed for a widget that raised (or, `run`, for the
    run itself): the exception CLASS and a fixed text. Never its message or
    a traceback: a database error can quote the row (token included) and a
    connection error the host."""
    if run:
        return f"Error: {type(exc).__name__}; the run stopped (details not printed)."
    return (
        f"  error: {type(exc).__name__} while processing this widget; rolled back, "
        "nothing written for it (details not printed)"
    )


def rollback_quietly(db: Any) -> None:
    try:
        db.rollback()
    except Exception:  # a dead connection: nothing left to undo
        pass


class FailureStreak:
    """Counts connection errors in a row; `record` says when to stop."""

    def __init__(self, limit: int = CONNECTION_FAILURE_LIMIT) -> None:
        self.limit = limit
        self.count = 0
        self.stopped = False

    def record(self, exc: BaseException | None) -> bool:
        if exc is not None and is_connection_error(exc):
            self.count += 1
        else:
            self.count = 0
        self.stopped = self.count >= self.limit
        return self.stopped

    def stop_line(self) -> str:
        return (
            f"Stopped early: {self.limit} database connection errors in a row. "
            "The widgets after this point were not processed; run again once the "
            "database is reachable."
        )


# ── report ──────────────────────────────────────────────────────────────────


def widget_line(outcome: str, widget: Widget) -> str:
    return f"[{outcome}] link={widget.link or '-'} id={widget.id} type={widget.type}"


def print_summary(out: TextIO, counts: Counter, notes: list[tuple[str, int]]) -> None:
    print("", file=out)
    print("Summary:", file=out)
    if not counts:
        print("  no widgets", file=out)
    for outcome, count in sorted(counts.items()):
        print(f"  {outcome}: {count}", file=out)
    for label, count in notes:
        print(f"  {label}: {count}", file=out)


def quote(value: Any) -> str:
    """A field name for the report, ASCII only (non-ASCII escaped)."""
    return repr(str(value)).encode("ascii", "backslashreplace").decode("ascii")


Sleep = Callable[[float], Any]
