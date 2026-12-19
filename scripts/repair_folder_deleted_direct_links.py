"""Find (and optionally restore) files that the old folder trigger marked deleted
although a component still links to them directly.

Before the fix, deleting a linked Drive folder or turning its ingestion off
marked every file under it deleted, including a file that another component
also links to directly. The worker never deleted those files' vectors (it
skips a delete while any component link exists), so restoring the row is
enough: ``deleted`` is cleared and the ACL is refreshed on the next run.

Report-only by default: it prints the link IDs and changes nothing. With
``--apply`` it restores them in one transaction, on the reviewed target only.

  python -m scripts.repair_folder_deleted_direct_links --expected-host H --expected-database D
  python -m scripts.repair_folder_deleted_direct_links --expected-host H --expected-database D --apply
"""

import argparse

from sqlalchemy import text

from app.db_v2.database import engine_v2

AFFECTED = """
    SELECT link.id
    FROM content_links link
    WHERE link.deleted AND link.folder_parent_id IS NOT NULL
      AND EXISTS (SELECT 1 FROM component_link_map direct WHERE direct.link_id = link.id)
    ORDER BY link.id
"""

RESTORE = """
    UPDATE content_links
    SET deleted = FALSE, deleted_at = NULL, acl_refresh_required = TRUE, updated_at = NOW()
    WHERE id = ANY(:ids) AND deleted AND folder_parent_id IS NOT NULL
      AND EXISTS (SELECT 1 FROM component_link_map direct WHERE direct.link_id = content_links.id)
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--expected-host", required=True)
    parser.add_argument("--expected-database", required=True)
    parser.add_argument("--apply", action="store_true", help="restore the rows (default: report only)")
    args = parser.parse_args()
    if (engine_v2.url.host, engine_v2.url.database) != (args.expected_host, args.expected_database):
        parser.error("Configured database differs from the reviewed target.")
    with engine_v2.begin() as connection:
        if not args.apply:
            connection.execute(text("SET TRANSACTION READ ONLY"))
        ids = [row[0] for row in connection.execute(text(AFFECTED))]
        print(f"{len(ids)} directly linked file(s) marked deleted by a folder change: {ids}")
        if args.apply and ids:
            restored = connection.execute(text(RESTORE), {"ids": ids}).rowcount
            print(f"Restored {restored}; their ACL is refreshed on the next worker run.")
        elif ids:
            print("Report only. Re-run with --apply to restore them.")


if __name__ == "__main__":
    main()
