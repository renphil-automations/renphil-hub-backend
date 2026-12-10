"""
Inventory every Airtable widget (Table, Metric, Chart) and the token it holds — READ ONLY.

Why this exists: the PAT is now write-only (the server never sends it back),
which is correct but removes the only way anyone could answer "which widgets
use the token I am about to revoke?". This script answers it from the
database, printing each token's non-secret `pat<id>` prefix — the same
identifier Airtable's own token-management UI shows — never the token.

Tokens may be stored encrypted (plan_airtable_pat_encryption_2026-12-08.md):
the `enc` column says which ones are, and the hint comes from the DECRYPTED
token, with the keys of this environment (`AIRTABLE_PAT_ENCRYPTION_KEYS`,
resolved once for the run). A token this environment can't read is listed as
`unreadable`, with the id of the key that encrypted it when known. Never
prints a token, a ciphertext or a key.

Use it to drive the post-deploy rotation: any widget listed here had its
token stored BEFORE the read-side strip landed, so that token was delivered
to every viewer who ever loaded the page and should be rotated in Airtable
and re-entered in the Property Panel.

**Runs no writes.** Issues SELECTs only, against DATABASE_URL_V2.

    cd renphil-hub-backend
    PYTHONPATH=. ./.venv/Scripts/python.exe scripts/list_airtable_widget_tokens.py
"""
from __future__ import annotations

import sys
from collections import defaultdict
from typing import Any

from app.config import get_settings
from app.db_v2.models.tab import TabV2  # noqa: F401  (FK resolution)
from app.db_v2.models.gridstack import GridstackV2
from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2  # noqa: F401
from app.helpers import secret_box

from app.services.gridstack_service import (
    AIRTABLE_LIKE_WIDGET_TYPES,
    _pat_hint,
    _raw_component_data,
)


def _session() -> Any:
    from app.db_v2.database import SessionLocalV2

    return SessionLocalV2()


def token_columns(pat: Any, keys: list[str], allow_clear: bool) -> tuple[str, str, str]:
    """`(stored, enc, token)` columns for one stored value: "yes"/"NO",
    "yes"/"no", and the hint of the decrypted token, `unreadable` (with the
    key id when the value names one) or "-". Never the token itself."""
    read = secret_box.read_with_keys(pat, keys, allow_clear=allow_clear)
    if read.status == secret_box.ABSENT:
        return "NO", "no", "-"
    enc = "yes" if secret_box.is_encrypted(pat) else "no"
    if read.status == secret_box.UNREADABLE:
        kid = secret_box.stored_key_id(pat)
        return "yes", enc, f"unreadable (key {kid})" if kid else "unreadable"
    return "yes", enc, _pat_hint(read.value) or "-"


def main(db: Any = None) -> int:
    own_session = db is None
    db = _session() if own_session else db
    # Once for the run (`get_settings()` is not cached), never per row.
    settings = get_settings()
    keys = settings.airtable_pat_encryption_keys
    allow_clear = settings.AIRTABLE_PAT_ALLOW_CLEAR
    try:
        components = (
            db.query(ComponentV2)
            .filter(ComponentV2.type.in_(AIRTABLE_LIKE_WIDGET_TYPES))
            .order_by(ComponentV2.id.asc())
            .all()
        )

        if not components:
            print("No Airtable widgets found.")
            return 0

        by_token: dict[str, list[str]] = defaultdict(list)
        rows: list[tuple[str, ...]] = []

        for c in components:
            data = _raw_component_data(db, c)
            has, enc, hint = token_columns(data.get("pat"), keys, allow_clear)

            gridstack = (
                db.query(GridstackV2).filter(GridstackV2.id == c.gridstack_id).first()
            )
            location = gridstack.name if gridstack else "?"

            rows.append((
                str(c.id),
                c.type,
                c.link or "-",
                (c.title or "-")[:28],
                (location or "-")[:24],
                has,
                enc,
                hint,
                str(data.get("patUpdatedAt") or "-")[:10],
                "yes" if data.get("personalizeEnabled") else "no",
                str(data.get("personalizeColumn") or "-")[:20],
            ))
            if has == "yes" and not hint.startswith("unreadable"):
                by_token[hint].append(c.link or str(c.id))

        headers = ("id", "type", "link", "title", "tab", "pat", "enc", "token",
                   "set", "pers", "column")
        widths = [max(len(str(r[i])) for r in (*rows, headers)) for i in range(len(headers))]
        line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
        print(f"\n{line}\n{'-' * len(line)}")
        for r in rows:
            print("  ".join(str(v).ljust(w) for v, w in zip(r, widths)))

        stored = [r for r in rows if r[5] == "yes"]
        print(f"\n{len(components)} Airtable widget(s); "
              f"{len(stored)} with a token stored, "
              f"{sum(1 for r in stored if r[6] == 'yes')} of them encrypted, "
              f"{sum(1 for r in stored if r[7].startswith('unreadable'))} unreadable here.")

        shared = {t: links for t, links in by_token.items() if len(links) > 1}
        if shared:
            # ASCII only in printed output: this runs in the Windows console,
            # where the default code page mangles non-ASCII punctuation.
            print("\nTOKENS REUSED ACROSS WIDGETS - rotating one of these affects "
                  "every widget listed with it:")
            for token, links in shared.items():
                print(f"  {token}: {', '.join(links)}")
        else:
            print("\nNo token is shared between widgets.")

        missing = [r for r in rows if r[5] == "NO"]
        if missing:
            print(f"\n{len(missing)} widget(s) have NO token and will not render:")
            for r in missing:
                print(f"  id={r[0]} link={r[2]} title={r[3]}")

        unreadable = [r for r in stored if r[7].startswith("unreadable")]
        if unreadable:
            print(f"\n{len(unreadable)} widget(s) hold a token this environment can't read "
                  "(another key, or a clear token while AIRTABLE_PAT_ALLOW_CLEAR is off):")
            for r in unreadable:
                print(f"  id={r[0]} link={r[2]} title={r[3]} {r[7]}")

        print("\nRotation: for each token above, create a replacement in Airtable "
              "(scope data.records:read), paste it into the widget's Property "
              "Panel, save, re-run this script to confirm the prefix changed, "
              "then revoke the old token.")
        return 0
    finally:
        if own_session:
            db.close()


if __name__ == "__main__":
    sys.exit(main())
