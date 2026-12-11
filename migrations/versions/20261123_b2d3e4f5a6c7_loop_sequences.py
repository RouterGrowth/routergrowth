"""Sequence loops: a loop's kind and steps, and each person's place in the sequence (app/sequences.py)."""
import sqlalchemy as sa
from alembic import op

revision = "b2d3e4f5a6c7"
down_revision = "a1c2e3f4b5d6"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    have = {c["name"] for c in inspector.get_columns("loops")}
    if "kind" not in have:
        op.add_column("loops", sa.Column("kind", sa.String(), nullable=True))
    if "sequence" not in have:
        op.add_column("loops", sa.Column("sequence", sa.JSON(), nullable=True))
    if "sequence_contacts" in set(inspector.get_table_names()):
        return
    op.create_table(
        "sequence_contacts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("loop_id", sa.String(), sa.ForeignKey("loops.id"), nullable=False),
        sa.Column("organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("row_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("next_at", TS, nullable=True),
        sa.Column("give_up_at", TS, nullable=True),
        sa.Column("send_at", TS, nullable=True),
        sa.Column("pending", sa.JSON(), nullable=True),
        sa.Column("email", sa.String(), nullable=True),
        sa.Column("linkedin", sa.String(), nullable=True),
        sa.Column("provider_id", sa.String(), nullable=True),
        sa.Column("chat_id", sa.String(), nullable=True),
        sa.Column("thread_id", sa.String(), nullable=True),
        sa.Column("profile", sa.JSON(), nullable=True),
        sa.Column("history", sa.JSON(), nullable=False),
        sa.Column("accepted_at", TS, nullable=True),
        sa.Column("replied_at", TS, nullable=True),
        sa.Column("stop_reason", sa.String(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("loop_id", "row_id"),
    )
    op.create_index("ix_sequence_contacts_loop_id", "sequence_contacts", ["loop_id"])
    op.create_index("ix_sequence_contacts_organization_id", "sequence_contacts", ["organization_id"])
    op.create_index("ix_sequence_contacts_loop_status", "sequence_contacts", ["loop_id", "status"])
    op.create_index("ix_sequence_contacts_queued", "sequence_contacts", ["status", "send_at"])


def downgrade():
    op.drop_table("sequence_contacts")
    op.drop_column("loops", "sequence")
    op.drop_column("loops", "kind")
