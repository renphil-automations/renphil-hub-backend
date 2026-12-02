"""
Shared by the two field ID scripts (plan_airtable_field_ids_2026-11-26.md
§4.6, FI-5): `airtable_field_ids_convert.py` and
`airtable_field_ids_to_names.py`. Not a script itself.

What they share:

* the header printed BEFORE anything else (owner, 2026-12-02): the database
  host (never the connection string, a password or a token) and the value
  of AIRTABLE_FIELD_ID_CONVERSION this environment reads, so a local `.env`
  pointing at the wrong database, or holding a flag that doesn't match the
  backend's, is seen before any Airtable call or write;
* the list of Airtable widgets (Table, Metric, Chart), with each one's raw
  stored data, read through the same reader the bundle uses (legacy
  widgets whose data is still in `props` included and marked);
* the report helpers (ASCII only: the Windows console mangles anything
  else).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, TextIO

from app.config import get_settings
from app.db_v2.models.tab import TabV2  # noqa: F401  (FK resolution)
from app.db_v2.models.gridstack import GridstackV2  # noqa: F401
from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2  # noqa: F401
from app.services.gridstack_service import AIRTABLE_LIKE_WIDGET_TYPES, _raw_component_data

FLAG = "AIRTABLE_FIELD_ID_CONVERSION"


def database_host() -> str:
    """The host's first label only (e.g. `ep-raspy-silence-...`), like the
    migration scripts print it. Imported lazily so tests can run the
    scripts' logic without the app's database engine."""
    from app.db_v2.database import engine_v2

    return (engine_v2.url.host or "").split(".")[0] or "(no host)"


def conversion_flag() -> bool:
    return bool(get_settings().AIRTABLE_FIELD_ID_CONVERSION)


def read_only(db: Any) -> None:
    """A dry run's session: on Postgres the transaction is made read-only
    before the first query, so a dry run can't write even by mistake."""
    from sqlalchemy import text

    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION READ ONLY"))


def print_header(out: TextIO, title: str, *, host: str, flag: bool, apply: bool) -> None:
    print(title, file=out)
    print(f"Database host: {host}", file=out)
    print(f"{FLAG}: {'on' if flag else 'off'}", file=out)
    print(f"Mode: {'APPLY (writes)' if apply else 'dry run (writes nothing)'}", file=out)
    print("", file=out)


@dataclass
class Widget:
    id: int
    link: str
    type: str
    # No `page_content_id`: the data is still in `props`. `sync_field_ids`
    # can't write these (outcome `failed`); the scripts report them.
    legacy: bool
    # The stored data as read, secrets included: never printed.
    content: dict[str, Any]

    @property
    def token(self) -> str:
        pat = self.content.get("pat")
        return pat.strip() if isinstance(pat, str) else ""


def load_widgets(db: Any, link: str | None = None) -> list[Widget]:
    """Every Airtable widget (or only `link`), oldest first."""
    query = db.query(ComponentV2).filter(ComponentV2.type.in_(AIRTABLE_LIKE_WIDGET_TYPES))
    if link is not None:
        query = query.filter(ComponentV2.link == link.strip())
    out: list[Widget] = []
    for component in query.order_by(ComponentV2.id.asc()).all():
        raw = _raw_component_data(db, component)
        out.append(
            Widget(
                id=component.id,
                link=component.link or "",
                type=component.type,
                legacy=component.page_content_id is None,
                content=dict(raw) if isinstance(raw, dict) else {},
            )
        )
    return out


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
