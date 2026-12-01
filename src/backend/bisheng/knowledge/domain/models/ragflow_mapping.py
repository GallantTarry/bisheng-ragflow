"""Database mapping tables bridging BiSheng Knowledge Spaces/Libraries and RAGFlow Datasets/Documents."""

from __future__ import annotations

from datetime import datetime
import threading

from loguru import logger
from sqlalchemy import Column, DateTime, Integer, String, UniqueConstraint, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Field, col, delete, select

from bisheng.common.models.base import SQLModelSerializable
from bisheng.core.database import (
    get_async_db_session,
    get_sync_db_session,
    sync_get_database_connection,
)
from bisheng.core.database.dialect_helpers import UPDATE_TIME_SERVER_DEFAULT

_tables_ensured = False
_tables_lock = threading.Lock()


class RAGFlowSpaceMapBase(SQLModelSerializable):
    tenant_id: int | None = Field(
        default=None,
        sa_column=Column(Integer, nullable=False, server_default=text("1"), index=True, comment="Tenant ID"),
    )
    bisheng_knowledge_id: int = Field(
        sa_column=Column(Integer, nullable=False, index=True, comment="BiSheng knowledge.id"),
    )
    ragflow_dataset_id: str = Field(
        sa_column=Column(String(64), nullable=False, index=True, comment="RAGFlow dataset_id"),
    )
    dataset_name: str | None = Field(
        default=None,
        sa_column=Column(String(255), nullable=True, comment="RAGFlow dataset name snapshot"),
    )
    create_time: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")),
    )
    update_time: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime, nullable=False, server_default=UPDATE_TIME_SERVER_DEFAULT),
    )


class RAGFlowSpaceMap(RAGFlowSpaceMapBase, table=True):
    __tablename__ = "ragflow_space_map"
    __table_args__ = (
        UniqueConstraint("bisheng_knowledge_id", name="uk_rf_space_bs_knowledge_id"),
    )

    id: int | None = Field(default=None, primary_key=True)


class RAGFlowFileMapBase(SQLModelSerializable):
    tenant_id: int | None = Field(
        default=None,
        sa_column=Column(Integer, nullable=False, server_default=text("1"), index=True, comment="Tenant ID"),
    )
    bisheng_knowledge_id: int = Field(
        sa_column=Column(Integer, nullable=False, index=True, comment="BiSheng knowledge.id"),
    )
    bisheng_file_id: int = Field(
        sa_column=Column(Integer, nullable=False, index=True, comment="BiSheng knowledge_file.id"),
    )
    ragflow_dataset_id: str = Field(
        sa_column=Column(String(64), nullable=False, index=True, comment="RAGFlow dataset_id"),
    )
    ragflow_document_id: str = Field(
        sa_column=Column(String(64), nullable=False, index=True, comment="RAGFlow document_id"),
    )
    parser_id: str | None = Field(
        default=None,
        sa_column=Column(String(32), nullable=True, comment="RAGFlow chunk_method / parser_id"),
    )
    chunk_count: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default=text("0"), comment="Parsed chunk count"),
    )
    sync_status: str = Field(
        default="PENDING",
        sa_column=Column(String(32), nullable=False, server_default=text("'PENDING'"), comment="Sync state"),
    )
    error_msg: str | None = Field(
        default=None,
        sa_column=Column(String(1024), nullable=True, comment="Last sync/parse error message"),
    )
    create_time: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")),
    )
    update_time: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime, nullable=False, server_default=UPDATE_TIME_SERVER_DEFAULT),
    )


class RAGFlowFileMap(RAGFlowFileMapBase, table=True):
    __tablename__ = "ragflow_file_map"
    __table_args__ = (
        UniqueConstraint("bisheng_file_id", name="uk_rf_file_bs_file_id"),
    )

    id: int | None = Field(default=None, primary_key=True)


class RAGFlowMapDao:
    """Sync + Async DAO for RAGFlow space and file mapping tables."""

    @staticmethod
    def ensure_tables_sync() -> None:
        """Idempotently ensure mapping tables exist even in hot-mounted containers."""
        global _tables_ensured
        if _tables_ensured:
            return
        with _tables_lock:
            if _tables_ensured:
                return
            try:
                conn_mgr = sync_get_database_connection()
                SQLModelSerializable.metadata.create_all(
                    conn_mgr.engine,
                    tables=[RAGFlowSpaceMap.__table__, RAGFlowFileMap.__table__],
                    checkfirst=True,
                )
                _tables_ensured = True
            except Exception as exc:
                logger.debug(f"RAGFlowMapDao.ensure_tables_sync skipped or deferred: {exc}")

    # ──────────────────────── Space Map (Sync) ────────────────────────

    @classmethod
    def get_space_map_sync(cls, bisheng_knowledge_id: int) -> RAGFlowSpaceMap | None:
        cls.ensure_tables_sync()
        with get_sync_db_session() as session:
            stmt = select(RAGFlowSpaceMap).where(RAGFlowSpaceMap.bisheng_knowledge_id == int(bisheng_knowledge_id))
            return session.exec(stmt).first()

    @classmethod
    def get_space_maps_sync(cls, bisheng_knowledge_ids: list[int]) -> dict[int, str]:
        if not bisheng_knowledge_ids:
            return {}
        cls.ensure_tables_sync()
        ids = [int(x) for x in bisheng_knowledge_ids]
        with get_sync_db_session() as session:
            stmt = select(RAGFlowSpaceMap).where(col(RAGFlowSpaceMap.bisheng_knowledge_id).in_(ids))
            rows = session.exec(stmt).all()
            return {row.bisheng_knowledge_id: row.ragflow_dataset_id for row in rows}

    @classmethod
    def upsert_space_map_sync(
        cls,
        *,
        bisheng_knowledge_id: int,
        ragflow_dataset_id: str,
        dataset_name: str | None = None,
        tenant_id: int | None = None,
    ) -> tuple[RAGFlowSpaceMap, bool]:
        """Insert or return existing space mapping.

        Returns ``(row, created_new)``. If another worker raced to insert first,
        ``created_new`` is ``False`` and the winning row is returned so the caller
        can clean up its redundant RAGFlow dataset if needed.
        """
        cls.ensure_tables_sync()
        existing = cls.get_space_map_sync(bisheng_knowledge_id)
        if existing is not None:
            return existing, False
        row = RAGFlowSpaceMap(
            tenant_id=tenant_id or 1,
            bisheng_knowledge_id=int(bisheng_knowledge_id),
            ragflow_dataset_id=ragflow_dataset_id,
            dataset_name=(dataset_name or "")[:255] or None,
        )
        try:
            with get_sync_db_session() as session:
                session.add(row)
                session.commit()
                session.refresh(row)
                return row, True
        except IntegrityError:
            winner = cls.get_space_map_sync(bisheng_knowledge_id)
            if winner is not None:
                return winner, False
            raise

    @classmethod
    def delete_space_map_sync(cls, bisheng_knowledge_id: int) -> None:
        cls.ensure_tables_sync()
        with get_sync_db_session() as session:
            session.exec(delete(RAGFlowFileMap).where(RAGFlowFileMap.bisheng_knowledge_id == int(bisheng_knowledge_id)))
            session.exec(
                delete(RAGFlowSpaceMap).where(RAGFlowSpaceMap.bisheng_knowledge_id == int(bisheng_knowledge_id))
            )
            session.commit()

    @classmethod
    def purge_stale_dataset_map_sync(cls, stale_dataset_id: str) -> None:
        """Remove space/file mappings pointing to a dataset manually deleted in RAGFlow (race-safe)."""
        if not stale_dataset_id:
            return
        cls.ensure_tables_sync()
        with get_sync_db_session() as session:
            session.exec(delete(RAGFlowFileMap).where(RAGFlowFileMap.ragflow_dataset_id == str(stale_dataset_id)))
            session.exec(delete(RAGFlowSpaceMap).where(RAGFlowSpaceMap.ragflow_dataset_id == str(stale_dataset_id)))
            session.commit()

    # ──────────────────────── Space Map (Async) ───────────────────────

    @classmethod
    async def aget_space_map(cls, bisheng_knowledge_id: int) -> RAGFlowSpaceMap | None:
        cls.ensure_tables_sync()
        async with get_async_db_session() as session:
            stmt = select(RAGFlowSpaceMap).where(RAGFlowSpaceMap.bisheng_knowledge_id == int(bisheng_knowledge_id))
            res = await session.exec(stmt)
            return res.first()

    @classmethod
    async def aget_space_maps(cls, bisheng_knowledge_ids: list[int]) -> dict[int, str]:
        if not bisheng_knowledge_ids:
            return {}
        cls.ensure_tables_sync()
        ids = [int(x) for x in bisheng_knowledge_ids]
        async with get_async_db_session() as session:
            stmt = select(RAGFlowSpaceMap).where(col(RAGFlowSpaceMap.bisheng_knowledge_id).in_(ids))
            res = await session.exec(stmt)
            rows = res.all()
            return {row.bisheng_knowledge_id: row.ragflow_dataset_id for row in rows}

    @classmethod
    async def aupsert_space_map(
        cls,
        *,
        bisheng_knowledge_id: int,
        ragflow_dataset_id: str,
        dataset_name: str | None = None,
        tenant_id: int | None = None,
    ) -> tuple[RAGFlowSpaceMap, bool]:
        cls.ensure_tables_sync()
        existing = await cls.aget_space_map(bisheng_knowledge_id)
        if existing is not None:
            return existing, False
        row = RAGFlowSpaceMap(
            tenant_id=tenant_id or 1,
            bisheng_knowledge_id=int(bisheng_knowledge_id),
            ragflow_dataset_id=ragflow_dataset_id,
            dataset_name=(dataset_name or "")[:255] or None,
        )
        try:
            async with get_async_db_session() as session:
                session.add(row)
                await session.commit()
                await session.refresh(row)
                return row, True
        except IntegrityError:
            winner = await cls.aget_space_map(bisheng_knowledge_id)
            if winner is not None:
                return winner, False
            raise

    @classmethod
    async def adelete_space_map(cls, bisheng_knowledge_id: int) -> None:
        cls.ensure_tables_sync()
        async with get_async_db_session() as session:
            await session.exec(
                delete(RAGFlowFileMap).where(RAGFlowFileMap.bisheng_knowledge_id == int(bisheng_knowledge_id))
            )
            await session.exec(
                delete(RAGFlowSpaceMap).where(RAGFlowSpaceMap.bisheng_knowledge_id == int(bisheng_knowledge_id))
            )
            await session.commit()

    @classmethod
    async def apurge_stale_dataset_map(cls, stale_dataset_id: str) -> None:
        """Async removal of space/file mappings pointing to a dataset manually deleted in RAGFlow."""
        if not stale_dataset_id:
            return
        cls.ensure_tables_sync()
        async with get_async_db_session() as session:
            await session.exec(delete(RAGFlowFileMap).where(RAGFlowFileMap.ragflow_dataset_id == str(stale_dataset_id)))
            await session.exec(
                delete(RAGFlowSpaceMap).where(RAGFlowSpaceMap.ragflow_dataset_id == str(stale_dataset_id))
            )
            await session.commit()

    # ──────────────────────── File Map (Sync) ─────────────────────────

    @classmethod
    def get_file_map_sync(cls, bisheng_file_id: int) -> RAGFlowFileMap | None:
        cls.ensure_tables_sync()
        with get_sync_db_session() as session:
            stmt = select(RAGFlowFileMap).where(RAGFlowFileMap.bisheng_file_id == int(bisheng_file_id))
            return session.exec(stmt).first()

    @classmethod
    def get_file_maps_by_file_ids_sync(cls, bisheng_file_ids: list[int]) -> list[RAGFlowFileMap]:
        if not bisheng_file_ids:
            return []
        cls.ensure_tables_sync()
        ids = [int(x) for x in bisheng_file_ids]
        with get_sync_db_session() as session:
            rows: list[RAGFlowFileMap] = []
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                stmt = select(RAGFlowFileMap).where(col(RAGFlowFileMap.bisheng_file_id).in_(batch))
                rows.extend(session.exec(stmt).all())
            return rows

    @classmethod
    def get_reverse_file_map_sync(cls, ragflow_document_ids: list[str]) -> dict[str, int]:
        """Map ``ragflow_document_id -> bisheng_file_id`` for retrieved chunk hydration."""
        if not ragflow_document_ids:
            return {}
        cls.ensure_tables_sync()
        doc_ids = list({str(x) for x in ragflow_document_ids if x})
        if not doc_ids:
            return {}
        with get_sync_db_session() as session:
            mapping: dict[str, int] = {}
            for start in range(0, len(doc_ids), 500):
                batch = doc_ids[start : start + 500]
                stmt = select(RAGFlowFileMap).where(col(RAGFlowFileMap.ragflow_document_id).in_(batch))
                for row in session.exec(stmt).all():
                    mapping[row.ragflow_document_id] = row.bisheng_file_id
            return mapping

    @classmethod
    def save_file_map_sync(
        cls,
        *,
        bisheng_knowledge_id: int,
        bisheng_file_id: int,
        ragflow_dataset_id: str,
        ragflow_document_id: str,
        parser_id: str | None = None,
        chunk_count: int = 0,
        sync_status: str = "UPLOADED",
        error_msg: str | None = None,
        tenant_id: int | None = None,
    ) -> RAGFlowFileMap:
        cls.ensure_tables_sync()
        trimmed_err = error_msg[:1024] if error_msg else None
        with get_sync_db_session() as session:
            stmt = select(RAGFlowFileMap).where(RAGFlowFileMap.bisheng_file_id == int(bisheng_file_id))
            row = session.exec(stmt).first()
            if row is None:
                row = RAGFlowFileMap(
                    tenant_id=tenant_id or 1,
                    bisheng_knowledge_id=int(bisheng_knowledge_id),
                    bisheng_file_id=int(bisheng_file_id),
                    ragflow_dataset_id=ragflow_dataset_id,
                    ragflow_document_id=ragflow_document_id,
                    parser_id=parser_id,
                    chunk_count=chunk_count,
                    sync_status=sync_status,
                    error_msg=trimmed_err,
                )
                session.add(row)
            else:
                row.bisheng_knowledge_id = int(bisheng_knowledge_id)
                row.ragflow_dataset_id = ragflow_dataset_id
                row.ragflow_document_id = ragflow_document_id
                if parser_id is not None:
                    row.parser_id = parser_id
                row.chunk_count = chunk_count
                row.sync_status = sync_status
                row.error_msg = trimmed_err
                session.add(row)
            session.commit()
            session.refresh(row)
            return row

    @classmethod
    def update_file_sync_status_sync(
        cls,
        bisheng_file_id: int,
        *,
        sync_status: str,
        chunk_count: int | None = None,
        error_msg: str | None = None,
    ) -> None:
        cls.ensure_tables_sync()
        with get_sync_db_session() as session:
            stmt = select(RAGFlowFileMap).where(RAGFlowFileMap.bisheng_file_id == int(bisheng_file_id))
            row = session.exec(stmt).first()
            if row is None:
                return
            row.sync_status = sync_status
            if chunk_count is not None:
                row.chunk_count = int(chunk_count)
            row.error_msg = error_msg[:1024] if error_msg else None
            session.add(row)
            session.commit()

    @classmethod
    def delete_file_maps_sync(cls, bisheng_file_ids: list[int]) -> None:
        if not bisheng_file_ids:
            return
        cls.ensure_tables_sync()
        ids = [int(x) for x in bisheng_file_ids]
        with get_sync_db_session() as session:
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                session.exec(delete(RAGFlowFileMap).where(col(RAGFlowFileMap.bisheng_file_id).in_(batch)))
            session.commit()

    # ──────────────────────── File Map (Async) ────────────────────────

    @classmethod
    async def aget_file_maps_by_file_ids(cls, bisheng_file_ids: list[int]) -> list[RAGFlowFileMap]:
        if not bisheng_file_ids:
            return []
        cls.ensure_tables_sync()
        ids = [int(x) for x in bisheng_file_ids]
        async with get_async_db_session() as session:
            rows: list[RAGFlowFileMap] = []
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                stmt = select(RAGFlowFileMap).where(col(RAGFlowFileMap.bisheng_file_id).in_(batch))
                res = await session.exec(stmt)
                rows.extend(res.all())
            return rows

    @classmethod
    async def aget_file_maps_by_knowledge_id(cls, bisheng_knowledge_id: int) -> list[RAGFlowFileMap]:
        cls.ensure_tables_sync()
        async with get_async_db_session() as session:
            stmt = select(RAGFlowFileMap).where(RAGFlowFileMap.bisheng_knowledge_id == int(bisheng_knowledge_id))
            res = await session.exec(stmt)
            return list(res.all())

    @classmethod
    async def aget_reverse_file_map(cls, ragflow_document_ids: list[str]) -> dict[str, int]:
        if not ragflow_document_ids:
            return {}
        cls.ensure_tables_sync()
        doc_ids = list({str(x) for x in ragflow_document_ids if x})
        if not doc_ids:
            return {}
        async with get_async_db_session() as session:
            mapping: dict[str, int] = {}
            for start in range(0, len(doc_ids), 500):
                batch = doc_ids[start : start + 500]
                stmt = select(RAGFlowFileMap).where(col(RAGFlowFileMap.ragflow_document_id).in_(batch))
                res = await session.exec(stmt)
                for row in res.all():
                    mapping[row.ragflow_document_id] = row.bisheng_file_id
            return mapping

    @classmethod
    async def adelete_file_maps(cls, bisheng_file_ids: list[int]) -> None:
        if not bisheng_file_ids:
            return
        cls.ensure_tables_sync()
        ids = [int(x) for x in bisheng_file_ids]
        async with get_async_db_session() as session:
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                await session.exec(delete(RAGFlowFileMap).where(col(RAGFlowFileMap.bisheng_file_id).in_(batch)))
            await session.commit()
