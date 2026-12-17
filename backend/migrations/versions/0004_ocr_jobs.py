"""OCR support: job_type on ingestion_jobs; OCR output key and engine version on documents

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("ocr_storage_key", sa.String(500), nullable=True))
    op.add_column("documents", sa.Column("ocr_engine_version", sa.String(100), nullable=True))
    op.add_column(
        "ingestion_jobs",
        sa.Column("job_type", sa.String(16), nullable=False, server_default="parse"),
    )
    op.create_check_constraint(
        "ck_ingestion_jobs_job_type", "ingestion_jobs", "job_type in ('parse','ocr')"
    )


def downgrade() -> None:
    op.drop_constraint("ck_ingestion_jobs_job_type", "ingestion_jobs", type_="check")
    op.drop_column("ingestion_jobs", "job_type")
    op.drop_column("documents", "ocr_engine_version")
    op.drop_column("documents", "ocr_storage_key")
