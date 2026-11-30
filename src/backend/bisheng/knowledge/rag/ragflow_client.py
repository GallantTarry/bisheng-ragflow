import json
import os
from typing import Any

import httpx
from langchain_core.documents import Document


def is_ragflow_enabled() -> bool:
    """总开关：设为 true 走内网 RAGFlow，改回 false 秒回毕昇原版"""
    return os.getenv("USE_RAGFLOW", "false").lower() == "true"


class RAGFlowClient:
    """内网 RAGFlow HTTP 适配客户端（同时支持同步和异步调用）"""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 30.0,
    ):
        self.base_url = (base_url or os.getenv("RAGFLOW_BASE_URL", "")).rstrip("/")
        self.api_key = api_key or os.getenv("RAGFLOW_API_KEY", "")
        self.timeout = timeout
        self.headers = {"Authorization": f"Bearer {self.api_key}"}

    @staticmethod
    def map_knowledge_ids(knowledge_ids: list[int]) -> list[str]:
        """阶段一映射：从环境变量 RAGFLOW_DATASET_MAP 读取 {'毕昇ID': 'RAGFlow_dataset_id'}"""
        raw = os.getenv("RAGFLOW_DATASET_MAP") or "{}"
        mapping: dict[str, str] = json.loads(raw)
        return [mapping[str(kid)] for kid in knowledge_ids if str(kid) in mapping]

    @staticmethod
    def _chunks_to_documents(chunks: list[dict[str, Any]]) -> list[tuple[Document, float]]:
        """把 RAGFlow 返回的 chunk 转成毕昇通用的 LangChain (Document, score) 结构"""
        results: list[tuple[Document, float]] = []
        for chunk in chunks:
            score = float(chunk.get("similarity", 0.0))
            doc = Document(
                page_content=chunk.get("content", ""),
                metadata={
                    "chunk_id": chunk.get("id", ""),
                    "document_id": chunk.get("document_id", ""),
                    "source": chunk.get("document_keyword", ""),
                    "document_name": chunk.get("document_keyword", ""),
                    "dataset_id": chunk.get("dataset_id", ""),
                    "positions": chunk.get("positions", []),
                    "score": score,
                },
            )
            results.append((doc, score))
        return results

    def retrieve_sync(
        self,
        question: str,
        dataset_ids: list[str],
        top_k: int = 1024,
        page_size: int = 20,
        similarity_threshold: float = 0.2,
        vector_similarity_weight: float = 0.3,
    ) -> list[tuple[Document, float]]:
        if not dataset_ids:
            return []
        payload = {
            "question": question,
            "dataset_ids": dataset_ids,
            "top_k": top_k,
            "page_size": page_size,
            "similarity_threshold": similarity_threshold,
            "vector_similarity_weight": vector_similarity_weight,
        }
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(
                f"{self.base_url}/api/v1/retrieval",
                headers=self.headers,
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow retrieval failed: {data.get('message')}")
        return self._chunks_to_documents(data.get("data", {}).get("chunks", []))

    async def aretrieve(
        self,
        question: str,
        dataset_ids: list[str],
        top_k: int = 1024,
        page_size: int = 20,
        similarity_threshold: float = 0.2,
        vector_similarity_weight: float = 0.3,
    ) -> list[tuple[Document, float]]:
        if not dataset_ids:
            return []
        payload = {
            "question": question,
            "dataset_ids": dataset_ids,
            "top_k": top_k,
            "page_size": page_size,
            "similarity_threshold": similarity_threshold,
            "vector_similarity_weight": vector_similarity_weight,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/api/v1/retrieval",
                headers=self.headers,
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"RAGFlow retrieval failed: {data.get('message')}")
        return self._chunks_to_documents(data.get("data", {}).get("chunks", []))
