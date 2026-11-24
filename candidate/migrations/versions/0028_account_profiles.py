"""Account profiles: each account's display name (Phase 4C.2).

Revision ID: 0028_account_profiles
Revises: 0027_space_files

Additive on upgrade. No existing table, column, row, grant, trigger or function changes:

  * account_profiles: one row per account (primary key user_id, a foreign key to users ON DELETE CASCADE), its
    display_name (1 to 32 characters, checked), created_at and updated_at. Nothing else: no email, no
    identifier but the account's own, no history.
  * Every existing account receives a generated name (kalillac_accounts.profile_names: two curated words, chosen
    with the operating system's cryptographic generator, never from anything about the account). That is the
    only data this revision writes. Accounts in every lifecycle state receive one, since a name changes nothing
    about the account: an inactive, quarantined or deletion-requested account stays exactly as it was, and its
    name is never shown while it cannot sign in. Account ids, emails, verification, credentials, sessions,
    entitlements, billing, usage, Spaces, conversations, messages and files are not touched.
  * The runtime role gets SELECT, INSERT and UPDATE on the new table, and nothing else: it reads a signed-in
    account's name, assigns one to an account that has none yet (every account registered after this revision,
    named on its first signed-in account read: registration itself is unchanged, and the registration authority
    may write nothing but identity) and saves the customer's change. No DELETE: a profile goes only with its account, by the cascade. The registration role and the V1
    security roles get nothing. There is no trigger, function, view or default privilege, so the V1
    account-security catalog (whose classifier refuses any new trigger or function in the schema) and the
    registration role's exact privileges are unchanged.

Concurrency: the backfill names only accounts without a profile, in the migration's own transaction; an account
registered while it runs (a running release has no code that writes this table) is named on its first signed-in
account read, by an insert that does nothing if a name exists. Either way exactly one name is stored.

Downgrade drops the table. It is NOT lossless: every display name is discarded, including the names customers
chose. Upgrading again names every account afresh with new generated names; a customer's choice cannot be
recovered from the schema. A lossless rollback needs a database backup taken before the upgrade, restored
together with the matching previous application release.
"""
from alembic import op
import sqlalchemy as sa

from kalillac_db.migration_roles import migration_app_role

revision = "0028_account_profiles"
down_revision = "0027_space_files"
branch_labels = depends_on = None

SCHEMA = "kalillac"
BATCH = 1000


def upgrade():
    op.create_table(
        "account_profiles",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("display_name", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("length(display_name) BETWEEN 1 AND 32",
                           name=op.f("ck_account_profiles_display_name_length")),
        sa.ForeignKeyConstraint(["user_id"], [f"{SCHEMA}.users.id"], ondelete="CASCADE",
                                name="fk_account_profiles_user_id_users"),
        sa.PrimaryKeyConstraint("user_id", name="pk_account_profiles"),
        schema=SCHEMA,
    )

    if op.get_context().dialect.name == "postgresql":
        # Explicit table rights only: no DELETE, no DDL, no default privileges.
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE {SCHEMA}.account_profiles TO {migration_app_role()}")

    from kalillac_accounts.profile_names import generate_display_name
    bind = op.get_bind()
    users = sa.table("users", sa.column("id", sa.Uuid()), schema=SCHEMA)
    profiles = sa.table("account_profiles", sa.column("user_id", sa.Uuid()), sa.column("display_name", sa.String()),
                        schema=SCHEMA)
    unnamed = sa.select(users.c.id).where(~sa.exists().where(profiles.c.user_id == users.c.id)).order_by(users.c.id)
    ids = [row[0] for row in bind.execute(unnamed)]
    for start in range(0, len(ids), BATCH):
        bind.execute(profiles.insert(), [{"user_id": account, "display_name": generate_display_name()}
                                         for account in ids[start:start + BATCH]])


def downgrade():
    op.drop_table("account_profiles", schema=SCHEMA)
