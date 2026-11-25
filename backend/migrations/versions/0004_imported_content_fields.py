"""Author name, categories, tags and import provenance for content; source URL for media.

Revision ID: 0004_imported_content
Revises: 0003_donation_account
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_imported_content"
down_revision = "0003_donation_account"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("content_items", sa.Column("author_name", sa.String(length=120), nullable=False, server_default=""))
    op.add_column(
        "content_items",
        sa.Column("categories", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.add_column(
        "content_items", sa.Column("tags", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb"))
    )
    op.add_column("content_items", sa.Column("source_url", sa.String(length=500), nullable=True))
    op.add_column("content_items", sa.Column("source_modified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("content_items", sa.Column("import_status", sa.String(length=20), nullable=False, server_default=""))
    op.add_column("content_items", sa.Column("import_notes", sa.Text(), nullable=False, server_default=""))
    op.create_unique_constraint("uq_content_items_source_url", "content_items", ["source_url"])
    op.create_check_constraint(
        op.f("ck_content_items_import_status_valid"),
        "content_items",
        "import_status IN ('', 'imported', 'needs_review')",
    )
    op.add_column("media", sa.Column("source_url", sa.String(length=1000), nullable=True))
    op.create_index("ix_media_source_url", "media", ["source_url"])


def downgrade():
    op.drop_index("ix_media_source_url", table_name="media")
    op.drop_column("media", "source_url")
    op.drop_constraint(op.f("ck_content_items_import_status_valid"), "content_items", type_="check")
    op.drop_constraint("uq_content_items_source_url", "content_items", type_="unique")
    for name in ("import_notes", "import_status", "source_modified_at", "source_url", "tags", "categories", "author_name"):
        op.drop_column("content_items", name)
