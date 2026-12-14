"""mtr path tracker: tracker state on mtr_series + mtr_path_events (plan §3.5, phase 2).

Revision ID: w8x9y0z1a2b3
Revises: v7w8x9y0z1a2
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "w8x9y0z1a2b3"
down_revision = "v7w8x9y0z1a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mtr_series", sa.Column("tracker_state", JSONB(), nullable=True,
                                          comment="Path-change tracker state (plan §3.3–3.5)"))
    op.add_column("mtr_series", sa.Column("watermark_ms", sa.BigInteger(), nullable=True,
                                          comment="@timestamp of the last run the tracker processed"))
    op.add_column("mtr_series", sa.Column("watermark_run_id", sa.String(length=32), nullable=True,
                                          comment="run_id of the last run the tracker processed"))
    op.create_table(
        "mtr_path_events",
        sa.Column("id", UUID(as_uuid=False), primary_key=True),
        sa.Column("series_id", UUID(as_uuid=False),
                  sa.ForeignKey("mtr_series.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False, comment="change | flapping"),
        sa.Column("level", sa.String(length=4), nullable=False, comment="comparison level"),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False,
                  comment="first run of the new path / first switch"),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True,
                  comment="run that confirmed the change (K-th)"),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True,
                  comment="next confirmed change / flapping cleared"),
        sa.Column("first_run_id", sa.String(length=32), nullable=True),
        sa.Column("confirm_run_id", sa.String(length=32), nullable=True),
        sa.Column("from_path", JSONB(), nullable=True, comment="hop IPs before"),
        sa.Column("to_path", JSONB(), nullable=True, comment="hop IPs after"),
        sa.Column("diverge_hop", sa.Integer(), nullable=True),
        sa.Column("changed_hops", JSONB(), nullable=True),
        sa.Column("from_as_path", sa.String(length=255), nullable=True),
        sa.Column("to_as_path", sa.String(length=255), nullable=True),
        sa.Column("asn_changed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("from_isp", sa.String(length=64), nullable=True),
        sa.Column("to_isp", sa.String(length=64), nullable=True),
        sa.Column("isp_changed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("switches", sa.Integer(), nullable=True,
                  comment="flapping: switches in the 30-min window when it started"),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_mtr_path_events_series_detected", "mtr_path_events", ["series_id", "detected_at"])


def downgrade() -> None:
    op.drop_index("ix_mtr_path_events_series_detected", table_name="mtr_path_events")
    op.drop_table("mtr_path_events")
    op.drop_column("mtr_series", "watermark_run_id")
    op.drop_column("mtr_series", "watermark_ms")
    op.drop_column("mtr_series", "tracker_state")
