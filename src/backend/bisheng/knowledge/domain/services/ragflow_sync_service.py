"""Lifecycle synchronization & file-level permission-scoped retrieval service for RAGFlow."""

from __future__ import annotations

from collections import defaultdict
import os
import re
import tempfile
import time
import uuid
from typing import Any

from langchain_core.documents import Document
from loguru import logger

from bisheng.common.errcode.knowledge import KnowledgeFileEmptyError
from bisheng.knowledge.domain.models.knowledge import Knowledge
from bisheng.knowledge.domain.models.knowledge_file import KnowledgeFile, KnowledgeFileDao
from bisheng.knowledge.domain.models.ragflow_mapping import RAGFlowMapDao
from bisheng.knowledge.domain.repositories.processing_fence_repository import ProcessingCancelled
from bisheng.knowledge.rag.ragflow_client import (
    RAGFlowClient,
    RAGFlowDatasetNotFoundError,
    infer_ragflow_parser_id,
    is_ragflow_enabled,
)
from bisheng.utils.file import download_minio_file

_UNSAFE_NAME_CHARS = re.compile(r"[^\w\u4e00-\u9fff\-]+")


def _build_dataset_name(knowledge: Knowledge, suffix: str = "") -> str:
    raw_name = _UNSAFE_NAME_CHARS.sub("_", (knowledge.name or "space").strip()).strip("_") or "space"
    tenant_id = getattr(knowledge, "tenant_id", None) or 1
    base = f"bs_t{tenant_id}_k{knowledge.id}_{raw_name[:60]}"
    return f"{base}_{suffix}" if suffix else base


class RAGFlowSyncService:
    """Orchestrates automatic dataset creation, silent document upload/parsing, deletion, and whitelist search."""

    # ──────────────────────── Dataset Provisioning ────────────────────────

    @classmethod
    def ensure_space_dataset_sync(cls, knowledge: Knowledge) -> str:
        """Ensure BiSheng Knowledge / Space has a corresponding RAGFlow dataset_id (idempotent & race-safe)."""
        env_map = RAGFlowClient.static_env_dataset_map()
        if str(knowledge.id) in env_map:
            return env_map[str(knowledge.id)]

        existing = RAGFlowMapDao.get_space_map_sync(knowledge.id)
        if existing is not None:
            return existing.ragflow_dataset_id

        client = RAGFlowClient()
        ds_name = _build_dataset_name(knowledge)
        try:
            dataset_id = client.create_dataset_sync(ds_name)
        except Exception:
            # Retry once with random suffix in case dataset name collided in RAGFlow
            ds_name = _build_dataset_name(knowledge, suffix=uuid.uuid4().hex[:6])
            dataset_id = client.create_dataset_sync(ds_name)

        row, created_new = RAGFlowMapDao.upsert_space_map_sync(
            bisheng_knowledge_id=knowledge.id,
            ragflow_dataset_id=dataset_id,
            dataset_name=ds_name,
            tenant_id=getattr(knowledge, "tenant_id", None) or 1,
        )
        if not created_new and row.ragflow_dataset_id != dataset_id:
            # Lost concurrent race: clean up redundant dataset on RAGFlow
            try:
                client.delete_datasets_sync([dataset_id])
            except Exception as exc:
                logger.warning(f"Failed to clean up raced RAGFlow dataset {dataset_id}: {exc}")
        logger.info(
            f"RAGFlow dataset ready: bisheng_knowledge_id={knowledge.id} -> ragflow_dataset_id={row.ragflow_dataset_id}"
        )
        return row.ragflow_dataset_id

    @classmethod
    async def aensure_space_dataset(cls, knowledge: Knowledge) -> str:
        env_map = RAGFlowClient.static_env_dataset_map()
        if str(knowledge.id) in env_map:
            return env_map[str(knowledge.id)]

        existing = await RAGFlowMapDao.aget_space_map(knowledge.id)
        if existing is not None:
            return existing.ragflow_dataset_id

        client = RAGFlowClient()
        ds_name = _build_dataset_name(knowledge)
        try:
            dataset_id = await client.acreate_dataset(ds_name)
        except Exception:
            ds_name = _build_dataset_name(knowledge, suffix=uuid.uuid4().hex[:6])
            dataset_id = await client.acreate_dataset(ds_name)

        row, created_new = await RAGFlowMapDao.aupsert_space_map(
            bisheng_knowledge_id=knowledge.id,
            ragflow_dataset_id=dataset_id,
            dataset_name=ds_name,
            tenant_id=getattr(knowledge, "tenant_id", None) or 1,
        )
        if not created_new and row.ragflow_dataset_id != dataset_id:
            try:
                await client.adelete_datasets([dataset_id])
            except Exception as exc:
                logger.warning(f"Failed to clean up raced RAGFlow dataset {dataset_id}: {exc}")
        logger.info(
            f"RAGFlow dataset ready: bisheng_knowledge_id={knowledge.id} -> ragflow_dataset_id={row.ragflow_dataset_id}"
        )
        return row.ragflow_dataset_id

    # ──────────────────────── Silent Upload + Parse + Poll ────────────────────────

    @classmethod
    def ingest_file_to_ragflow_sync(
        cls,
        knowledge: Knowledge,
        db_file: KnowledgeFile,
        *,
        guard: Any = None,
    ) -> int:
        """Download source file from BiSheng MinIO, push to RAGFlow, trigger parsing, and poll until completion.

        Returns the parsed ``chunk_count``. Raises ``KnowledgeFileEmptyError`` if 0 chunks were produced,
        or ``RuntimeError`` on RAGFlow parse failure.
        """
        dataset_id = cls.ensure_space_dataset_sync(knowledge)
        client = RAGFlowClient()

        # Clean up any previous RAGFlow document for this file (e.g. retry / reprocess)
        old_map = RAGFlowMapDao.get_file_map_sync(db_file.id)
        if old_map and old_map.ragflow_document_id:
            try:
                client.delete_documents_sync(old_map.ragflow_dataset_id, [old_map.ragflow_document_id])
            except Exception as exc:
                logger.warning(f"Failed to remove previous RAGFlow doc {old_map.ragflow_document_id}: {exc}")

        if guard is not None:
            guard.checkpoint()

        with tempfile.TemporaryDirectory() as tmp_dir:
            local_file_path, _ = download_minio_file(
                object_name=db_file.object_name,
                root_dir=tmp_dir,
                calc_sha256=False,
            )
            with open(local_file_path, "rb") as f:
                file_bytes = f.read()

        file_size_mb = len(file_bytes) / (1024 * 1024)
        parser_id = infer_ragflow_parser_id(db_file.file_name)

        try:
            ragflow_doc_id = client.upload_document_sync(
                dataset_id=dataset_id,
                file_name=db_file.file_name,
                file_bytes=file_bytes,
            )
        except RAGFlowDatasetNotFoundError:
            if str(knowledge.id) in RAGFlowClient.static_env_dataset_map():
                raise
            logger.warning(
                f"RAGFlow dataset {dataset_id} was manually deleted on RAGFlow; "
                f"auto-rebuilding dataset for bisheng_knowledge_id={knowledge.id}"
            )
            RAGFlowMapDao.purge_stale_dataset_map_sync(dataset_id)
            dataset_id = cls.ensure_space_dataset_sync(knowledge)
            ragflow_doc_id = client.upload_document_sync(
                dataset_id=dataset_id,
                file_name=db_file.file_name,
                file_bytes=file_bytes,
            )
        RAGFlowMapDao.save_file_map_sync(
            bisheng_knowledge_id=knowledge.id,
            bisheng_file_id=db_file.id,
            ragflow_dataset_id=dataset_id,
            ragflow_document_id=ragflow_doc_id,
            parser_id=parser_id,
            chunk_count=0,
            sync_status="UPLOADED",
            tenant_id=getattr(db_file, "tenant_id", None) or getattr(knowledge, "tenant_id", None) or 1,
        )

        try:
            client.update_document_parser_sync(dataset_id, ragflow_doc_id, parser_id)
            client.parse_documents_sync(dataset_id, [ragflow_doc_id])
            RAGFlowMapDao.update_file_sync_status_sync(db_file.id, sync_status="RUNNING")

            configured_timeout = int(os.getenv("RAGFLOW_PARSE_TIMEOUT", "0") or "0")
            max_wait_seconds = configured_timeout or min(max(600, int(file_size_mb * 30) + 120), 7200)
            poll_interval = max(1.0, float(os.getenv("RAGFLOW_POLL_INTERVAL", "3.0") or "3.0"))

            deadline = time.monotonic() + max_wait_seconds
            consecutive_poll_errors = 0
            max_consecutive_poll_errors = 10
            while True:
                if guard is not None:
                    guard.checkpoint()
                try:
                    status_info = client.get_document_status_sync(dataset_id, ragflow_doc_id)
                    consecutive_poll_errors = 0
                except Exception as poll_exc:
                    consecutive_poll_errors += 1
                    if consecutive_poll_errors >= max_consecutive_poll_errors or time.monotonic() >= deadline:
                        RAGFlowMapDao.update_file_sync_status_sync(
                            db_file.id,
                            sync_status="FAIL",
                            error_msg=f"RAGFlow status poll failed ({consecutive_poll_errors}x): {poll_exc}"[:500],
                        )
                        raise
                    logger.warning(
                        f"Transient RAGFlow status poll error ({consecutive_poll_errors}/{max_consecutive_poll_errors}) "
                        f"for file_id={db_file.id} doc_id={ragflow_doc_id}: {poll_exc}"
                    )
                    time.sleep(poll_interval)
                    continue
                state = status_info["state"]
                chunk_count = status_info["chunk_count"]
                progress_msg = status_info["progress_msg"]

                if state == "DONE":
                    if chunk_count <= 0:
                        RAGFlowMapDao.update_file_sync_status_sync(
                            db_file.id,
                            sync_status="FAIL",
                            chunk_count=0,
                            error_msg="RAGFlow parsed 0 chunks",
                        )
                        raise KnowledgeFileEmptyError()
                    RAGFlowMapDao.update_file_sync_status_sync(
                        db_file.id,
                        sync_status="DONE",
                        chunk_count=chunk_count,
                    )
                    logger.info(
                        f"RAGFlow parse succeeded: file_id={db_file.id} doc_id={ragflow_doc_id} chunks={chunk_count}"
                    )
                    return chunk_count

                if state == "FAIL":
                    RAGFlowMapDao.update_file_sync_status_sync(
                        db_file.id,
                        sync_status="FAIL",
                        chunk_count=chunk_count,
                        error_msg=progress_msg or "RAGFlow parse failed",
                    )
                    raise RuntimeError(f"RAGFlow parse failed: {progress_msg or 'unknown error'}")

                if time.monotonic() >= deadline:
                    RAGFlowMapDao.update_file_sync_status_sync(
                        db_file.id,
                        sync_status="FAIL",
                        error_msg=f"RAGFlow parse timeout after {max_wait_seconds}s",
                    )
                    raise TimeoutError(f"RAGFlow parse timed out after {max_wait_seconds}s")

                time.sleep(poll_interval)

        except ProcessingCancelled:
            logger.info(f"Cancelling & deleting RAGFlow doc {ragflow_doc_id} for deleted file_id={db_file.id}")
            try:
                client.delete_documents_sync(dataset_id, [ragflow_doc_id])
                RAGFlowMapDao.delete_file_maps_sync([db_file.id])
            except Exception as cleanup_exc:
                logger.warning(f"Cleanup after cancellation failed for doc {ragflow_doc_id}: {cleanup_exc}")
            raise

    # ──────────────────────── Deletion Synchronization ────────────────────────

    @classmethod
    def delete_files_from_ragflow_sync(cls, file_ids: list[int]) -> None:
        if not file_ids or not is_ragflow_enabled():
            return
        rows = RAGFlowMapDao.get_file_maps_by_file_ids_sync(file_ids)
        if not rows:
            return
        grouped: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            if row.ragflow_dataset_id and row.ragflow_document_id:
                grouped[row.ragflow_dataset_id].append(row.ragflow_document_id)
        client = RAGFlowClient()
        for ds_id, doc_ids in grouped.items():
            try:
                client.delete_documents_sync(ds_id, doc_ids)
            except Exception as exc:
                logger.warning(f"Failed deleting RAGFlow docs {doc_ids} in dataset {ds_id}: {exc}")
        RAGFlowMapDao.delete_file_maps_sync(file_ids)

    @classmethod
    async def adelete_files_from_ragflow(cls, file_ids: list[int]) -> None:
        if not file_ids or not is_ragflow_enabled():
            return
        rows = await RAGFlowMapDao.aget_file_maps_by_file_ids(file_ids)
        if not rows:
            return
        grouped: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            if row.ragflow_dataset_id and row.ragflow_document_id:
                grouped[row.ragflow_dataset_id].append(row.ragflow_document_id)
        client = RAGFlowClient()
        for ds_id, doc_ids in grouped.items():
            try:
                await client.adelete_documents(ds_id, doc_ids)
            except Exception as exc:
                logger.warning(f"Failed deleting RAGFlow docs {doc_ids} in dataset {ds_id}: {exc}")
        await RAGFlowMapDao.adelete_file_maps(file_ids)

    @classmethod
    async def adelete_space_from_ragflow(
        cls,
        knowledge_id: int,
        *,
        file_ids: list[int] | None = None,
        delete_whole_dataset: bool = False,
        clear_all_files: bool = False,
    ) -> None:
        """Clean up RAGFlow documents or whole dataset during space/library deletion or clear."""
        if not is_ragflow_enabled():
            return
        client = RAGFlowClient()
        if delete_whole_dataset:
            space_map = await RAGFlowMapDao.aget_space_map(knowledge_id)
            env_map = RAGFlowClient.static_env_dataset_map()
            # Never drop a shared static env-mapped dataset; only drop dynamically owned datasets
            if space_map and str(knowledge_id) not in env_map:
                await client.adelete_datasets([space_map.ragflow_dataset_id])
            await RAGFlowMapDao.adelete_space_map(knowledge_id)
            return

        if clear_all_files:
            rows = await RAGFlowMapDao.aget_file_maps_by_knowledge_id(knowledge_id)
            if rows:
                await cls.adelete_files_from_ragflow([r.bisheng_file_id for r in rows])
            return

        if file_ids:
            await cls.adelete_files_from_ragflow(file_ids)

    @classmethod
    def delete_space_from_ragflow_sync(
        cls,
        knowledge_id: int,
        *,
        delete_whole_dataset: bool = False,
        clear_all_files: bool = False,
    ) -> None:
        if not is_ragflow_enabled():
            return
        client = RAGFlowClient()
        if delete_whole_dataset:
            space_map = RAGFlowMapDao.get_space_map_sync(knowledge_id)
            env_map = RAGFlowClient.static_env_dataset_map()
            if space_map and str(knowledge_id) not in env_map:
                try:
                    client.delete_datasets_sync([space_map.ragflow_dataset_id])
                except Exception as exc:
                    logger.warning(f"Failed deleting RAGFlow dataset {space_map.ragflow_dataset_id}: {exc}")
            RAGFlowMapDao.delete_space_map_sync(knowledge_id)
            return

        if clear_all_files:
            space_map = RAGFlowMapDao.get_space_map_sync(knowledge_id)
            if space_map:
                from sqlmodel import select
                from bisheng.core.database import get_sync_db_session
                from bisheng.knowledge.domain.models.ragflow_mapping import RAGFlowFileMap

                with get_sync_db_session() as session:
                    rows = session.exec(
                        select(RAGFlowFileMap).where(RAGFlowFileMap.bisheng_knowledge_id == int(knowledge_id))
                    ).all()
                if rows:
                    cls.delete_files_from_ragflow_sync([r.bisheng_file_id for r in rows])

    # ──────────────────────── Permission-Scoped Retrieval ────────────────────────

    @classmethod
    def retrieve_with_whitelist_sync(
        cls,
        *,
        question: str,
        knowledge_ids: list[int],
        allowed_file_ids: list[int] | None,
        strict_file_whitelist: bool,
        max_content: int = 15000,
        vector_weight: float = 0.5,
        keyword_weight: float = 0.5,
        similarity_threshold: float = 0.2,
        page_size: int = 30,
    ) -> list[Document]:
        """Sync whitelist-enforced RAGFlow retrieval.

        - When ``strict_file_whitelist=True`` (e.g. Knowledge Space or metadata-filtered KB):
          ``allowed_file_ids`` is authoritative. Empty ``allowed_file_ids`` or zero mapped
          RAGFlow documents immediately returns ``[]`` — NEVER widens to dataset-level search!
        - When ``strict_file_whitelist=False`` (e.g. whole-library Document KB without file filter):
          retrieves across mapped ``dataset_ids`` (supporting both dynamic DB map and legacy static env map).
        """
        if not question or not knowledge_ids:
            return []

        total_w = vector_weight + keyword_weight
        vec_sim_weight = (vector_weight / total_w) if total_w > 0 else 0.3

        dataset_ids: list[str] = []
        document_ids: list[str] | None = None
        reverse_file_map: dict[str, int] = {}
        file_name_map: dict[int, str] = {}
        ds_to_kb: dict[str, int] = {}

        # Build dataset -> knowledge reverse lookup
        env_map = RAGFlowClient.static_env_dataset_map()
        db_space_map = RAGFlowMapDao.get_space_maps_sync(knowledge_ids)
        for kid in knowledge_ids:
            ds_id = env_map.get(str(kid)) or db_space_map.get(int(kid))
            if ds_id:
                ds_to_kb[ds_id] = int(kid)

        if strict_file_whitelist:
            if not allowed_file_ids:
                return []
            file_maps = RAGFlowMapDao.get_file_maps_by_file_ids_sync(allowed_file_ids)
            if not file_maps:
                return []
            doc_id_list: list[str] = []
            ds_set: list[str] = []
            mapped_bs_ids: list[int] = []
            for fm in file_maps:
                if fm.ragflow_document_id:
                    doc_id_list.append(fm.ragflow_document_id)
                    reverse_file_map[fm.ragflow_document_id] = fm.bisheng_file_id
                    mapped_bs_ids.append(fm.bisheng_file_id)
                if fm.ragflow_dataset_id and fm.ragflow_dataset_id not in ds_set:
                    ds_set.append(fm.ragflow_dataset_id)
                    ds_to_kb.setdefault(fm.ragflow_dataset_id, fm.bisheng_knowledge_id)
            if not doc_id_list:
                return []
            dataset_ids = ds_set
            document_ids = doc_id_list
            try:
                kf_rows = KnowledgeFileDao.get_file_by_ids(mapped_bs_ids)
                file_name_map = {f.id: f.file_name for f in kf_rows}
            except Exception:
                pass
        else:
            dataset_ids = list(ds_to_kb.keys())
            if not dataset_ids:
                return []

        client = RAGFlowClient()
        try:
            hits = client.retrieve_sync(
                question=question,
                dataset_ids=dataset_ids,
                document_ids=document_ids,
                top_k=1024,
                page_size=page_size,
                similarity_threshold=similarity_threshold,
                vector_similarity_weight=vec_sim_weight,
                reverse_file_map=reverse_file_map,
                file_name_map=file_name_map,
                dataset_to_knowledge_map=ds_to_kb,
            )
        except RAGFlowDatasetNotFoundError as exc:
            logger.warning(f"Stale RAGFlow dataset detected during sync retrieval ({dataset_ids}): {exc}")
            static_ds_ids = set(env_map.values())
            if len(dataset_ids) == 1:
                if dataset_ids[0] not in static_ds_ids:
                    RAGFlowMapDao.purge_stale_dataset_map_sync(dataset_ids[0])
                return []
            hits = []
            for single_ds in dataset_ids:
                scoped_docs = (
                    [fm.ragflow_document_id for fm in file_maps if fm.ragflow_dataset_id == single_ds and fm.ragflow_document_id]
                    if strict_file_whitelist
                    else None
                )
                if strict_file_whitelist and not scoped_docs:
                    continue
                try:
                    hits.extend(
                        client.retrieve_sync(
                            question=question,
                            dataset_ids=[single_ds],
                            document_ids=scoped_docs,
                            top_k=1024,
                            page_size=page_size,
                            similarity_threshold=similarity_threshold,
                            vector_similarity_weight=vec_sim_weight,
                            reverse_file_map=reverse_file_map,
                            file_name_map=file_name_map,
                            dataset_to_knowledge_map=ds_to_kb,
                        )
                    )
                except RAGFlowDatasetNotFoundError:
                    if single_ds not in static_ds_ids:
                        RAGFlowMapDao.purge_stale_dataset_map_sync(single_ds)
            hits.sort(key=lambda item: item[1], reverse=True)

        # Backfill reverse mapping for whole-dataset queries if any docs exist in ragflow_file_map
        if not strict_file_whitelist and hits:
            raw_doc_ids = [str(doc.metadata.get("ragflow_document_id") or "") for doc, _ in hits]
            rev = RAGFlowMapDao.get_reverse_file_map_sync(raw_doc_ids)
            if rev:
                kf_rows = KnowledgeFileDao.get_file_by_ids(list(rev.values()))
                names = {f.id: f.file_name for f in kf_rows}
                for doc, _ in hits:
                    raw_id = str(doc.metadata.get("ragflow_document_id") or "")
                    if raw_id in rev:
                        bs_id = rev[raw_id]
                        doc.metadata["document_id"] = bs_id
                        doc.metadata["file_id"] = bs_id
                        if bs_id in names:
                            doc.metadata["source"] = names[bs_id]
                            doc.metadata["document_name"] = names[bs_id]

        selected: list[Document] = []
        total_len = 0
        for doc, _score in hits:
            content_len = len(doc.page_content or "")
            if selected and max_content > 0 and total_len + content_len > max_content:
                break
            selected.append(doc)
            total_len += content_len
        return selected

    @classmethod
    async def aretrieve_with_whitelist(
        cls,
        *,
        question: str,
        knowledge_ids: list[int],
        allowed_file_ids: list[int] | None,
        strict_file_whitelist: bool,
        max_content: int = 15000,
        vector_weight: float = 0.5,
        keyword_weight: float = 0.5,
        similarity_threshold: float = 0.2,
        page_size: int = 30,
    ) -> list[Document]:
        """Async whitelist-enforced RAGFlow retrieval."""
        if not question or not knowledge_ids:
            return []

        total_w = vector_weight + keyword_weight
        vec_sim_weight = (vector_weight / total_w) if total_w > 0 else 0.3

        dataset_ids: list[str] = []
        document_ids: list[str] | None = None
        reverse_file_map: dict[str, int] = {}
        file_name_map: dict[int, str] = {}
        ds_to_kb: dict[str, int] = {}

        env_map = RAGFlowClient.static_env_dataset_map()
        db_space_map = await RAGFlowMapDao.aget_space_maps(knowledge_ids)
        for kid in knowledge_ids:
            ds_id = env_map.get(str(kid)) or db_space_map.get(int(kid))
            if ds_id:
                ds_to_kb[ds_id] = int(kid)

        if strict_file_whitelist:
            if not allowed_file_ids:
                return []
            file_maps = await RAGFlowMapDao.aget_file_maps_by_file_ids(allowed_file_ids)
            if not file_maps:
                return []
            doc_id_list: list[str] = []
            ds_set: list[str] = []
            mapped_bs_ids: list[int] = []
            for fm in file_maps:
                if fm.ragflow_document_id:
                    doc_id_list.append(fm.ragflow_document_id)
                    reverse_file_map[fm.ragflow_document_id] = fm.bisheng_file_id
                    mapped_bs_ids.append(fm.bisheng_file_id)
                if fm.ragflow_dataset_id and fm.ragflow_dataset_id not in ds_set:
                    ds_set.append(fm.ragflow_dataset_id)
                    ds_to_kb.setdefault(fm.ragflow_dataset_id, fm.bisheng_knowledge_id)
            if not doc_id_list:
                return []
            dataset_ids = ds_set
            document_ids = doc_id_list
            try:
                kf_rows = await KnowledgeFileDao.aget_file_by_ids(mapped_bs_ids)
                file_name_map = {f.id: f.file_name for f in kf_rows}
            except Exception:
                pass
        else:
            dataset_ids = list(ds_to_kb.keys())
            if not dataset_ids:
                return []

        client = RAGFlowClient()
        try:
            hits = await client.aretrieve(
                question=question,
                dataset_ids=dataset_ids,
                document_ids=document_ids,
                top_k=1024,
                page_size=page_size,
                similarity_threshold=similarity_threshold,
                vector_similarity_weight=vec_sim_weight,
                reverse_file_map=reverse_file_map,
                file_name_map=file_name_map,
                dataset_to_knowledge_map=ds_to_kb,
            )
        except RAGFlowDatasetNotFoundError as exc:
            logger.warning(f"Stale RAGFlow dataset detected during async retrieval ({dataset_ids}): {exc}")
            static_ds_ids = set(env_map.values())
            if len(dataset_ids) == 1:
                if dataset_ids[0] not in static_ds_ids:
                    await RAGFlowMapDao.apurge_stale_dataset_map(dataset_ids[0])
                return []
            hits = []
            for single_ds in dataset_ids:
                scoped_docs = (
                    [fm.ragflow_document_id for fm in file_maps if fm.ragflow_dataset_id == single_ds and fm.ragflow_document_id]
                    if strict_file_whitelist
                    else None
                )
                if strict_file_whitelist and not scoped_docs:
                    continue
                try:
                    hits.extend(
                        await client.aretrieve(
                            question=question,
                            dataset_ids=[single_ds],
                            document_ids=scoped_docs,
                            top_k=1024,
                            page_size=page_size,
                            similarity_threshold=similarity_threshold,
                            vector_similarity_weight=vec_sim_weight,
                            reverse_file_map=reverse_file_map,
                            file_name_map=file_name_map,
                            dataset_to_knowledge_map=ds_to_kb,
                        )
                    )
                except RAGFlowDatasetNotFoundError:
                    if single_ds not in static_ds_ids:
                        await RAGFlowMapDao.apurge_stale_dataset_map(single_ds)
            hits.sort(key=lambda item: item[1], reverse=True)

        if not strict_file_whitelist and hits:
            raw_doc_ids = [str(doc.metadata.get("ragflow_document_id") or "") for doc, _ in hits]
            rev = await RAGFlowMapDao.aget_reverse_file_map(raw_doc_ids)
            if rev:
                kf_rows = await KnowledgeFileDao.aget_file_by_ids(list(rev.values()))
                names = {f.id: f.file_name for f in kf_rows}
                for doc, _ in hits:
                    raw_id = str(doc.metadata.get("ragflow_document_id") or "")
                    if raw_id in rev:
                        bs_id = rev[raw_id]
                        doc.metadata["document_id"] = bs_id
                        doc.metadata["file_id"] = bs_id
                        if bs_id in names:
                            doc.metadata["source"] = names[bs_id]
                            doc.metadata["document_name"] = names[bs_id]

        selected: list[Document] = []
        total_len = 0
        for doc, _score in hits:
            content_len = len(doc.page_content or "")
            if selected and max_content > 0 and total_len + content_len > max_content:
                break
            selected.append(doc)
            total_len += content_len
        return selected
