"""Files in Space conversations (Phase 3E).

space_message_files: the files a saved Space message refers to. A reference is a pointer to a file the account
owns in the file store (kalillac_files), with the name, type and size shown beside the message; it is never the
file itself. kind is "attached" on a customer message (a file the customer uploaded and sent with it) or "created"
on a reply (a file Kalillac made for it). Each reference carries user_id and reaches its message through the
composite (message_id, user_id) key, so the database rejects a reference whose account is not the message's
owner, and deleting the message row -- with its conversation or its Space, or with the account's database row
(an account-deletion request itself only revokes sessions; it does not delete rows or files at once) -- deletes the
reference. The file stays in the account's file store (Your files) under its own 30-day retention until it
expires or the customer deletes it there; deleting a reference never deletes the file.

space_file_operations: one durable operation per Space file send, keyed by the conversation and the client's
idempotency key, created (pending) in the transaction that takes the send's lease, before any generation. It holds
the request's fingerprint (request_sha256: its words, format, attachments and reasoning mode), so a key reused
with different inputs is refused, and its state:

  pending   generation was started and its outcome is not known here; every file it made carries this operation
            in its own file-store record (FileStore.put), so a retry first saves those files and never makes them
            again; only an operation with no file is generated again, each provider call reserved as any other;
  recorded  the reply and files were recorded after generation; a retry saves them without generating;
  failed    generation ended without any file (a retry may generate);

and the row is deleted in the transaction that saves the exchange. It goes with its conversation.
"""

from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .user import utc_now

FILES_PER_MESSAGE_MAX = 8          # Attached (at most 5) or created (at most 4) on one message.
PENDING_FILES_JSON_MAX = 8000
OPERATION_STATES = ("pending", "recorded", "failed")


class SpaceMessageFile(Base):
    __tablename__ = "space_message_files"
    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "user_id"],
            ["kalillac.messages.id", "kalillac.messages.user_id"],
            name="fk_space_message_files_message_id_user_id_messages",
            ondelete="CASCADE",
        ),
        UniqueConstraint("message_id", "position", name="uq_space_message_files_message_id_position"),
        UniqueConstraint("message_id", "file_id", name="uq_space_message_files_message_id_file_id"),
        CheckConstraint(f"position BETWEEN 0 AND {FILES_PER_MESSAGE_MAX - 1}", name="position_range"),
        CheckConstraint("kind IN ('attached', 'created')", name="kind_allowed"),
        CheckConstraint("length(file_id) BETWEEN 1 AND 64", name="file_id_length"),
        CheckConstraint("length(filename) BETWEEN 1 AND 255", name="filename_length"),
        CheckConstraint("length(media_type) BETWEEN 1 AND 127", name="media_type_length"),
        CheckConstraint("size >= 0", name="size_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    file_id: Mapped[str] = mapped_column(String(64), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    media_type: Mapped[str] = mapped_column(String(127), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now()
    )


class SpaceFileOperation(Base):
    __tablename__ = "space_file_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["conversation_id", "user_id"],
            ["kalillac.conversations.id", "kalillac.conversations.user_id"],
            name="fk_space_file_operations_conversation_id_user_id_conversations",
            ondelete="CASCADE",
        ),
        UniqueConstraint("conversation_id", "client_request_id",
                         name="uq_space_file_operations_conversation_id_client_request_id"),
        CheckConstraint("length(request_sha256) = 64", name="request_sha256_length"),
        CheckConstraint("state IN ('pending', 'recorded', 'failed')", name="state_allowed"),
        CheckConstraint("(state = 'recorded') = (reply IS NOT NULL AND files IS NOT NULL)", name="recorded_complete"),
        CheckConstraint("reply IS NULL OR length(reply) BETWEEN 1 AND 24000", name="reply_length"),
        CheckConstraint(f"files IS NULL OR length(files) <= {PENDING_FILES_JSON_MAX}", name="files_length"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    client_request_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    attempt: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    files: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON: [{"kind", "id", "filename", ...}]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now()
    )
