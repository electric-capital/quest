"""add autoproject agent_brief columns and autoproject_agent_brief_versions

Revision ID: d7a4c2e9f1b8
Revises: c5e8a1d3f7b2
Create Date: 2026-12-01 00:15:00.000000

Separates AutoProject briefs into the existing user-facing ``brief`` and an
agent-facing ``agent_brief`` for internal notes and technical documentation
(entity IDs, folder paths, schemas, conventions) useful for future runs:

- ``autoprojects`` gains ``agent_brief``, ``agent_brief_version`` and
  ``agent_brief_updated_at`` (parallel to ``brief`` / ``brief_version`` /
  ``brief_updated_at``).
- ``autoproject_runs`` gains ``context_agent_brief_version`` (frozen alongside
  ``context`` and ``context_brief_version``) and
  ``agent_brief_conflict_version`` (the version returned by an
  ``agent_brief_conflict``).
- ``autoproject_agent_brief_versions`` stores the recent agent brief versions,
  pruned in the writing transaction just like ``autoproject_brief_versions``.

All new columns are plain non-FK columns added with native ``ALTER TABLE ADD
COLUMN`` (no table rebuild), and existing rows start with an empty agent brief
at version 0.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd7a4c2e9f1b8'
down_revision: Union[str, Sequence[str], None] = 'c5e8a1d3f7b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add agent_brief columns and autoproject_agent_brief_versions table."""
    op.add_column(
        'autoprojects',
        sa.Column('agent_brief', sa.Text(), nullable=False, server_default=''),
    )
    op.add_column(
        'autoprojects',
        sa.Column(
            'agent_brief_version', sa.Integer(), nullable=False, server_default='0',
        ),
    )
    op.add_column(
        'autoprojects',
        sa.Column('agent_brief_updated_at', sa.DateTime(), nullable=True),
    )

    op.add_column(
        'autoproject_runs',
        sa.Column('context_agent_brief_version', sa.Integer(), nullable=True),
    )
    op.add_column(
        'autoproject_runs',
        sa.Column('agent_brief_conflict_version', sa.Integer(), nullable=True),
    )

    op.create_table(
        'autoproject_agent_brief_versions',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('autoproject_id', sa.String(length=36), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('source', sa.String(length=50), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['autoproject_id'], ['autoprojects.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_autoproject_agent_brief_versions_autoproject_id_version',
        'autoproject_agent_brief_versions',
        ['autoproject_id', 'version'],
        unique=True,
    )


def downgrade() -> None:
    """Drop autoproject_agent_brief_versions and the agent_brief columns."""
    op.drop_index(
        'ix_autoproject_agent_brief_versions_autoproject_id_version',
        table_name='autoproject_agent_brief_versions',
    )
    op.drop_table('autoproject_agent_brief_versions')

    op.drop_column('autoproject_runs', 'agent_brief_conflict_version')
    op.drop_column('autoproject_runs', 'context_agent_brief_version')

    op.drop_column('autoprojects', 'agent_brief_updated_at')
    op.drop_column('autoprojects', 'agent_brief_version')
    op.drop_column('autoprojects', 'agent_brief')
