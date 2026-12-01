"""Store the display name supplied by Steam for newly tracked achievements."""

import sqlalchemy as sa
from alembic import op

revision = "0004_steam_achievement_names"
down_revision = "0003_steam_timeline_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("steam_achievement_events", sa.Column("display_name", sa.String(255)))


def downgrade() -> None:
    op.drop_column("steam_achievement_events", "display_name")
