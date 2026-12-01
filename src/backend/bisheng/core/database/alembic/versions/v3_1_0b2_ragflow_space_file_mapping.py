"""Add ragflow_space_map and ragflow_file_map tables for multi-user RAGFlow integration.

Revision ID: ragflow_space_file_mapping
Revises: f005_linsight_skill_auto_enabled
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

from bisheng.core.database.alembic_helpers.online import index_exists, table_exists
from bisheng.core.database.dialect_helpers import update_time_server_default

revision: str = "ragflow_space_file_mapping"
down_revision: Union[str, Sequence[str], None] = "f005_linsight_skill_auto_enabled"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    if not table_exists("ragflow_space_map"):
        op.create_table(
            "ragflow_space_map",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column("tenant_id", sa.Integer(), nullable=False, server_default=sa.text("1"), comment="Tenant ID"),
            sa.Column("bisheng_knowledge_id", sa.Integer(), nullable=False, comment="BiSheng knowledge.id"),
            sa.Column("ragflow_dataset_id", sa.String(length=64), nullable=False, comment="RAGFlow dataset_id"),
            sa.Column("dataset_name", sa.String(length=255), nullable=True, comment="RAGFlow dataset name snapshot"),
            sa.Column("create_time", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("update_time", sa.DateTime(), nullable=False, server_default=update_time_server_default(conn)),
            sa.UniqueConstraint("bisheng_knowledge_id", name="uk_rf_space_bs_knowledge_id"),
        )
    if not index_exists("ragflow_space_map", "ix_ragflow_space_map_tenant_id"):
        op.create_index("ix_ragflow_space_map_tenant_id", "ragflow_space_map", ["tenant_id"])
    if not index_exists("ragflow_space_map", "ix_ragflow_space_map_ragflow_dataset_id"):
        op.create_index("ix_ragflow_space_map_ragflow_dataset_id", "ragflow_space_map", ["ragflow_dataset_id"])

    if not table_exists("ragflow_file_map"):
        op.create_table(
            "ragflow_file_map",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column("tenant_id", sa.Integer(), nullable=False, server_default=sa.text("1"), comment="Tenant ID"),
            sa.Column("bisheng_knowledge_id", sa.Integer(), nullable=False, comment="BiSheng knowledge.id"),
            sa.Column("bisheng_file_id", sa.Integer(), nullable=False, comment="BiSheng knowledge_file.id"),
            sa.Column("ragflow_dataset_id", sa.String(length=64), nullable=False, comment="RAGFlow dataset_id"),
            sa.Column("ragflow_document_id", sa.String(length=64), nullable=False, comment="RAGFlow document_id"),
            sa.Column("parser_id", sa.String(length=32), nullable=True, comment="RAGFlow chunk_method / parser_id"),
            sa.Column("chunk_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("sync_status", sa.String(length=32), nullable=False, server_default=sa.text("'PENDING'")),
            sa.Column("error_msg", sa.String(length=1024), nullable=True),
            sa.Column("create_time", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("update_time", sa.DateTime(), nullable=False, server_default=update_time_server_default(conn)),
            sa.UniqueConstraint("bisheng_file_id", name="uk_rf_file_bs_file_id"),
        )
    if not index_exists("ragflow_file_map", "ix_ragflow_file_map_tenant_id"):
        op.create_index("ix_ragflow_file_map_tenant_id", "ragflow_file_map", ["tenant_id"])
    if not index_exists("ragflow_file_map", "ix_ragflow_file_map_bisheng_knowledge_id"):
        op.create_index("ix_ragflow_file_map_bisheng_knowledge_id", "ragflow_file_map", ["bisheng_knowledge_id"])
    if not index_exists("ragflow_file_map", "ix_ragflow_file_map_ragflow_dataset_id"):
        op.create_index("ix_ragflow_file_map_ragflow_dataset_id", "ragflow_file_map", ["ragflow_dataset_id"])
    if not index_exists("ragflow_file_map", "ix_ragflow_file_map_ragflow_document_id"):
        op.create_index("ix_ragflow_file_map_ragflow_document_id", "ragflow_file_map", ["ragflow_document_id"])


def downgrade() -> None:
    if table_exists("ragflow_file_map"):
        op.drop_table("ragflow_file_map")
    if table_exists("ragflow_space_map"):
        op.drop_table("ragflow_space_map")
