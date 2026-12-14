"""mtr_series: curated MTR Monitor paths (plans/2026-11-25_mtr-path-monitor-plan.md §1.1a).

Config only — runs and hops are read from mtr-network-* in OpenSearch at request time.
Identity is (source_name, label): one targets.json entry on one probe. Tracker state for
path-change detection is added by a later migration (plan §3.5, phase 2).

Revision ID: v7w8x9y0z1a2
Revises: u6v7w8x9y0z1
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "v7w8x9y0z1a2"
down_revision = "u6v7w8x9y0z1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mtr_series",
        sa.Column("id", UUID(as_uuid=False), primary_key=True),
        sa.Column("cluster", sa.String(length=8), nullable=False,
                  comment="OpenSearch cluster the probe writes to: dc | drc"),
        sa.Column("source_name", sa.String(length=128), nullable=False,
                  comment="source.name — the probe machine"),
        sa.Column("source_site", sa.String(length=64), nullable=False,
                  comment="source.site, e.g. Site_FGT_Office"),
        sa.Column("label", sa.String(length=255), nullable=False,
                  comment="target.label — the targets.json entry name"),
        sa.Column("target_name", sa.String(length=253), nullable=False,
                  comment="target.name (IP or DNS name), info only"),
        sa.Column("protocol", sa.String(length=8), nullable=False,
                  comment="probe.protocol: icmp | tcp | udp, info only"),
        sa.Column("port", sa.Integer(), nullable=True, comment="probe.port, info only"),
        sa.Column("tos", sa.Integer(), nullable=True,
                  comment="probe.tos (SD-WAN steering class), info only"),
        sa.Column("source_ip", sa.String(length=45), nullable=True, comment="probe.source_ip, info only"),
        sa.Column("expect_isp", sa.String(length=64), nullable=True,
                  comment="target.expect_isp from targets.json, info only"),
        sa.Column("display_name", sa.String(length=255), nullable=True,
                  comment="Admin-set name; NULL = label"),
        sa.Column("group_name", sa.String(length=64), nullable=True,
                  comment="Admin group; defaults to target.group"),
        sa.Column("expected_down", sa.Boolean(), server_default=sa.text("false"), nullable=False,
                  comment="Known-down path: shown slate, excluded from incident counts"),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_by", UUID(as_uuid=False),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("source_name", "label", name="uq_mtr_series_source_label"),
    )


def downgrade() -> None:
    op.drop_table("mtr_series")
