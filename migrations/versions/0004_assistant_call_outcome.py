"""record whether each assistant call produced an answer

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Rows written before this were only ever recorded after a successful answer.
    op.add_column(
        "assistant_calls",
        sa.Column("outcome", sa.String(length=16), server_default="answered", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("assistant_calls", "outcome")
