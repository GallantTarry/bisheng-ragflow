"""RAGFlow HTTP v1 client supporting full dataset/document lifecycle and scoped retrieval."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import time
from typing import Any

import httpx
from langchain_core.documents import Document
from loguru import logger

_DONE_STATES = frozenset({"DONE", "COMPLETED", "3"})
_FAIL_STATES = frozenset({"FAIL", "FAILED", "CANCEL", "CANCELLED", "CANCELED", "STOPPED", "4", "2"})
_RUNNING_STATES = frozenset({"UNSTART", "CREATED", "SCHEDULE", "SCHEDULED", "QUEUED", "RUNNING", "STOPPING", "0", "1", "5"})
_RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
_MISSING_RESOURCE_HINTS = (
    "can't find the dataset",
    "cannot find the dataset",
    "dataset not found",
    "resource not found",
    "you don't own the dataset",
    "you do not own the dataset",
    "lacks permission for datasets",
    "doesn't exist",
    "does not exist",
    "document not found",
    "don't own the document",
)


class RAGFlowDatasetNotFoundError(RuntimeError):
    """Raised when a mapped RAGFlow dataset was manually deleted on the RAGFlow side."""


def _is_missing_resource_error(status_code: int, data: dict[str, Any]) -> bool:
    code = data.get("code")
    if status_code == 404 or code == 404:
        return True
    if code is not None and code != 0:
        msg = str(data.get("message") or "").lower()
        return any(hint in msg for hint in _MISSING_RESOURCE_HINTS)
    return False


def is_ragflow_enabled() -> bool:
    """Master switch: ``USE_RAGFLOW=true`` routes parsing & retrieval to internal RAGFlow."""
    return os.getenv("USE_RAGFLOW", "false").strip().lower() == "true"


def infer_ragflow_parser_id(file_name: str | None) -> str:
    """Choose optimal RAGFlow chunk_method / parser_id based on file extension."""
    ext = (file_name or "").rsplit(".", 1)[-1].lower() if file_name and "." in file_name else ""
    if ext in {"xlsx", "xls", "csv", "et"}:
        return "table"
    if ext in {"eml", "msg"}:
        return "email"
    return os.getenv("RAGFLOW_DEFAULT_PARSER_ID", "naive").strip() or "naive"


def normalize_ragflow_run_state(raw_run: Any, progress: Any = None) -> str:
    """Normalize RAGFlow document ``run`` field across versions into RUNNING / DONE / FAIL."""
    val = str(raw_run if raw_run is not None else "").strip().upper()
    if val in _DONE_STATES:
        return "DONE"
    if val in _FAIL_STATES:
        return "FAIL"
    if val in _RUNNING_STATES:
        return "RUNNING"
    try:
        if progress is not None and float(progress) >= 1.0:
            return "DONE"
    except (TypeError, ValueError):
        pass
    return "RUNNING"


class RAGFlowClient:
    """Internal RAGFlow HTTP v1 adapter (supports both sync and async calls)."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 60.0,
    ):
        self.base_url = (base_url or os.getenv("RAGFLOW_BASE_URL", "")).rstrip("/")
        self.api_key = api_key or os.getenv("RAGFLOW_API_KEY", "")
        self.timeout = timeout
        self.auth_headers = {"Authorization": f"Bearer {self.api_key}"}
        self.headers = {**self.auth_headers, "Content-Type": "application/json"}

    def _request_sync(
        self,
        method: str,
        url: str,
        *,
        timeout: float | None = None,
        max_attempts: int = 4,
        **kwargs: Any,
    ) -> httpx.Response:
        """Execute sync HTTP call with automatic retry on transient socket disconnects / 502-504."""
        eff_timeout = timeout if timeout is not None else self.timeout
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                with httpx.Client(timeout=eff_timeout) as client:
                    resp = client.request(method, url, **kwargs)
                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < max_attempts:
                    logger.warning(
                        f"RAGFlow HTTP {resp.status_code} on {method} {url} (attempt {attempt}/{max_attempts}), retrying..."
                    )
                    time.sleep(0.5 * (2 ** (attempt - 1)))
                    continue
                return resp
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt >= max_attempts:
                    raise
                logger.warning(
                    f"RAGFlow transport error on {method} {url} (attempt {attempt}/{max_attempts}): {exc}; retrying..."
                )
                time.sleep(0.5 * (2 ** (attempt - 1)))
        assert last_exc is not None
        raise last_exc

    async def _arequest(
        self,
        method: str,
        url: str,
        *,
        timeout: float | None = None,
        max_attempts: int = 4,
        **kwargs: Any,
    ) -> httpx.Response:
        """Execute async HTTP call with automatic retry on transient socket disconnects / 502-504."""
        eff_timeout = timeout if timeout is not None else self.timeout
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=eff_timeout) as client:
                    resp = await client.request(method, url, **kwargs)
                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < max_attempts:
                    logger.warning(
                        f"RAGFlow async HTTP {resp.status_code} on {method} {url} (attempt {attempt}/{max_attempts}), retrying..."
                    )
                    await asyncio.sleep(0.5 * (2 ** (attempt - 1)))
                    continue
                return resp
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt >= max_attempts:
                    raise
                logger.warning(
                    f"RAGFlow async transport error on {method} {url} (attempt {attempt}/{max_attempts}): {exc}; retrying..."
                )
                await asyncio.sleep(0.5 * (2 ** (attempt - 1)))
        assert last_exc is not None
        raise last_exc

    # ──────────────────────── Static Env Fallback ────────────────────────

    @staticmethod
    def static_env_dataset_map() -> dict[str, str]:
        """Read optional legacy ``RAGFLOW_DATASET_MAP`` JSON env var as high-priority override."""
        raw = (os.getenv("RAGFLOW_DATASET_MAP") or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return {str(k): str(v) for k, v in parsed.items() if v} if isinstance(parsed, dict) else {}
        except Exception as exc:
            logger.warning(f"Invalid RAGFLOW_DATASET_MAP JSON ignored: {exc}")
            return {}

    @classmethod
    def map_knowledge_ids(cls, knowledge_ids: list[int | str]) -> list[str]:
        """Resolve BiSheng knowledge IDs to RAGFlow dataset IDs (env override + DB mapping)."""
        if not knowledge_ids:
            return []
        env_map = cls.static_env_dataset_map()
        int_ids: list[int] = []
        for kid in knowledge_ids:
            if str(kid) not in env_map:
                try:
                    int_ids.append(int(kid))
                except (TypeError, ValueError):
                    continue
        db_map: dict[int, str] = {}
        if int_ids:
            try:
                from bisheng.knowledge.domain.models.ragflow_mapping import RAGFlowMapDao

                db_map = RAGFlowMapDao.get_space_maps_sync(int_ids)
            except Exception as exc:
                logger.warning(f"DB space map lookup failed, falling back to env map only: {exc}")
        resolved: list[str] = []
        for kid in knowledge_ids:
            ds_id = env_map.get(str(kid))
            if not ds_id:
                try:
                    ds_id = db_map.get(int(kid))
                except (TypeError, ValueError):
                    ds_id = None
            if ds_id and ds_id not in resolved:
                resolved.append(ds_id)
        return resolved

    # ──────────────────────── Dataset CRUD ────────────────────────

    @staticmethod
    def _build_v1_dataset_payload(payload: dict[str, Any], chunk_method: str | None) -> dict[str, Any]:
        """Build RAGFlow 1.0+ dataset creation payload (`parse_type=1` + canonical `parser_id`)."""
        v1_payload = {k: v for k, v in payload.items() if k != "chunk_method"}
        v1_payload["parse_type"] = 1
        v1_payload["parser_id"] = "general" if not chunk_method or chunk_method == "naive" else chunk_method
        return v1_payload

    @staticmethod
    def _needs_v1_dataset_retry(status_code: int, data: dict[str, Any]) -> bool:
        if status_code < 400 and data.get("code") == 0:
            return False
        msg = str(data.get("message") or data.get("error") or "").lower()
        return "parse_type" in msg or "parser_id" in msg or "chunk_method" in msg

    def create_dataset_sync(
        self,
        name: str,
        *,
        chunk_method: str | None = None,
        embedding_model: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {"name": name}
        eff_embed = (embedding_model or os.getenv("RAGFLOW_EMBEDDING_MODEL", "")).strip()
        if eff_embed:
            payload["embedding_model"] = eff_embed
        if chunk_method:
            payload["chunk_method"] = chunk_method

        resp = self._request_sync(
            "POST",
            f"{self.base_url}/api/v1/datasets",
            headers=self.headers,
            json=payload,
        )
        data = resp.json() if resp.content else {}
        if self._needs_v1_dataset_retry(resp.status_code, data):
            v1_payload = self._build_v1_dataset_payload(payload, chunk_method)
            resp = self._request_sync(
                "POST",
                f"{self.base_url}/api/v1/datasets",
                headers=self.headers,
                json=v1_payload,
            )
            resp.raise_for_status()
            data = resp.json()
        else:
            resp.raise_for_status()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow create_dataset failed: {data.get('message')}")
        ds_id = (data.get("data") or {}).get("id")
        if not ds_id:
            raise RuntimeError(f"RAGFlow create_dataset returned empty id: {data}")
        return str(ds_id)

    async def acreate_dataset(
        self,
        name: str,
        *,
        chunk_method: str | None = None,
        embedding_model: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {"name": name}
        eff_embed = (embedding_model or os.getenv("RAGFLOW_EMBEDDING_MODEL", "")).strip()
        if eff_embed:
            payload["embedding_model"] = eff_embed
        if chunk_method:
            payload["chunk_method"] = chunk_method

        resp = await self._arequest(
            "POST",
            f"{self.base_url}/api/v1/datasets",
            headers=self.headers,
            json=payload,
        )
        data = resp.json() if resp.content else {}
        if self._needs_v1_dataset_retry(resp.status_code, data):
            v1_payload = self._build_v1_dataset_payload(payload, chunk_method)
            resp = await self._arequest(
                "POST",
                f"{self.base_url}/api/v1/datasets",
                headers=self.headers,
                json=v1_payload,
            )
            resp.raise_for_status()
            data = resp.json()
        else:
            resp.raise_for_status()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow create_dataset failed: {data.get('message')}")
        ds_id = (data.get("data") or {}).get("id")
        if not ds_id:
            raise RuntimeError(f"RAGFlow create_dataset returned empty id: {data}")
        return str(ds_id)

    def delete_datasets_sync(self, dataset_ids: list[str]) -> None:
        ids = [str(x) for x in dataset_ids if x]
        if not ids:
            return
        resp = self._request_sync(
            "DELETE",
            f"{self.base_url}/api/v1/datasets",
            headers=self.headers,
            json={"ids": ids},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") not in (0, 102):  # 102: already absent in some RAGFlow versions
            logger.warning(f"RAGFlow delete_datasets non-zero response: {data}")

    async def adelete_datasets(self, dataset_ids: list[str]) -> None:
        ids = [str(x) for x in dataset_ids if x]
        if not ids:
            return
        resp = await self._arequest(
            "DELETE",
            f"{self.base_url}/api/v1/datasets",
            headers=self.headers,
            json={"ids": ids},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") not in (0, 102):
            logger.warning(f"RAGFlow adelete_datasets non-zero response: {data}")

    # ──────────────────────── Document Upload / Parse / Delete ────────────────────────

    def upload_document_sync(self, dataset_id: str, file_name: str, file_bytes: bytes) -> str:
        mime_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        upload_timeout = max(self.timeout, 120.0 + len(file_bytes) / (1024 * 1024) * 5.0)
        resp = self._request_sync(
            "POST",
            f"{self.base_url}/api/v1/datasets/{dataset_id}/documents",
            timeout=upload_timeout,
            headers=self.auth_headers,  # Let httpx set multipart boundary header
            files=[("file", (file_name, file_bytes, mime_type))],
        )
        data = resp.json() if resp.content else {}
        if _is_missing_resource_error(resp.status_code, data):
            raise RAGFlowDatasetNotFoundError(
                f"RAGFlow dataset {dataset_id} missing during upload: {data.get('message')}"
            )
        resp.raise_for_status()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow upload_document failed: {data.get('message')}")
        payload_data = data.get("data")
        if isinstance(payload_data, list) and payload_data:
            doc_id = payload_data[0].get("id")
        elif isinstance(payload_data, dict):
            doc_id = payload_data.get("id")
        else:
            doc_id = None
        if not doc_id:
            raise RuntimeError(f"RAGFlow upload_document returned no document id: {data}")
        return str(doc_id)

    def update_document_parser_sync(self, dataset_id: str, document_id: str, chunk_method: str) -> None:
        if not chunk_method:
            return
        url = f"{self.base_url}/api/v1/datasets/{dataset_id}/documents/{document_id}"
        try:
            # RAGFlow 1.0+ uses PATCH; RAGFlow 0.x uses PUT
            resp = self._request_sync(
                "PATCH",
                url,
                headers=self.headers,
                json={"chunk_method": chunk_method},
            )
            if resp.status_code in (404, 405):
                resp = self._request_sync(
                    "PUT",
                    url,
                    headers=self.headers,
                    json={"chunk_method": chunk_method},
                )
            if resp.status_code < 400:
                data = resp.json()
                if data.get("code") != 0:
                    logger.debug(f"RAGFlow update_document_parser ignored ({chunk_method}): {data.get('message')}")
        except Exception as exc:
            logger.debug(f"RAGFlow update_document_parser skipped: {exc}")

    def parse_documents_sync(self, dataset_id: str, document_ids: list[str]) -> None:
        ids = [str(x) for x in document_ids if x]
        if not ids:
            return
        resp = self._request_sync(
            "POST",
            f"{self.base_url}/api/v1/datasets/{dataset_id}/chunks",
            headers=self.headers,
            json={"document_ids": ids},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow parse_documents failed: {data.get('message')}")

    def get_document_status_sync(self, dataset_id: str, document_id: str) -> dict[str, Any]:
        """Fetch document parse status dict: ``{state, progress, chunk_count, progress_msg, raw}``."""
        resp = self._request_sync(
            "GET",
            f"{self.base_url}/api/v1/datasets/{dataset_id}/documents",
            headers=self.auth_headers,
            params={"id": document_id, "page": 1, "page_size": 10},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow get_document_status failed: {data.get('message')}")
        body = data.get("data") or {}
        docs = body.get("docs") if isinstance(body, dict) else (body if isinstance(body, list) else [])
        target = None
        for item in docs or []:
            if str(item.get("id")) == str(document_id):
                target = item
                break
        if target is None and docs:
            target = docs[0]
        if not target:
            raise RuntimeError(f"RAGFlow document {document_id} not found in dataset {dataset_id}")
        progress = target.get("progress", 0.0)
        raw_run = target.get("run")
        if raw_run is None or str(raw_run).strip() == "":
            raw_run = target.get("ingestion_status")
        state = normalize_ragflow_run_state(raw_run, progress)
        chunk_count = int(target.get("chunk_count") or target.get("chunk_num") or 0)
        raw_msg = target.get("progress_msg")
        if isinstance(raw_msg, list):
            progress_msg = "; ".join(str(x) for x in raw_msg if x)
        elif raw_msg:
            progress_msg = str(raw_msg)
        else:
            latest_evt = target.get("latest_ingestion_event")
            progress_msg = str(latest_evt.get("message") or "") if isinstance(latest_evt, dict) else ""
        return {
            "state": state,
            "progress": float(progress or 0.0),
            "chunk_count": chunk_count,
            "progress_msg": progress_msg,
            "raw": target,
        }

    def delete_documents_sync(self, dataset_id: str, document_ids: list[str]) -> None:
        ids = [str(x) for x in document_ids if x]
        if not ids:
            return
        resp = self._request_sync(
            "DELETE",
            f"{self.base_url}/api/v1/datasets/{dataset_id}/documents",
            headers=self.headers,
            json={"ids": ids},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") not in (0, 102):
            logger.warning(f"RAGFlow delete_documents non-zero response: {data}")

    async def adelete_documents(self, dataset_id: str, document_ids: list[str]) -> None:
        ids = [str(x) for x in document_ids if x]
        if not ids:
            return
        resp = await self._arequest(
            "DELETE",
            f"{self.base_url}/api/v1/datasets/{dataset_id}/documents",
            headers=self.headers,
            json={"ids": ids},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") not in (0, 102):
            logger.warning(f"RAGFlow adelete_documents non-zero response: {data}")

    # ──────────────────────── Chunk Listing / Editing ────────────────────────

    def list_chunks_sync(
        self,
        dataset_id: str,
        document_id: str,
        *,
        keywords: str = "",
        page: int = 1,
        page_size: int = 10,
    ) -> tuple[list[dict[str, Any]], int]:
        # RAGFlow 1.0 enforces 1 <= page_size <= 100 and rejects values > 100
        params: dict[str, Any] = {
            "page": max(1, int(page)),
            "page_size": min(100, max(1, int(page_size))),
        }
        if keywords:
            params["keywords"] = keywords
        resp = self._request_sync(
            "GET",
            f"{self.base_url}/api/v1/datasets/{dataset_id}/documents/{document_id}/chunks",
            headers=self.auth_headers,
            params=params,
        )
        data = resp.json() if resp.content else {}
        if _is_missing_resource_error(resp.status_code, data):
            logger.warning(
                f"RAGFlow list_chunks target missing (dataset={dataset_id}, doc={document_id}): {data.get('message')}"
            )
            return [], 0
        resp.raise_for_status()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow list_chunks failed: {data.get('message')}")
        body = data.get("data") or {}
        chunks = body.get("chunks") or []
        total = int(body.get("total") if body.get("total") is not None else len(chunks))
        return chunks, total

    def update_chunk_sync(self, dataset_id: str, document_id: str, chunk_id: str, content: str) -> None:
        url = f"{self.base_url}/api/v1/datasets/{dataset_id}/documents/{document_id}/chunks/{chunk_id}"
        # RAGFlow 1.0+ removed the PUT alias and requires PATCH; RAGFlow 0.x uses PUT
        resp = self._request_sync(
            "PATCH",
            url,
            headers=self.headers,
            json={"content": content},
        )
        if resp.status_code in (404, 405):
            resp = self._request_sync(
                "PUT",
                url,
                headers=self.headers,
                json={"content": content},
            )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow update_chunk failed: {data.get('message')}")

    def delete_chunks_sync(self, dataset_id: str, document_id: str, chunk_ids: list[str]) -> None:
        ids = [str(x) for x in chunk_ids if x]
        if not ids:
            return
        resp = self._request_sync(
            "DELETE",
            f"{self.base_url}/api/v1/datasets/{dataset_id}/documents/{document_id}/chunks",
            headers=self.headers,
            json={"chunk_ids": ids},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow delete_chunks failed: {data.get('message')}")

    # ──────────────────────── Scoped Retrieval ────────────────────────

    @staticmethod
    def _chunks_to_documents(
        chunks: list[dict[str, Any]],
        *,
        reverse_file_map: dict[str, int] | None = None,
        file_name_map: dict[int, str] | None = None,
        dataset_to_knowledge_map: dict[str, int] | None = None,
    ) -> list[tuple[Document, float]]:
        """Convert RAGFlow chunks into BiSheng LangChain ``(Document, score)`` tuples.

        When ``reverse_file_map`` is supplied, ``metadata['document_id']`` and
        ``metadata['file_id']`` are translated back to BiSheng's integer ``knowledge_file.id``
        so downstream permission backstops, citation cards, and file previews work seamlessly.
        """
        results: list[tuple[Document, float]] = []
        rev_map = reverse_file_map or {}
        names = file_name_map or {}
        ds_to_kb = dataset_to_knowledge_map or {}

        for idx, chunk in enumerate(chunks):
            score = float(chunk.get("similarity", 0.0))
            raw_doc_id = str(chunk.get("document_id") or chunk.get("doc_id") or "")
            raw_ds_id = str(chunk.get("dataset_id") or chunk.get("kb_id") or "")
            raw_doc_name = (
                chunk.get("document_keyword")
                or chunk.get("docnm_kwd")
                or chunk.get("document_name")
                or ""
            )
            content = chunk.get("content") or chunk.get("content_with_weight") or ""

            bs_file_id: int | str = rev_map.get(raw_doc_id, raw_doc_id)
            doc_name = names.get(bs_file_id, raw_doc_name) if isinstance(bs_file_id, int) else raw_doc_name
            raw_pos = chunk.get("positions")
            first_pos = raw_pos[0] if isinstance(raw_pos, list) and raw_pos else None
            page_num = first_pos[0] if isinstance(first_pos, (list, tuple)) and first_pos else 1
            metadata: dict[str, Any] = {
                "chunk_id": chunk.get("id", ""),
                "chunk_index": idx,
                "document_id": bs_file_id,
                "file_id": bs_file_id,
                "ragflow_document_id": raw_doc_id,
                "source": doc_name,
                "document_name": doc_name,
                "dataset_id": raw_ds_id,
                "positions": raw_pos if isinstance(raw_pos, list) else [],
                "bbox": "",
                "page": page_num,
                "score": score,
            }
            if raw_ds_id in ds_to_kb:
                metadata["knowledge_id"] = ds_to_kb[raw_ds_id]

            results.append((Document(page_content=content, metadata=metadata), score))
        return results

    def retrieve_sync(
        self,
        question: str,
        dataset_ids: list[str],
        *,
        document_ids: list[str] | None = None,
        top_k: int = 1024,
        page_size: int = 20,
        similarity_threshold: float = 0.2,
        vector_similarity_weight: float = 0.3,
        reverse_file_map: dict[str, int] | None = None,
        file_name_map: dict[int, str] | None = None,
        dataset_to_knowledge_map: dict[str, int] | None = None,
    ) -> list[tuple[Document, float]]:
        if not dataset_ids and not document_ids:
            return []
        if document_ids is not None and len(document_ids) == 0:
            # Explicit empty whitelist MUST return empty and never widen to whole dataset!
            return []
        payload: dict[str, Any] = {
            "question": question,
            "dataset_ids": dataset_ids,
            "top_k": top_k,
            "page_size": page_size,
            "similarity_threshold": similarity_threshold,
            "vector_similarity_weight": vector_similarity_weight,
        }
        if document_ids is not None:
            payload["document_ids"] = document_ids
        resp = self._request_sync(
            "POST",
            f"{self.base_url}/api/v1/retrieval",
            headers=self.headers,
            json=payload,
        )
        data = resp.json() if resp.content else {}
        if _is_missing_resource_error(resp.status_code, data):
            raise RAGFlowDatasetNotFoundError(
                f"RAGFlow retrieval target dataset missing ({dataset_ids}): {data.get('message')}"
            )
        resp.raise_for_status()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow retrieval failed: {data.get('message')}")
        chunks = (data.get("data") or {}).get("chunks", [])
        return self._chunks_to_documents(
            chunks,
            reverse_file_map=reverse_file_map,
            file_name_map=file_name_map,
            dataset_to_knowledge_map=dataset_to_knowledge_map,
        )

    async def aretrieve(
        self,
        question: str,
        dataset_ids: list[str],
        *,
        document_ids: list[str] | None = None,
        top_k: int = 1024,
        page_size: int = 20,
        similarity_threshold: float = 0.2,
        vector_similarity_weight: float = 0.3,
        reverse_file_map: dict[str, int] | None = None,
        file_name_map: dict[int, str] | None = None,
        dataset_to_knowledge_map: dict[str, int] | None = None,
    ) -> list[tuple[Document, float]]:
        if not dataset_ids and not document_ids:
            return []
        if document_ids is not None and len(document_ids) == 0:
            return []
        payload: dict[str, Any] = {
            "question": question,
            "dataset_ids": dataset_ids,
            "top_k": top_k,
            "page_size": page_size,
            "similarity_threshold": similarity_threshold,
            "vector_similarity_weight": vector_similarity_weight,
        }
        if document_ids is not None:
            payload["document_ids"] = document_ids
        resp = await self._arequest(
            "POST",
            f"{self.base_url}/api/v1/retrieval",
            headers=self.headers,
            json=payload,
        )
        data = resp.json() if resp.content else {}
        if _is_missing_resource_error(resp.status_code, data):
            raise RAGFlowDatasetNotFoundError(
                f"RAGFlow retrieval target dataset missing ({dataset_ids}): {data.get('message')}"
            )
        resp.raise_for_status()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow retrieval failed: {data.get('message')}")
        chunks = (data.get("data") or {}).get("chunks", [])
        return self._chunks_to_documents(
            chunks,
            reverse_file_map=reverse_file_map,
            file_name_map=file_name_map,
            dataset_to_knowledge_map=dataset_to_knowledge_map,
        )
