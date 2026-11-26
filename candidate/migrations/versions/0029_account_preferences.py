"""Account preferences: a default reasoning mode and a response length (Phase 4C.3).

Revision ID: 0029_account_preferences
Revises: 0028_account_profiles

Additive on upgrade. Two columns on kalillac.account_profiles, the account's own personalization row (one per
account, keyed by user_id, removed with the account by its cascade):

  * reasoning_mode: NULL (the deployment's default mode, today's behaviour) or 'quick', 'balanced' or 'deep'. It is
    the mode the chat starts each request with for this account. It grants nothing: every request is still checked
    against the account's entitlement by the chat itself, and a mode the account may not use is never sent.
  * response_length: 'concise', 'standard' or 'detailed', NOT NULL, default 'standard' (today's behaviour).

Both are checked by the database. No existing value changes: every existing row gets NULL and 'standard', which
are exactly today's behaviour. The display name, ids and every other table are untouched. No new table, grant,
trigger, function, view or default privilege: the runtime role's existing SELECT, INSERT and UPDATE on the table
cover the new columns, the registration and V1 security roles still get nothing, and the V1 account-security
catalog is unchanged. On PostgreSQL 11+ adding a column with a constant default rewrites no rows.

Downgrade drops both columns. It is NOT lossless: every customer's choices are discarded (the display name stays).
A lossless rollback needs a database backup taken before the upgrade, restored with the matching release.
"""
from alembic import op
import sqlalchemy as sa

revision = "0029_account_preferences"
down_revision = "0028_account_profiles"
branch_labels = depends_on = None

SCHEMA = "kalillac"


def upgrade():
    with op.batch_alter_table("account_profiles", schema=SCHEMA) as table:
        table.add_column(sa.Column("reasoning_mode", sa.String(16), nullable=True))
        table.add_column(sa.Column("response_length", sa.String(16), nullable=False, server_default="standard"))
        table.create_check_constraint(
            op.f("ck_account_profiles_reasoning_mode"),
            "reasoning_mode IS NULL OR reasoning_mode IN ('quick', 'balanced', 'deep')")
        table.create_check_constraint(
            op.f("ck_account_profiles_response_length"), "response_length IN ('concise', 'standard', 'detailed')")


def downgrade():
    with op.batch_alter_table("account_profiles", schema=SCHEMA) as table:
        table.drop_constraint(op.f("ck_account_profiles_response_length"), type_="check")
        table.drop_constraint(op.f("ck_account_profiles_reasoning_mode"), type_="check")
        table.drop_column("response_length")
        table.drop_column("reasoning_mode")
