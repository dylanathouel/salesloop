"""training content: background indexing status

Adds the state of the background (arq worker) indexing on training_content:
- indexing_status: pending | processing | indexed | failed
- indexing_error: user-facing reason of a failure (or of a scheduled retry)
- source_file: uploaded PDF bytes, kept until the worker extracts the text

Revision ID: 40fa05ffd209
Revises: a1c4e9f2b3d7
Create Date: 2026-12-02 11:53:50.217451

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "40fa05ffd209"
down_revision: str | None = "a1c4e9f2b3d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "training_content",
        sa.Column(
            "indexing_status",
            sa.Enum(
                "pending",
                "processing",
                "indexed",
                "failed",
                name="indexing_status",
                native_enum=False,
            ),
            server_default="pending",
            nullable=False,
        ),
    )
    op.add_column("training_content", sa.Column("indexing_error", sa.Text(), nullable=True))
    op.add_column("training_content", sa.Column("source_file", sa.LargeBinary(), nullable=True))

    # Backfill documents indexed synchronously before this migration:
    # embedded ones are ready; unembedded ones (embedding provider was down)
    # are marked failed so the admin page offers "Réindexer".
    op.execute("UPDATE training_content SET indexing_status = 'indexed' WHERE is_embedded")
    op.execute(
        "UPDATE training_content SET indexing_status = 'failed', "
        "indexing_error = 'Document non vectorisé lors de son ajout : utilise Réindexer.' "
        "WHERE NOT is_embedded"
    )


def downgrade() -> None:
    op.drop_column("training_content", "source_file")
    op.drop_column("training_content", "indexing_error")
    op.drop_column("training_content", "indexing_status")
