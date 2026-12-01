"""Unit tests for full-lifecycle multi-user RAGFlow integration & file-level permission isolation."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx


def _ensure_minimal_stubs_for_standalone() -> None:
    """Allow running this test standalone without full database/celery stack installed locally."""
    if importlib.util.find_spec("loguru") is None and "loguru" not in sys.modules:
        loguru_stub = ModuleType("loguru")
        loguru_stub.logger = MagicMock()
        sys.modules["loguru"] = loguru_stub


_ensure_minimal_stubs_for_standalone()

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# Load ragflow_client directly so HTTP client tests run in any environment
_CLIENT_SPEC = importlib.util.spec_from_file_location(
    "bisheng_ragflow_client_under_test",
    _BACKEND_DIR / "bisheng" / "knowledge" / "rag" / "ragflow_client.py",
)
_client_mod = importlib.util.module_from_spec(_CLIENT_SPEC)
assert _CLIENT_SPEC and _CLIENT_SPEC.loader
_CLIENT_SPEC.loader.exec_module(_client_mod)

RAGFlowClient = _client_mod.RAGFlowClient
RAGFlowDatasetNotFoundError = _client_mod.RAGFlowDatasetNotFoundError
infer_ragflow_parser_id = _client_mod.infer_ragflow_parser_id
is_ragflow_enabled = _client_mod.is_ragflow_enabled
normalize_ragflow_run_state = _client_mod.normalize_ragflow_run_state


class TestRAGFlowClientLifecycle(unittest.IsolatedAsyncioTestCase):
    """Verify RAGFlow HTTP v1 payloads, multipart uploads, DELETE JSON bodies, and whitelist safety."""

    def setUp(self):
        self._env_backup = dict(os.environ)
        os.environ["USE_RAGFLOW"] = "true"
        os.environ["RAGFLOW_BASE_URL"] = "http://ragflow.local:9380"
        os.environ["RAGFLOW_API_KEY"] = "ragflow-test-key"
        for proxy_key in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            os.environ.pop(proxy_key, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_backup)

    def test_parser_inference_and_state_normalization(self):
        self.assertTrue(is_ragflow_enabled())
        self.assertEqual(infer_ragflow_parser_id("财务报表2026.xlsx"), "table")
        self.assertEqual(infer_ragflow_parser_id("data.CSV"), "table")
        self.assertEqual(infer_ragflow_parser_id("员工手册.pdf"), "naive")

        self.assertEqual(normalize_ragflow_run_state("DONE"), "DONE")
        self.assertEqual(normalize_ragflow_run_state("COMPLETED"), "DONE")
        self.assertEqual(normalize_ragflow_run_state("3"), "DONE")
        self.assertEqual(normalize_ragflow_run_state("RUNNING"), "RUNNING")
        self.assertEqual(normalize_ragflow_run_state("SCHEDULED"), "RUNNING")
        self.assertEqual(normalize_ragflow_run_state("1"), "RUNNING")
        self.assertEqual(normalize_ragflow_run_state("FAIL"), "FAIL")
        self.assertEqual(normalize_ragflow_run_state("FAILED"), "FAIL")
        self.assertEqual(normalize_ragflow_run_state("STOPPED"), "FAIL")
        self.assertEqual(normalize_ragflow_run_state("CANCEL"), "FAIL")
        self.assertEqual(normalize_ragflow_run_state("4"), "FAIL")

    def test_empty_document_whitelist_never_calls_ragflow(self):
        """CRITICAL SECURITY TEST: An explicit empty document_ids whitelist MUST short-circuit locally."""
        client = RAGFlowClient()
        with patch("httpx.Client") as mock_http:
            res = client.retrieve_sync(
                question="高管薪酬是多少？",
                dataset_ids=["ds_secret_space"],
                document_ids=[],
            )
            self.assertEqual(res, [])
            mock_http.assert_not_called()

    async def test_async_empty_document_whitelist_never_calls_ragflow(self):
        client = RAGFlowClient()
        with patch("httpx.AsyncClient") as mock_http:
            res = await client.aretrieve(
                question="高管薪酬是多少？",
                dataset_ids=["ds_secret_space"],
                document_ids=[],
            )
            self.assertEqual(res, [])
            mock_http.assert_not_called()

    def test_scoped_retrieval_passes_document_ids_and_reverses_bisheng_file_id(self):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["auth"] = request.headers.get("Authorization")
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "chunks": [
                            {
                                "id": "chk_01",
                                "content": "差旅住宿标准为一线城市500元/晚。",
                                "document_id": "rf_doc_user_a",
                                "dataset_id": "rf_ds_100",
                                "docnm_kwd": "raw_name.pdf",
                                "similarity": 0.88,
                                "positions": [[3, 10, 20, 30, 40]],
                            }
                        ]
                    },
                },
            )

        transport = httpx.MockTransport(handler)
        orig_client = httpx.Client
        with patch("httpx.Client", side_effect=lambda **kw: orig_client(transport=transport, **kw)):
            client = RAGFlowClient()
            hits = client.retrieve_sync(
                question="差旅住宿标准",
                dataset_ids=["rf_ds_100"],
                document_ids=["rf_doc_user_a"],
                reverse_file_map={"rf_doc_user_a": 501},
                file_name_map={501: "员工差旅制度v2.pdf"},
                dataset_to_knowledge_map={"rf_ds_100": 88},
            )

        self.assertEqual(captured["url"], "http://ragflow.local:9380/api/v1/retrieval")
        self.assertEqual(captured["auth"], "Bearer ragflow-test-key")
        self.assertEqual(captured["body"]["dataset_ids"], ["rf_ds_100"])
        self.assertEqual(captured["body"]["document_ids"], ["rf_doc_user_a"])

        self.assertEqual(len(hits), 1)
        doc, score = hits[0]
        self.assertAlmostEqual(score, 0.88)
        # Reversed back to BiSheng integer file_id & space knowledge_id for citations/preview!
        self.assertEqual(doc.metadata["document_id"], 501)
        self.assertEqual(doc.metadata["file_id"], 501)
        self.assertEqual(doc.metadata["knowledge_id"], 88)
        self.assertEqual(doc.metadata["document_name"], "员工差旅制度v2.pdf")
        self.assertEqual(doc.metadata["page"], 3)

    def test_dataset_upload_parse_poll_and_delete_endpoints(self):
        requests_log: list[tuple[str, str, dict | None]] = []
        poll_counter = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            method = request.method
            if method == "POST" and path == "/api/v1/datasets":
                body = json.loads(request.content.decode())
                requests_log.append((method, path, body))
                return httpx.Response(200, json={"code": 0, "data": {"id": "ds_new_01"}})
            if method == "POST" and path == "/api/v1/datasets/ds_new_01/documents":
                # Multipart upload must NOT force application/json header
                assert "multipart/form-data" in request.headers.get("content-type", "")
                requests_log.append((method, path, None))
                return httpx.Response(200, json={"code": 0, "data": [{"id": "doc_new_99"}]})
            if method == "POST" and path == "/api/v1/datasets/ds_new_01/chunks":
                body = json.loads(request.content.decode())
                requests_log.append((method, path, body))
                return httpx.Response(200, json={"code": 0})
            if method == "GET" and path == "/api/v1/datasets/ds_new_01/documents":
                poll_counter["n"] += 1
                if poll_counter["n"] == 1:
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {"docs": [{"id": "doc_new_99", "run": "RUNNING", "progress": 0.4, "chunk_count": 0}]},
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"docs": [{"id": "doc_new_99", "run": "DONE", "progress": 1.0, "chunk_count": 12}]},
                    },
                )
            if method == "DELETE" and path == "/api/v1/datasets/ds_new_01/documents":
                body = json.loads(request.content.decode())
                requests_log.append((method, path, body))
                return httpx.Response(200, json={"code": 0})
            if method == "DELETE" and path == "/api/v1/datasets":
                body = json.loads(request.content.decode())
                requests_log.append((method, path, body))
                return httpx.Response(200, json={"code": 0})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        orig_client = httpx.Client
        with patch("httpx.Client", side_effect=lambda **kw: orig_client(transport=transport, **kw)):
            client = RAGFlowClient()
            ds_id = client.create_dataset_sync("bs_t1_k666_test")
            self.assertEqual(ds_id, "ds_new_01")

            doc_id = client.upload_document_sync(ds_id, "report.pdf", b"%PDF-1.4 fake content")
            self.assertEqual(doc_id, "doc_new_99")

            client.parse_documents_sync(ds_id, [doc_id])
            st1 = client.get_document_status_sync(ds_id, doc_id)
            self.assertEqual(st1["state"], "RUNNING")
            st2 = client.get_document_status_sync(ds_id, doc_id)
            self.assertEqual(st2["state"], "DONE")
            self.assertEqual(st2["chunk_count"], 12)

            client.delete_documents_sync(ds_id, [doc_id])
            client.delete_datasets_sync([ds_id])

        self.assertEqual(requests_log[-2], ("DELETE", "/api/v1/datasets/ds_new_01/documents", {"ids": ["doc_new_99"]}))
        self.assertEqual(requests_log[-1], ("DELETE", "/api/v1/datasets", {"ids": ["ds_new_01"]}))

    async def test_ragflow_v1_0_compatibility_create_patch_poll_and_pagination(self):
        """Verify RAGFlow 1.0 Go API compatibility: parse_type retry, PATCH routes, ingestion_status, page_size<=100."""
        seen: list[tuple[str, str, dict | None]] = []
        poll_step = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            method = request.method
            if method == "POST" and path == "/api/v1/datasets":
                body = json.loads(request.content.decode())
                seen.append((method, path, body))
                if "parse_type" not in body:
                    return httpx.Response(200, json={"code": 102, "message": "parse_type is required"})
                return httpx.Response(200, json={"code": 0, "data": {"id": "ds_v1_01"}})
            if method == "PATCH" and path == "/api/v1/datasets/ds_v1_01/documents/doc_v1_01":
                body = json.loads(request.content.decode())
                seen.append((method, path, body))
                return httpx.Response(200, json={"code": 0, "data": {"id": "doc_v1_01"}})
            if method == "GET" and path == "/api/v1/datasets/ds_v1_01/documents":
                poll_step["n"] += 1
                if poll_step["n"] == 1:
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "docs": [
                                    {
                                        "id": "doc_v1_01",
                                        "ingestion_status": "RUNNING",
                                        "chunk_count": 0,
                                        "latest_ingestion_event": {"message": "Tokenizer Done"},
                                    }
                                ]
                            },
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "docs": [
                                {
                                    "id": "doc_v1_01",
                                    "ingestion_status": "COMPLETED",
                                    "chunk_count": 5,
                                    "latest_ingestion_event": {"message": "Task completed."},
                                }
                            ]
                        },
                    },
                )
            if method == "GET" and path == "/api/v1/datasets/ds_v1_01/documents/doc_v1_01/chunks":
                page_size = int(request.url.params.get("page_size", "0"))
                seen.append((method, path, {"page_size": page_size}))
                if page_size > 100:
                    return httpx.Response(400, json={"code": 101, "message": "page_size exceeds 100"})
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"chunks": [{"id": "chk_v1", "content": "hi", "positions": [""]}], "total": 1}},
                )
            if method == "PATCH" and path == "/api/v1/datasets/ds_v1_01/documents/doc_v1_01/chunks/chk_v1":
                body = json.loads(request.content.decode())
                seen.append((method, path, body))
                return httpx.Response(200, json={"code": 0, "message": "chunk updated successfully"})
            return httpx.Response(404, json={"code": 404, "message": "Not Found"})

        transport = httpx.MockTransport(handler)
        orig_sync = httpx.Client
        orig_async = httpx.AsyncClient
        with (
            patch("httpx.Client", side_effect=lambda **kw: orig_sync(transport=transport, **kw)),
            patch("httpx.AsyncClient", side_effect=lambda **kw: orig_async(transport=transport, **kw)),
        ):
            client = RAGFlowClient()
            ds_sync = client.create_dataset_sync("bs_v1_sync", chunk_method="naive")
            self.assertEqual(ds_sync, "ds_v1_01")
            ds_async = await client.acreate_dataset("bs_v1_async")
            self.assertEqual(ds_async, "ds_v1_01")

            client.update_document_parser_sync("ds_v1_01", "doc_v1_01", "table")

            s1 = client.get_document_status_sync("ds_v1_01", "doc_v1_01")
            self.assertEqual(s1["state"], "RUNNING")
            self.assertEqual(s1["progress_msg"], "Tokenizer Done")
            s2 = client.get_document_status_sync("ds_v1_01", "doc_v1_01")
            self.assertEqual(s2["state"], "DONE")
            self.assertEqual(s2["chunk_count"], 5)

            chunks, total = client.list_chunks_sync("ds_v1_01", "doc_v1_01", page=1, page_size=200)
            self.assertEqual(total, 1)
            docs = client._chunks_to_documents(chunks)
            self.assertEqual(docs[0][0].metadata["page"], 1)

            client.update_chunk_sync("ds_v1_01", "doc_v1_01", "chk_v1", "updated text")

        self.assertEqual(
            seen[1],
            ("POST", "/api/v1/datasets", {"name": "bs_v1_sync", "parse_type": 1, "parser_id": "general"}),
        )
        self.assertIn(("PATCH", "/api/v1/datasets/ds_v1_01/documents/doc_v1_01", {"chunk_method": "table"}), seen)
        self.assertIn(("GET", "/api/v1/datasets/ds_v1_01/documents/doc_v1_01/chunks", {"page_size": 100}), seen)
        self.assertIn(
            ("PATCH", "/api/v1/datasets/ds_v1_01/documents/doc_v1_01/chunks/chk_v1", {"content": "updated text"}),
            seen,
        )

    def test_transient_remote_protocol_disconnect_auto_retries(self):
        """Simulate CPU-heavy OCR causing a dropped socket mid-poll; client must auto-retry transparently."""
        calls = {"n": 0}

        def flaky_handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] < 3:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"docs": [{"id": "doc_pdf_1", "ingestion_status": "COMPLETED", "chunk_count": 450}]},
                },
            )

        transport = httpx.MockTransport(flaky_handler)
        orig_sync = httpx.Client
        with (
            patch("httpx.Client", side_effect=lambda **kw: orig_sync(transport=transport, **kw)),
            patch("time.sleep"),
        ):
            client = RAGFlowClient()
            status = client.get_document_status_sync("ds_pdf", "doc_pdf_1")
            self.assertEqual(status["state"], "DONE")
            self.assertEqual(status["chunk_count"], 450)
            self.assertEqual(calls["n"], 3)

    async def test_deleted_ragflow_dataset_raises_not_found_and_list_chunks_graceful_empty(self):
        """When an admin deletes a dataset in RAGFlow UI, upload/retrieve raise RAGFlowDatasetNotFoundError and chunks return []."""

        def missing_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            method = request.method
            if method == "POST" and path.endswith("/documents"):
                return httpx.Response(200, json={"code": 102, "message": "Can't find the dataset with ID gone_ds!"})
            if method == "POST" and path == "/api/v1/retrieval":
                return httpx.Response(200, json={"code": 404, "message": "Resource not found"})
            if method == "GET" and path.endswith("/chunks"):
                return httpx.Response(200, json={"code": 102, "message": "Can't find the dataset with ID gone_ds!"})
            return httpx.Response(404, json={"code": 404, "message": "Not Found"})

        transport = httpx.MockTransport(missing_handler)
        orig_sync = httpx.Client
        orig_async = httpx.AsyncClient
        with (
            patch("httpx.Client", side_effect=lambda **kw: orig_sync(transport=transport, **kw)),
            patch("httpx.AsyncClient", side_effect=lambda **kw: orig_async(transport=transport, **kw)),
        ):
            client = RAGFlowClient()
            with self.assertRaises(RAGFlowDatasetNotFoundError):
                client.upload_document_sync("gone_ds", "a.txt", b"hello")
            with self.assertRaises(RAGFlowDatasetNotFoundError):
                client.retrieve_sync("q", ["gone_ds"], document_ids=["doc_1"])
            with self.assertRaises(RAGFlowDatasetNotFoundError):
                await client.aretrieve("q", ["gone_ds"], document_ids=["doc_1"])
            chunks, total = client.list_chunks_sync("gone_ds", "doc_1")
            self.assertEqual(chunks, [])
            self.assertEqual(total, 0)


class TestMultiUserPermissionWhitelistIsolation(unittest.IsolatedAsyncioTestCase):
    """Simulate two ordinary employees in the same space ('666') with disjoint file permissions."""

    async def test_two_employees_in_same_space_receive_strictly_disjoint_document_whitelists(self):
        # Employee A can only view bisheng_file_id=101 -> ragflow_doc_A
        # Employee B can only view bisheng_file_id=102 -> ragflow_doc_B
        fake_db_file_maps = {
            101: SimpleNamespace(
                bisheng_knowledge_id=666,
                bisheng_file_id=101,
                ragflow_dataset_id="rf_space_666",
                ragflow_document_id="rf_doc_A",
            ),
            102: SimpleNamespace(
                bisheng_knowledge_id=666,
                bisheng_file_id=102,
                ragflow_dataset_id="rf_space_666",
                ragflow_document_id="rf_doc_B",
            ),
        }

        sent_payloads: list[dict] = []

        async def fake_aretrieve(
            question: str,
            dataset_ids: list[str],
            *,
            document_ids: list[str] | None = None,
            reverse_file_map: dict[str, int] | None = None,
            **kwargs,
        ):
            sent_payloads.append({"question": question, "dataset_ids": dataset_ids, "document_ids": document_ids})
            if not document_ids:
                return []
            doc_id = document_ids[0]
            bs_id = (reverse_file_map or {}).get(doc_id, doc_id)
            from langchain_core.documents import Document

            return [(Document(page_content=f"content_for_{doc_id}", metadata={"document_id": bs_id}), 0.9)]

        # Emulate RAGFlowSyncService.aretrieve_with_whitelist core contract
        async def run_whitelist_query(allowed_file_ids: list[int]):
            if not allowed_file_ids:
                return []
            fmaps = [fake_db_file_maps[fid] for fid in allowed_file_ids if fid in fake_db_file_maps]
            if not fmaps:
                return []
            rev = {m.ragflow_document_id: m.bisheng_file_id for m in fmaps}
            ds_ids = list({m.ragflow_dataset_id for m in fmaps})
            doc_ids = [m.ragflow_document_id for m in fmaps]
            hits = await fake_aretrieve(
                "项目预算",
                ds_ids,
                document_ids=doc_ids,
                reverse_file_map=rev,
            )
            return [d for d, _ in hits]

        # Employee A asks a question -> ONLY rf_doc_A is sent to RAGFlow
        docs_a = await run_whitelist_query([101])
        self.assertEqual(len(docs_a), 1)
        self.assertEqual(docs_a[0].metadata["document_id"], 101)

        # Employee B asks a question -> ONLY rf_doc_B is sent to RAGFlow
        docs_b = await run_whitelist_query([102])
        self.assertEqual(len(docs_b), 1)
        self.assertEqual(docs_b[0].metadata["document_id"], 102)

        # Employee C has 0 visible files in space 666 -> RAGFlow is NEVER called
        docs_c = await run_whitelist_query([])
        self.assertEqual(docs_c, [])

        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(sent_payloads[0]["document_ids"], ["rf_doc_A"])
        self.assertEqual(sent_payloads[1]["document_ids"], ["rf_doc_B"])


if __name__ == "__main__":
    unittest.main()
