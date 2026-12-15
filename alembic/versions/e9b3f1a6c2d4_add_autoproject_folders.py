"""add autoproject_folders table and autoprojects.folder_id

Revision ID: e9b3f1a6c2d4
Revises: d7a4c2e9f1b8
Create Date: 2026-12-15 04:55:00.000000

Adds hierarchical folders for organizing AutoProjects:

- ``autoproject_folders`` stores user-owned folders with UUID primary keys
  (stable permalinks across renames), arbitrary nesting depth via
  ``parent_id`` (self-referencing ``ON DELETE SET NULL``), and sidebar pinning
  via ``pinned`` / ``pinned_at``.
- ``autoprojects`` gains nullable ``folder_id`` referencing
  ``autoproject_folders(id) ON DELETE SET NULL`` plus an index on
  ``(user_id, folder_id)``.

SQLite cannot add a constraint with ALTER TABLE, and a batch rebuild of
``autoprojects`` would drop the table under ``PRAGMA foreign_keys=ON`` and
cascade away every row referencing it (runs, brief versions, run conversations,
AutoProject docs and tables). So ``folder_id`` is added with a raw
``ADD COLUMN ... REFERENCES`` (default NULL); ``alembic/env.py``
(``_INLINE_FKS``) keeps autogenerate from proposing to re-create the key.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e9b3f1a6c2d4'
down_revision: Union[str, Sequence[str], None] = 'd7a4c2e9f1b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create autoproject_folders and add autoprojects.folder_id."""
    op.create_table(
        'autoproject_folders',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('parent_id', sa.String(length=36), nullable=True),
        sa.Column(
            'pinned', sa.Boolean(), nullable=False, server_default=sa.false(),
        ),
        sa.Column('pinned_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['parent_id'], ['autoproject_folders.id'], ondelete='SET NULL',
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_autoproject_folders_user_id_parent_id',
        'autoproject_folders',
        ['user_id', 'parent_id'],
    )
    op.create_index(
        'ix_autoproject_folders_user_id_pinned',
        'autoproject_folders',
        ['user_id', 'pinned'],
    )

    # Inline foreign key: see the module docstring. Never batch-rebuild
    # ``autoprojects``.
    op.execute(
        "ALTER TABLE autoprojects ADD COLUMN folder_id VARCHAR(36) "
        "REFERENCES autoproject_folders(id) ON DELETE SET NULL"
    )
    op.create_index(
        'ix_autoprojects_user_id_folder_id',
        'autoprojects',
        ['user_id', 'folder_id'],
    )


def downgrade() -> None:
    """Drop autoprojects.folder_id and autoproject_folders."""
    op.execute("UPDATE autoprojects SET folder_id = NULL WHERE folder_id IS NOT NULL")
    op.drop_index('ix_autoprojects_user_id_folder_id', table_name='autoprojects')
    op.drop_column('autoprojects', 'folder_id')

    op.drop_index(
        'ix_autoproject_folders_user_id_pinned',
        table_name='autoproject_folders',
    )
    op.drop_index(
        'ix_autoproject_folders_user_id_parent_id',
        table_name='autoproject_folders',
    )
    op.drop_table('autoproject_folders')
