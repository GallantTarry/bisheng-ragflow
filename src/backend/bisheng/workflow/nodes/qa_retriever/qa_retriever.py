import json
from typing import Any

from bisheng.core.vectorstore.multi_retriever import MultiRetriever
from bisheng.knowledge.domain.knowledge_rag import KnowledgeRag
from bisheng.knowledge.rag.ragflow_client import RAGFlowClient, is_ragflow_enabled
from bisheng.workflow.common.retrieval_question import normalize_retrieval_question
from bisheng.workflow.nodes.base import BaseNode
from bisheng_langchain.chains.retrieval.retrieval_chain import RetrievalChain


class QARetrieverNode(BaseNode):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Initialize input
        self._user_question = self.node_params.get("user_question", "")
        self._qa_knowledge_id = [one.get("key") for one in self.node_params.get("qa_knowledge_id", []) if one]
        self._score = self.node_params.get("score", 0.6)

        # Inisialisasiretriever, Running Initialization
        self._retriever = None

    def _get_allowed_knowledge_ids(self):
        from bisheng.knowledge.domain.services.workflow_knowledge_authorization import authorized_knowledge_ids

        return authorized_knowledge_ids(
            identity_user_id=self.user_id,
            tenant_id=self.tenant_id,
            knowledge_ids=self._qa_knowledge_id,
        )

    def _init_retriever(self, allowed_ids=None):
        if allowed_ids is None:
            allowed_ids = self._get_allowed_knowledge_ids()
        knowledge_vector_list = KnowledgeRag.get_multi_knowledge_vectorstore_sync(
            self.user_id,
            knowledge_ids=allowed_ids,
            check_auth=False,
            user_name=self.user_info.user_name,
            include_es=False,
        )
        all_milvus = []
        all_milvus_filter = []
        for _knowledge_id, vectorstore_info in knowledge_vector_list.items():
            milvus_vectorstore = vectorstore_info.get("milvus")
            all_milvus.append(milvus_vectorstore)
            all_milvus_filter.append({"k": 1, "param": {"ef": 110}, "score_threshold": self._score})

        multi_milvus_retriever = MultiRetriever(vectors=all_milvus, search_kwargs=all_milvus_filter, finally_k=100)

        self._retriever = RetrievalChain(retriever=multi_milvus_retriever)

    def _run_ragflow(self, question: str, dataset_ids: list[str]) -> dict:
        hits = RAGFlowClient().retrieve_sync(
            question=question,
            dataset_ids=dataset_ids,
            top_k=1024,
            page_size=1,
            similarity_threshold=self._score,
        )
        if hits:
            top_doc, _score = hits[0]
            answer_text = top_doc.page_content
            # 补齐原版 QA 节点依赖的 metadata["extra"] 结构，避免下游解析异常
            top_doc.metadata["extra"] = json.dumps({"answer": answer_text}, ensure_ascii=False)
            self.graph_state.set_variable(self.id, "$retrieved_result$", top_doc)
            return {"retrieved_result": answer_text}

        self.graph_state.set_variable(self.id, "$retrieved_result$", None)
        return {"retrieved_result": ""}

    def _run(self, unique_id: str):
        self.init_user_info()
        question = normalize_retrieval_question(self.get_other_node_variable(self._user_question))
        if not question:
            self.graph_state.set_variable(self.id, "$retrieved_result$", None)
            return {"retrieved_result": ""}

        allowed_ids = self._get_allowed_knowledge_ids()
        if not allowed_ids:
            self.graph_state.set_variable(self.id, "$retrieved_result$", None)
            return {"retrieved_result": ""}

        # 开启开关且该知识库已配置映射时，直接切流到内网 RAGFlow
        if is_ragflow_enabled():
            dataset_ids = RAGFlowClient.map_knowledge_ids(allowed_ids)
            if dataset_ids:
                return self._run_ragflow(question, dataset_ids)

        self._init_retriever(allowed_ids=allowed_ids)
        result = self._retriever.invoke({"query": question})
        # qa have a result; turn out to bedocument
        if result["result"]:
            # the source documents that store the retrieval results,keyLeft and right plus$As source documentkeyGo to inquiry
            self.graph_state.set_variable(self.id, "$retrieved_result$", result["result"][0])
            result_str = json.loads(result["result"][0].metadata["extra"])["answer"]
        else:
            result_str = ""
            self.graph_state.set_variable(self.id, "$retrieved_result$", None)

        return {"retrieved_result": result_str}

    def parse_log(self, unique_id: str, result: dict) -> Any:
        return [
            [
                {"key": "user_question", "value": self.get_other_node_variable(self._user_question), "type": "params"},
                {"key": "retrieved_result", "value": result["retrieved_result"], "type": "params"},
            ]
        ]
