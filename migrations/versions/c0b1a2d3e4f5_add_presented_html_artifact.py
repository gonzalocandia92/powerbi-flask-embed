"""add report_runs.presented_html_artifact_id (AI presentation: which HTML revision the run presents)

Additive: one nullable column. NULL = the run presents its original HTML (the first intact revision), which is
what every run created before this migration does. The column points at a ``report_run_artifacts`` row of type
``html`` of the SAME run; that is checked in code (``ArtifactStore.set_presented_html`` /
``get_presented_html``), not with a foreign key: a FK here would close a cycle with
``report_run_artifacts.report_run_id`` and artifacts are append-only, so the id can never dangle.

Idempotent: the column may already exist (db.create_all()).

Revision ID: c0b1a2d3e4f5
Revises: bf8a9b0c1d34
Create Date: 2026-12-02 12:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = 'c0b1a2d3e4f5'
down_revision = 'bf8a9b0c1d34'
branch_labels = None
depends_on = None

TABLE = 'report_runs'
COLUMN = 'presented_html_artifact_id'


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    if COLUMN not in _columns():
        with op.batch_alter_table(TABLE) as batch:
            batch.add_column(sa.Column(COLUMN, sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True))


def downgrade():
    if COLUMN in _columns():
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)
