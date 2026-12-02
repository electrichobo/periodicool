"""Issue names: a magazine's issues named instead of dated ("Thanksgiving" is its
November issue), as a JSON object of name to month.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("magazines") as batch:
        batch.add_column(sa.Column("issue_names", sa.JSON(), nullable=False, server_default="{}"))


def downgrade() -> None:
    with op.batch_alter_table("magazines") as batch:
        batch.drop_column("issue_names")
