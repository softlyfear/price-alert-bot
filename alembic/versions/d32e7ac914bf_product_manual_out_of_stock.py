"""Persist a user's out-of-stock mark.

Revision ID: d32e7ac914bf
Revises: b7f1c2a9d4e6
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d32e7ac914bf"
down_revision: str | Sequence[str] | None = "b7f1c2a9d4e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Alter in place: rebuilding products risks cascading deletion of alerts.
    op.add_column(
        "products",
        sa.Column("manual_out_of_stock_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("products", "manual_out_of_stock_at")
