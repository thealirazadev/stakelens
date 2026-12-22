"""index the expiry of sign-in challenges and sessions

Every challenge request deletes the expired challenges and every sign-in the expired sessions.
Without an index each of those deletes scanned the whole table, so a burst of challenge
requests, which anyone can make, slowed every later one down.

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_auth_challenges_expires_at", "auth_challenges", ["expires_at"])
    op.create_index("ix_auth_sessions_expires_at", "auth_sessions", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_auth_sessions_expires_at", table_name="auth_sessions")
    op.drop_index("ix_auth_challenges_expires_at", table_name="auth_challenges")
