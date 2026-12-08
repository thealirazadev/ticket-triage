"""per-ticket claim attempt count and the attempts_exhausted triage error

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_OLD_ERRORS = "('parse_failed', 'provider_error', 'circuit_open')"
_NEW_ERRORS = "('parse_failed', 'provider_error', 'circuit_open', 'attempts_exhausted')"


def upgrade() -> None:
    # Existing tickets start at 0 attempts, so a ticket already looping gets the
    # full allowance again before the cap applies.
    with op.batch_alter_table("tickets") as batch_op:
        batch_op.add_column(
            sa.Column("claim_attempts", sa.Integer(), nullable=False, server_default="0")
        )
        batch_op.drop_constraint("ck_tickets_triage_error", type_="check")
        batch_op.create_check_constraint(
            "ck_tickets_triage_error",
            f"triage_error IS NULL OR triage_error IN {_NEW_ERRORS}",
        )


def downgrade() -> None:
    # The old constraint does not know attempts_exhausted; such tickets keep
    # needs_human with no error code (the "unexpected internal error" meaning).
    op.execute("UPDATE tickets SET triage_error = NULL WHERE triage_error = 'attempts_exhausted'")
    with op.batch_alter_table("tickets") as batch_op:
        batch_op.drop_constraint("ck_tickets_triage_error", type_="check")
        batch_op.create_check_constraint(
            "ck_tickets_triage_error",
            f"triage_error IS NULL OR triage_error IN {_OLD_ERRORS}",
        )
        batch_op.drop_column("claim_attempts")
