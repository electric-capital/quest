"""add autoprojects.public and project_autoproject_sources

Revision ID: f3a9d1c7e5b2
Revises: e9b3f1a6c2d4
Create Date: 2026-12-16 22:30:00.000000

Public AutoProjects, the AutoProject counterpart of ``projects.public``:

- ``autoprojects.public``: immutable mode flag set at creation; existing
  rows are private.
- ``project_autoproject_sources``: one row per (private project, public
  AutoProject) pair whose docs and tables the project's conversations may
  read (Project Settings > Project Access), beside ``project_doc_sources``.

``public`` is a plain ``ADD COLUMN``: a batch rebuild of ``autoprojects``
would drop the table under ``PRAGMA foreign_keys=ON`` and cascade away every
row referencing it (see ``e9b3f1a6c2d4``).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f3a9d1c7e5b2'
down_revision: Union[str, Sequence[str], None] = 'e9b3f1a6c2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add autoprojects.public and create project_autoproject_sources."""
    op.add_column(
        'autoprojects',
        sa.Column('public', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        'project_autoproject_sources',
        sa.Column('project_id', sa.String(length=36), nullable=False),
        sa.Column('source_autoproject_id', sa.String(length=36), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['source_autoproject_id'], ['autoprojects.id'], ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('project_id', 'source_autoproject_id'),
    )
    op.create_index(
        'ix_project_autoproject_sources_source_autoproject_id',
        'project_autoproject_sources', ['source_autoproject_id'],
    )


def downgrade() -> None:
    """Drop project_autoproject_sources and autoprojects.public."""
    op.drop_index(
        'ix_project_autoproject_sources_source_autoproject_id',
        table_name='project_autoproject_sources',
    )
    op.drop_table('project_autoproject_sources')
    op.drop_column('autoprojects', 'public')
