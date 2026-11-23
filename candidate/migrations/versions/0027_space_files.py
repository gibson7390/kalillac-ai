"""Files in Space conversations: persistent file references, durable file-send operations and request
fingerprints (Phase 3E, with its corrections).

Revision ID: 0027_space_files
Revises: 0026_account_provider_attempts

Additive on upgrade. No existing row changes, and no existing column changes:

  * messages gains a unique index on (id, user_id). id is already the primary key, so every existing row already
    satisfies it; it exists so a file reference can reach its message through a composite (message_id, user_id)
    key, as every Spaces child reaches its parent (0010). An index, not a table constraint, so SQLite (which cannot
    add a constraint to an existing table) gets the same schema; PostgreSQL accepts a unique index as a foreign
    key's target.
  * messages gains request_sha256, nullable: a customer message's request fingerprint (its words, chosen file
    format, attachments and reasoning mode), so a replayed idempotency key is compared on every input. Messages
    saved before this revision keep NULL; their replay is compared on their words.
  * space_message_files: the files a saved Space message refers to (a pointer to an account-owned file in the file
    store, with the name, type and size shown beside the message). ON DELETE CASCADE from its message.
  * space_file_operations: one durable operation per Space file send (pending, recorded or failed), keyed by
    (conversation, client idempotency key) and carrying the request fingerprint, created before generation and
    deleted when the exchange is saved. ON DELETE CASCADE from its conversation. The files an operation makes carry
    its identity in their own file-store records, so they are recoverable from the moment they exist.

The runtime role gets table DML on the two new tables only, as 0010 granted it on spaces, conversations and
messages.

Downgrade drops the two tables, the request_sha256 column and the index. It is NOT lossless: it destroys every
Space file reference, every pending or recorded file-send operation and every stored request fingerprint (the
files themselves stay in the account's file store, under its own retention, but the conversations no longer show
them). A lossless rollback needs a database backup taken before the upgrade together with the matching previous
application release; a schema downgrade alone is not one. Application code from before this revision also cannot
read file-store records that carry an operation tag (it skips them, so those files are hidden, not deleted, until
this release returns; retention still expires them).
"""
from alembic import op
import sqlalchemy as sa

from kalillac_db.migration_roles import migration_app_role

revision = "0027_space_files"
down_revision = "0026_account_provider_attempts"
branch_labels = depends_on = None

SCHEMA = "kalillac"
TABLES = ("space_message_files", "space_file_operations")


def upgrade():
    op.create_index("uq_messages_id_user_id", "messages", ["id", "user_id"], unique=True, schema=SCHEMA)
    op.add_column("messages", sa.Column("request_sha256", sa.String(64), nullable=True), schema=SCHEMA)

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
        "space_file_operations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_request_id", sa.Uuid(), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempt", sa.Uuid(), nullable=False),
        sa.Column("reply", sa.Text(), nullable=True),
        sa.Column("files", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("length(request_sha256) = 64",
                           name=op.f("ck_space_file_operations_request_sha256_length")),
        sa.CheckConstraint("state IN ('pending', 'recorded', 'failed')",
                           name=op.f("ck_space_file_operations_state_allowed")),
        sa.CheckConstraint("(state = 'recorded') = (reply IS NOT NULL AND files IS NOT NULL)",
                           name=op.f("ck_space_file_operations_recorded_complete")),
        sa.CheckConstraint("reply IS NULL OR length(reply) BETWEEN 1 AND 24000",
                           name=op.f("ck_space_file_operations_reply_length")),
        sa.CheckConstraint("files IS NULL OR length(files) <= 8000",
                           name=op.f("ck_space_file_operations_files_length")),
        sa.ForeignKeyConstraint(
            ["conversation_id", "user_id"], [f"{SCHEMA}.conversations.id", f"{SCHEMA}.conversations.user_id"],
            ondelete="CASCADE", name="fk_space_file_operations_conversation_id_user_id_conversations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_space_file_operations"),
        sa.UniqueConstraint("conversation_id", "client_request_id",
                            name="uq_space_file_operations_conversation_id_client_request_id"),
        schema=SCHEMA,
    )

    if op.get_context().dialect.name == "postgresql":
        # Explicit table DML only: no DDL, no default privileges.
        app_role = migration_app_role()
        for table in TABLES:
            op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {SCHEMA}.{table} TO {app_role}")


def downgrade():
    # Not lossless: see the module docstring.
    op.drop_table("space_file_operations", schema=SCHEMA)
    op.drop_table("space_message_files", schema=SCHEMA)
    with op.batch_alter_table("messages", schema=SCHEMA) as batch:
        batch.drop_column("request_sha256")
    op.drop_index("uq_messages_id_user_id", table_name="messages", schema=SCHEMA)
