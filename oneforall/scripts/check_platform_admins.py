#!/usr/bin/env python3
"""List the platform super admin accounts and the organization each one is bound to. Read only.

The platform super admin (users.is_super_admin=1) manages every organization and belongs to none. Releases before
2026-11-28 bound it to the default organization on every start; the next start releases it from there (and only
there). Run this before deploying to see what that start will change, and after to confirm.

Each organization's own super admin holds the super_admin role with is_super_admin=0 and is not listed here.

Run from /project/oneforall as root so the production environment file can be read:
    .venv/bin/python3 scripts/check_platform_admins.py
Prints usernames and organization names only: no emails, hashes, connection strings or environment values.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from deploy import DEFAULT_ENV_FILE, parse_env_file  # noqa: E402

production_env = parse_env_file(DEFAULT_ENV_FILE)
for key in ("DATABASE_URL", "PGPASSWORD_FILE", "PGPASSWORD"):
    value = production_env.get(key)
    if value:
        os.environ.setdefault(key, value)

from database import get_db_bypass_rls  # noqa: E402


def main() -> int:
    db = get_db_bypass_rls()
    try:
        rows = db.execute(
            "SELECT u.username, u.is_active, o.name AS org_name, o.slug AS org_slug "
            "FROM users u LEFT JOIN organizations o ON o.id = u.org_id "
            "WHERE COALESCE(u.is_super_admin, 0) = 1 ORDER BY u.username"
        ).fetchall()
    finally:
        db.close()
    if not rows:
        print("No platform super admin account found.")
        return 1
    for row in rows:
        where = "no organization" if row["org_slug"] is None else f"bound to {row['org_name']} ({row['org_slug']})"
        state = "active" if row["is_active"] else "inactive"
        change = " -> the next start releases it" if row["org_slug"] == "public" else ""
        print(f"{row['username']}: {state}, {where}{change}")
    print(f"{len(rows)} platform super admin account(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
