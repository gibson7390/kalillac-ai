"""Files in Space conversations: persistent file references and recorded generation outputs (Phase 3E).

Revision ID: 0027_space_files
Revises: 0026_account_provider_attempts

Additive only. No existing row changes, and no existing table loses or changes a column:

  * messages gains a unique index on (id, user_id). id is already the primary key, so every existing row already
    satisfies it; it exists so a file reference can reach its message through a composite (message_id, user_id)
    key, as every Spaces child reaches its parent (0010). An index, not a table constraint, so SQLite (which
    cannot add a constraint to an existing table) gets the same schema; PostgreSQL accepts a unique index as a
    foreign key's target.
  * space_message_files: the files a saved Space message refers to (a pointer to an account-owned file in the
    file store, with the name, type and size shown beside the message). ON DELETE CASCADE from its message, so
    deleting a conversation, a Space or the account removes the references; the files themselves stay in the
    account's file store under its own retention.
  * space_pending_outputs: a Space file send's generated reply and file references between the generation
    (outside any transaction) and the save transaction, keyed by (conversation, client idempotency key), so a
    retry saves that output instead of generating the document again. ON DELETE CASCADE from its conversation.

The runtime role gets table DML on the two new tables only, as 0010 granted it on spaces, conversations and
messages. Downgrade drops the two tables (their rows are references and unsaved outputs; the files stay in the
file store) and then the added index.
"""
from alembic import op
import sqlalchemy as sa

from kalillac_db.migration_roles import migration_app_role

revision = "0027_space_files"
down_revision = "0026_account_provider_attempts"
branch_labels = depends_on = None

SCHEMA = "kalillac"
TABLES = ("space_message_files", "space_pending_outputs")


def upgrade():
    op.create_index("uq_messages_id_user_id", "messages", ["id", "user_id"], unique=True, schema=SCHEMA)

    op.create_table(
        "space_message_files",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("file_id", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(127), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("position BETWEEN 0 AND 7", name=op.f("ck_space_message_files_position_range")),
        sa.CheckConstraint("kind IN ('attached', 'created')", name=op.f("ck_space_message_files_kind_allowed")),
        sa.CheckConstraint("length(file_id) BETWEEN 1 AND 64", name=op.f("ck_space_message_files_file_id_length")),
        sa.CheckConstraint("length(filename) BETWEEN 1 AND 255", name=op.f("ck_space_message_files_filename_length")),
        sa.CheckConstraint("length(media_type) BETWEEN 1 AND 127",
                           name=op.f("ck_space_message_files_media_type_length")),
        sa.CheckConstraint("size >= 0", name=op.f("ck_space_message_files_size_non_negative")),
        sa.ForeignKeyConstraint(
            ["message_id", "user_id"], [f"{SCHEMA}.messages.id", f"{SCHEMA}.messages.user_id"],
            ondelete="CASCADE", name="fk_space_message_files_message_id_user_id_messages",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_space_message_files"),
        sa.UniqueConstraint("message_id", "position", name="uq_space_message_files_message_id_position"),
        sa.UniqueConstraint("message_id", "file_id", name="uq_space_message_files_message_id_file_id"),
        schema=SCHEMA,
    )

    op.create_table(
        "space_pending_outputs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_request_id", sa.Uuid(), nullable=False),
        sa.Column("message_sha256", sa.String(64), nullable=False),
        sa.Column("reply", sa.Text(), nullable=False),
        sa.Column("files", sa.Text(), nullable=False),
        sa.Column("attempt", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("length(message_sha256) = 64",
                           name=op.f("ck_space_pending_outputs_message_sha256_length")),
        sa.CheckConstraint("length(reply) BETWEEN 1 AND 24000", name=op.f("ck_space_pending_outputs_reply_length")),
        sa.CheckConstraint("length(files) <= 8000", name=op.f("ck_space_pending_outputs_files_length")),
        sa.ForeignKeyConstraint(
            ["conversation_id", "user_id"], [f"{SCHEMA}.conversations.id", f"{SCHEMA}.conversations.user_id"],
            ondelete="CASCADE", name="fk_space_pending_outputs_conversation_id_user_id_conversations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_space_pending_outputs"),
        sa.UniqueConstraint("conversation_id", "client_request_id",
                            name="uq_space_pending_outputs_conversation_id_client_request_id"),
        schema=SCHEMA,
    )

    if op.get_context().dialect.name == "postgresql":
        # Explicit table DML only: no DDL, no default privileges.
        app_role = migration_app_role()
        for table in TABLES:
            op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {SCHEMA}.{table} TO {app_role}")


def downgrade():
    op.drop_table("space_pending_outputs", schema=SCHEMA)
    op.drop_table("space_message_files", schema=SCHEMA)
    op.drop_index("uq_messages_id_user_id", table_name="messages", schema=SCHEMA)
