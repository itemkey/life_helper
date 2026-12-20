"""Add Secret Santa games and participants."""

from alembic import op
import sqlalchemy as sa


revision: str = "0013_secret_santa"
down_revision: str = "0012_list_view_page"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "santa_games",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("host_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("invite_token", sa.String(32), nullable=False, unique=True),
        sa.Column("round_no", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "santa_members",
        sa.Column("game_id", sa.Integer(), sa.ForeignKey("santa_games.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("recipient_id", sa.BigInteger(), nullable=True),
        sa.Column("notified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint("recipient_id <> user_id", name="not_self"),
        sa.UniqueConstraint("game_id", "recipient_id", name="uq_santa_members_recipient"),
        sa.ForeignKeyConstraint(
            ["game_id", "recipient_id"], ["santa_members.game_id", "santa_members.user_id"]
        ),
    )
    op.create_index("ix_santa_members_user_id", "santa_members", ["user_id"])


def downgrade() -> None:
    op.drop_table("santa_members")
    op.drop_table("santa_games")
