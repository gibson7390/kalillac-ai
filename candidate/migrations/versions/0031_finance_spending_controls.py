"""Financial spending controls: the operator spending hold and per-account exposure.

Revision ID: 0031_finance_spending_controls
Revises: 0030_commercial_billing_closure

finance_spending_holds is the append-only history of the operator's
database-wide hold on new financial admissions (the latest row decides; no
row means open). The application role may only READ it: admission reads it
under a shared advisory lock and refuses while paused, and refuses when it
cannot read it. Only the owner role (the operator command, run with the
migration login as clear-latch is) inserts a row. No role but the owner may
update or delete one.

finance_account_buckets holds a signed-in account's exposure (reserved +
settled µUSD) per UTC day and month and scope, beside the scope and provider
buckets of 0015/0016, so the per-account ceilings
(KALILLAC_FINANCE_ACCOUNT_*_LIMIT_USD) bind under the same row locks.
finance_reservations gains the account a reservation is charged to.

Both reference users: deleting an account deletes its exposure buckets and
detaches (SET NULL) its reservations, which stay in the ledger as anonymous
history, so the recomputation of every bucket from its reservations still
agrees. Buckets start empty, which is exact: no earlier reservation names an
account.

Runtime grants follow 0015/0016: no DELETE on financial history.
Downgrade drops both tables and the column (development and test use).
"""
from alembic import op
import sqlalchemy as sa

from kalillac_db.migration_roles import migration_app_role

revision = "0031_finance_spending_controls"
down_revision = "0030_commercial_billing_closure"
branch_labels = depends_on = None

SCHEMA = "kalillac"
GRANTS = {"finance_spending_holds": "SELECT",
          "finance_account_buckets": "SELECT, INSERT, UPDATE"}
RESERVATION_ACCOUNT_FK = "fk_finance_reservations_account_id_users"
RESERVATION_ACCOUNT_INDEX = "ix_finance_reservations_account_id"


def upgrade():
    postgresql = op.get_context().dialect.name == "postgresql"
    op.create_table(
        "finance_spending_holds",
        # SQLite (development and tests): INTEGER, its auto-assigned row id, as in the model.
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), sa.Identity(always=False),
                  nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_finance_spending_holds"),
        schema=SCHEMA,
    )
    op.create_table(
        "finance_account_buckets",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("period_kind", sa.String(5), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("scope", sa.String(4), nullable=False),
        sa.Column("reserved_microusd", sa.BigInteger(), nullable=False),
        sa.Column("settled_microusd", sa.BigInteger(), nullable=False),
        sa.Column("overrun_microusd", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("period_kind IN ('day', 'month')",
                           name=op.f("ck_finance_account_buckets_period_kind_valid")),
        sa.CheckConstraint("scope IN ('free', 'paid')", name=op.f("ck_finance_account_buckets_scope_valid")),
        sa.CheckConstraint("reserved_microusd >= 0 AND settled_microusd >= 0 AND overrun_microusd >= 0",
                           name=op.f("ck_finance_account_buckets_amounts_valid")),
        sa.ForeignKeyConstraint(["account_id"], ["kalillac.users.id"], ondelete="CASCADE",
                                name="fk_finance_account_buckets_account_id_users"),
        sa.PrimaryKeyConstraint("account_id", "period_kind", "period_start", "scope",
                                name="pk_finance_account_buckets"),
        schema=SCHEMA,
    )
    with op.batch_alter_table("finance_reservations", schema=SCHEMA) as batch:
        batch.add_column(sa.Column("account_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(RESERVATION_ACCOUNT_FK, "users", ["account_id"], ["id"],
                                 referent_schema=SCHEMA, ondelete="SET NULL")
    op.create_index(RESERVATION_ACCOUNT_INDEX, "finance_reservations", ["account_id"], schema=SCHEMA)
    if postgresql:
        # Calendar months are stored by their first day.
        op.create_check_constraint("month_start_valid", "finance_account_buckets",
                                   "period_kind <> 'month' OR EXTRACT(DAY FROM period_start) = 1", schema=SCHEMA)
        role = migration_app_role()
        for table, privileges in GRANTS.items():
            op.execute(f"GRANT {privileges} ON TABLE {SCHEMA}.{table} TO {role}")


def downgrade():
    op.drop_index(RESERVATION_ACCOUNT_INDEX, table_name="finance_reservations", schema=SCHEMA)
    with op.batch_alter_table("finance_reservations", schema=SCHEMA) as batch:
        batch.drop_constraint(RESERVATION_ACCOUNT_FK, type_="foreignkey")
        batch.drop_column("account_id")
    op.drop_table("finance_account_buckets", schema=SCHEMA)
    op.drop_table("finance_spending_holds", schema=SCHEMA)
