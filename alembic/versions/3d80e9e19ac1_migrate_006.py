"""migrate_006

Revision ID: 3d80e9e19ac1
Revises: 5a80cdcb6d22
Create Date: 2026-12-08 14:44:55.399685

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3d80e9e19ac1"
down_revision: str | Sequence[str] | None = "5a80cdcb6d22"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Rename paystack_reference to reference in place.

    A rename keeps every stored reference (autogenerate's add + drop would
    have discarded them) and keeps the unique index backing the constraint;
    only the constraint name is updated to match the new column.
    """
    op.alter_column(
        "payment_transactions", "paystack_reference", new_column_name="reference"
    )
    op.execute(
        "ALTER TABLE payment_transactions RENAME CONSTRAINT "
        "payment_transactions_paystack_reference_key "
        "TO payment_transactions_reference_key"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE payment_transactions RENAME CONSTRAINT "
        "payment_transactions_reference_key "
        "TO payment_transactions_paystack_reference_key"
    )
    op.alter_column(
        "payment_transactions", "reference", new_column_name="paystack_reference"
    )
