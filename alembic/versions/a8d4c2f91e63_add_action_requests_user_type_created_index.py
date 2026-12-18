"""add action_requests (user_id, request_type, created_at) index

Revision ID: a8d4c2f91e63
Revises: f3a9d1c7e5b2
Create Date: 2026-12-18 19:20:00.000000

Serves user-scoped action-request history queries filtered by request type
and ordered by created_at (the ``list_my_action_requests`` usage tool).
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a8d4c2f91e63'
down_revision: Union[str, Sequence[str], None] = 'f3a9d1c7e5b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create ix_action_requests_user_type_created index."""
    op.create_index(
        'ix_action_requests_user_type_created',
        'action_requests',
        ['user_id', 'request_type', 'created_at'],
    )


def downgrade() -> None:
    """Drop ix_action_requests_user_type_created index."""
    op.drop_index(
        'ix_action_requests_user_type_created',
        table_name='action_requests',
    )
