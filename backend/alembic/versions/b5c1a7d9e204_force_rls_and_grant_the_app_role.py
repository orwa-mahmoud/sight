"""force row-level security and grant the least-privilege app role

Revision ID: b5c1a7d9e204
Revises: df384b69b838
Create Date: 2026-07-28 18:40:00.000000

"""

from __future__ import annotations

import os
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b5c1a7d9e204"
down_revision: str | Sequence[str] | None = "df384b69b838"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The same tables the a83dce9a149a migration put policies on.
_RLS_TABLES = (
    "conversations",
    "messages",
    "contacts",
    "documents",
    "chunks",
    "questions",
    "key_facts",
    "token_usages",
)

_APP_ROLE = os.getenv("APP_DB_ROLE", "sight_app")


def upgrade() -> None:
    # ENABLE alone leaves the TABLE OWNER exempt, so an app connecting as the
    # role that ran the migrations would still see every tenant's rows — the
    # failure is silent. FORCE subjects the owner too, leaving superusers and
    # BYPASSRLS as the only ways past the policy.
    for table in _RLS_TABLES:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    # Grant the runtime role whatever the migrations have created so far. The
    # role itself is created before the app starts (compose's postgres init
    # script, or scripts/create_app_role.sql by hand); skip quietly when it is
    # absent so an environment that has not adopted it still migrates.
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{_APP_ROLE}') THEN
            EXECUTE 'GRANT USAGE ON SCHEMA public TO {_APP_ROLE}';
            EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {_APP_ROLE}';
            EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {_APP_ROLE}';
            EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public '
                    'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {_APP_ROLE}';
            EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public '
                    'GRANT USAGE, SELECT ON SEQUENCES TO {_APP_ROLE}';
          END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    for table in _RLS_TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
