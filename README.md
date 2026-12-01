# BISHENG（毕昇）深度整合内网 RAGFlow 知识引擎（全员多用户空间版）

![图解.png](%E5%9B%BE%E8%A7%A3.png)
![嵌入知识库.png](%E5%B5%8C%E5%85%A5%E7%9F%A5%E8%AF%86%E5%BA%93.png)

本项目在原版 BISHENG 后端中实现了与内网 **RAGFlow** 的全生命周期深度整合：
* **前端交互 0 改动**：普通员工看到的画面、点的按钮（新建知识空间、建立多级文件夹、上传/删除 PDF 与表格、查看文档切片、在知识空间/助手/工作流中提问）与原版毕昇**一模一样**，完全感知不到 RAGFlow 的存在。
* **职责彻底解耦**：“**毕昇管人管账**（账号体系、多租户、OpenFGA 文件夹/文件级细粒度权限、配额、审计与工作流编排），**RAGFlow 专门干切文档和搜文档的苦力**（DeepDoc 高精版面解析、复杂表格切分、混合检索）”。
* **动态映射与文件级权限白名单隔离**：无需人工建库、无需手改映射表或重启服务；员工提问时由毕昇实时计算该员工有权访问的主版本文件，生成 `document_ids` 白名单发往 RAGFlow 检索，杜绝同空间跨权限数据泄露。

---

## 一、前提条件

1. **内网已部署 RAGFlow**（离线环境请使用官方完整版 Docker 镜像，勿用 `-slim` 精简版），并在 RAGFlow 右上角「系统模型设置」中配好默认内网 Embedding 模型与生成模型。
2. 毕昇后端与 Celery Worker 容器可通过内网 IP 和端口（默认 `9380`）访问 RAGFlow 服务。
3. 在 RAGFlow 右上角个人设置中生成一个 **`API Key`**。

---

## 二、全自动工作机制

1. **自动建库与数据库映射**：
   员工在毕昇新建知识空间（如 `666`、`test_3_level`）或普通文档知识库时，后端自动调用 RAGFlow `POST /api/v1/datasets` 创建对应 Dataset，并将对应关系写入 MySQL `ragflow_space_map` 表（对历史已存在的空间支持首次传文件时自动懒创建）。
2. **静默拦截上传与 Celery 异步解析同步**：
   员工点击“上传文件”后，毕昇 Celery 任务自动将原文件流式转发至 RAGFlow（`.xlsx/.xls/.csv` 自动选用 `table` 解析器，PDF/Word 自动选用 DeepDoc `naive` 解析器），记录 `ragflow_file_map` 映射表，触发解析并后台轮询进度，解析完成后自动回写毕昇文件状态（成功/失败原因）。
3. **删除与重切分同步**：
   员工在毕昇删除单文件、删除文件夹、清空或彻底删除知识空间时，后端自动调用 RAGFlow 接口同步清理底层文档或整个 Dataset，并清除对应映射记录。
4. **文件级权限白名单检索 + 原文溯源**：
   无论是**知识空间直接对话**、**智能体（Assistant）**还是**工作流检索节点**，毕昇先通过 `KnowledgeFileVisibilityService` 算出当前员工可见的主版本文件列表，翻译为 RAGFlow `document_ids` 白名单发起检索（若可见文件为空则直接短路返回空，绝不越权查全库），并将命中的切片反向还原为毕昇 `file_id` 以支持前端原文引用预览与切片列表查看。

---

## 三、核心改动文件清单

| 文件路径 | 作用 |
| :--- | :--- |
| `src/backend/bisheng/knowledge/domain/models/ragflow_mapping.py` | 新增：`ragflow_space_map` 与 `ragflow_file_map` 数据库映射模型及同步/异步 DAO |
| `src/backend/bisheng/core/database/tenant_filter.py` | 修改：注册映射表接入多租户自动隔离器 |
| `src/backend/bisheng/core/database/alembic/versions/v3_1_0b2_ragflow_space_file_mapping.py` | 新增：Alembic 自动建表迁移脚本 |
| `src/backend/bisheng/knowledge/rag/ragflow_client.py` | 升级：RAGFlow HTTP v1 全生命周期客户端（建库/删库/传文件/解析轮询/切片代理/白名单检索） |
| `src/backend/bisheng/knowledge/domain/services/ragflow_sync_service.py` | 新增：幂等防重自动建库、流式上传解析轮询、删除联动与权限白名单检索编排服务 |
| `src/backend/bisheng/api/services/knowledge_imp.py` | 修改：拦截 Celery 文件解析入库与向量删除，静默路由至 RAGFlow |
| `src/backend/bisheng/worker/knowledge/file_worker.py` | 修改：兼容知识空间“重新处理/重切分”异步任务同步至 RAGFlow |
| `src/backend/bisheng/knowledge/domain/services/knowledge_space_direct_delete_service.py` | 修改：知识空间删文件/删目录/清空/删库时联动清理 RAGFlow |
| `src/backend/bisheng/knowledge/domain/services/knowledge_file_visibility_service.py` | 修改：导出当前员工可见主版本文件 ID 集合计算器 |
| `src/backend/bisheng/knowledge/domain/services/retrieval_engine.py` | 修改：接管知识空间对话与多库联合检索，注入 `document_ids` 权限白名单 |
| `src/backend/bisheng/knowledge/domain/services/space_flow_retrieval.py` | 修改：接管智能体（Assistant）与知识空间工作流节点的文件级白名单检索 |
| `src/backend/bisheng/workflow/common/knowledge.py` | 修改：升级工作流常规知识库检索节点支持动态映射表、元数据筛选与文件白名单 |
| `src/backend/bisheng/workflow/nodes/qa_retriever/qa_retriever.py` | 保留：工作流 QA 节点检索切流（自动兼容数据库映射与环境变量） |
| `src/backend/bisheng/knowledge/domain/services/knowledge_service.py` | 修改：建库/删库钩子及文档详情页切片查看、搜索、修改、删除透明代理 |

---

## 四、部署与环境变量配置

毕昇后端在 [docker/docker-compose.yml](docker/docker-compose.yml) 中分为两个容器运行：
* **`backend`**（前台 API 服务）：负责建库、权限计算、提问检索与切片预览；
* **`backend_worker`**（后台 Celery 异步任务服务）：负责把员工上传的文件流式推给 RAGFlow、轮询解析进度与异步删除清理。

因此部署时，请务必在 `docker/docker-compose.yml` 的 **`backend` 和 `backend_worker` 两个服务的 `environment:` 下同时添加**以下配置（注意保持与原文件一致的 `KEY: VALUE` 冒号格式，且**从此无需再手动配 `RAGFLOW_DATASET_MAP`**）：

```yaml
  backend:
    environment:
      # ... 原有配置保持不变 ...
      USE_RAGFLOW: 'true'
      RAGFLOW_BASE_URL: 'http://<内网RAGFlow_IP>:9380'
      RAGFLOW_API_KEY: 'ragflow-xxxxxxxxxxxxxxxx'
      # 可选：显式指定自动建库 Embedding 模型（不填则沿用 RAGFlow 系统默认模型）
      # RAGFLOW_EMBEDDING_MODEL: 'BAAI/bge-m3@Ollama'

  backend_worker:
    environment:
      # ... 原有配置保持不变 ...
      USE_RAGFLOW: 'true'
      RAGFLOW_BASE_URL: 'http://<内网RAGFlow_IP>:9380'
      RAGFLOW_API_KEY: 'ragflow-xxxxxxxxxxxxxxxx'
      # RAGFLOW_EMBEDDING_MODEL: 'BAAI/bge-m3@Ollama'
```
