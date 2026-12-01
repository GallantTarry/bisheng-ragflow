<div align="center">

# BISHENG × RAGFlow Deep Integration

**BiSheng manages users, permissions & workflows — RAGFlow silently powers heavy-duty document parsing & hybrid retrieval behind the scenes.**

**[简体中文](README.md) | [English](README_EN.md)**

</div>

---

## 1. What Is This Project in Plain Words?

Out-of-the-box **BISHENG** excels at enterprise user management, multi-tenancy, nested folder/file access control (OpenFGA), Assistants, and visual Workflow orchestration. Meanwhile, **RAGFlow** offers best-in-class **DeepDoc layout-aware PDF parsing, complex cross-page Excel table chunking, and hybrid search**.

This repository combines the best of both worlds using a **"Front-Store, Back-Kitchen"** architecture:

* **BiSheng as the Front Store (100% Unchanged UI)**: Ordinary employees log into BiSheng and see the exact same screens and click the exact same buttons as upstream BiSheng (creating Knowledge Spaces, organizing multi-level folders, uploading/deleting PDFs & spreadsheets, configuring file permissions, and chatting). **Zero lines of frontend code were changed** — employees never even know RAGFlow exists.
* **RAGFlow as the Back Kitchen (Silent Engine)**: Whenever an employee creates a space, uploads a document, or asks a question, the BiSheng backend silently dispatches the heavy lifting (DeepDoc PDF layout parsing, table chunking, embedding, and hybrid retrieval) to an internal LAN RAGFlow server over HTTP REST API.
* **Strict File-Level Permission Isolation (`document_ids` Whitelist)**: Even when multiple employees store restricted files inside the same Knowledge Space, BiSheng's permission engine (`KnowledgeFileVisibilityService`) calculates **the exact list of files the current user is authorized to view** before every query and sends that strict `document_ids` whitelist to RAGFlow. Unauthorized files are never searched or leaked.

---

## 2. Comparison: Upstream vs. Early Static Map vs. This Full Edition

| Dimension | Upstream BiSheng | Early Static Edition (3-File Read-Only) | This Edition (Full Multi-User Auto-Sync) |
| :--- | :--- | :--- | :--- |
| **Target Users** | All employees | Admins only (pre-mapped static KBs) | **All ordinary employees across all spaces** |
| **File Upload Flow** | Local parser → Milvus/ES | Admin manually uploads in RAGFlow UI | **Upload in BiSheng UI → silently synced to RAGFlow** |
| **Manual Config / Restarts** | None | Edit `RAGFLOW_DATASET_MAP` & restart per KB | **Zero manual config, zero restarts (auto DB mapping)** |
| **PDF & Table Parsing** | Built-in loaders | RAGFlow DeepDoc | **Auto-routed: `.xlsx/.csv` → `table`, PDF/Word → DeepDoc `naive`** |
| **Per-File Access Control** | Supported | Dataset-level only (risk of cross-user leak) | **Strict file-level `document_ids` whitelist + post-filter** |
| **Supported Chat Entrypoints** | All | Workflow nodes only | **Space Chat + Assistants + Workflow Nodes (100% coverage)** |
| **Document Chunk Viewer** | Supported | Blank page | **Transparently proxies chunk view, search, edit & delete** |

---

## 3. How It Works Behind the Scenes

```mermaid
flowchart LR
    subgraph Front["1. Employee Actions (BiSheng Web UI, Zero Changes)"]
        U["Ordinary Employees A / B / C"]
        Act1["Create Space / Folders"]
        Act2["Upload or Delete PDF / Excel"]
        Act3["Ask Questions in Space / Assistant / Workflow"]
        U --> Act1 & Act2 & Act3
    end

    subgraph BS["2. BiSheng Backend (Users, Multi-Tenancy & Permissions)"]
        Perm["OpenFGA Visibility Engine<br/>Computes allowed file_ids"]
        DB[("MySQL Mapping Ledger<br/>ragflow_space_map<br/>ragflow_file_map")]
        Worker["backend_worker (Celery)<br/>Streams file + Polls status every 3s"]
    end

    subgraph RF["3. Internal RAGFlow (Headless Parsing & Search Engine)"]
        RF_DS["Auto Create / Delete Dataset<br/>POST & DELETE /api/v1/datasets"]
        RF_DOC["DeepDoc Layout & Table Parsing<br/>/documents & /chunks"]
        RF_RET["Whitelist-Scoped Hybrid Search<br/>POST /api/v1/retrieval"]
    end

    Act1 -->|"Auto-provision & record"| DB
    DB <--> RF_DS
    Act2 -->|"Enqueue async job"| Worker
    Worker -->|"Upload raw file + trigger parse"| RF_DOC
    RF_DOC -->|"Sync DONE / FAIL status"| Worker
    Worker -->|"Save BiSheng file_id ↔ RAGFlow doc_id"| DB
    Act3 --> Perm
    Perm -->|"Translate to whitelist"| DB
    DB -->|"Send dataset_ids + document_ids"| RF_RET
    RF_RET -->|"Reverse-map file_id for UI citations"| U
```

---

## 4. What Was Changed in the Codebase? (14 Backend Files)

> **Zero frontend files (`src/frontend`) were touched, and zero new third-party Python packages were added.** Everything lives inside `src/backend` behind the `USE_RAGFLOW` master switch.

### 1. Database Mapping Ledger (BiSheng ID ↔ RAGFlow ID)
| File Path | What It Does |
| :--- | :--- |
| `src/backend/bisheng/knowledge/domain/models/ragflow_mapping.py` | **Added**: Defines `ragflow_space_map` and `ragflow_file_map` SQLModel tables, sync/async DAOs, race-safe upserts, and hot-mount auto table creation. |
| `src/backend/bisheng/core/database/alembic/versions/v3_1_0b2_ragflow_space_file_mapping.py` | **Added**: Single-head Alembic migration script executed automatically on container startup. |
| `src/backend/bisheng/core/database/tenant_filter.py` | **Modified**: Registers the new mapping tables for automatic multi-tenant isolation. |

### 2. RAGFlow HTTP v1 Client & Orchestration Service
| File Path | What It Does |
| :--- | :--- |
| `src/backend/bisheng/knowledge/rag/ragflow_client.py` | **Upgraded**: Full sync/async RAGFlow HTTP v1 client (dataset CRUD, multipart upload, parser selection, parse trigger, status polling, chunk CRUD, and `document_ids` retrieval). |
| `src/backend/bisheng/knowledge/domain/services/ragflow_sync_service.py` | **Added**: Orchestrates lazy/idempotent dataset creation, MinIO-to-RAGFlow file streaming, progress polling with cancellation guards, deletion sync, and whitelist retrieval. |

### 3. Silent Hooks for Space Creation, Upload, Re-Parse & Deletion
| File Path | What It Does |
| :--- | :--- |
| `src/backend/bisheng/api/services/knowledge_imp.py` | **Modified**: Intercepts Celery file ingestion (`addEmbedding`) and vector cleanup (`delete_vector_files`), routing files to RAGFlow instead of local Milvus/ES. |
| `src/backend/bisheng/worker/knowledge/file_worker.py` | **Modified**: Routes Knowledge Space "Reprocess / Re-split" jobs through RAGFlow. |
| `src/backend/bisheng/knowledge/domain/services/knowledge_space_direct_delete_service.py` | **Modified**: Syncs single-file, folder, space-clear, and full-space deletions to RAGFlow. |

### 4. File-Level Permission Whitelist Retrieval & Chunk Viewer Proxy
| File Path | What It Does |
| :--- | :--- |
| `src/backend/bisheng/knowledge/domain/services/knowledge_file_visibility_service.py` | **Modified**: Exposes `list_retrievable_file_ids` to compute primary, permission-visible file IDs for the active user. |
| `src/backend/bisheng/knowledge/domain/services/retrieval_engine.py` | **Modified**: Wires `document_ids` whitelist retrieval into **Knowledge Space Chat** and **Workspace Retrieval** (short-circuiting to `[]` if visible files are empty). |
| `src/backend/bisheng/knowledge/domain/services/space_flow_retrieval.py` | **Modified**: Wires `document_ids` whitelist retrieval into **Assistants** and **Space-bound Workflow Nodes**. |
| `src/backend/bisheng/workflow/common/knowledge.py` | **Modified**: Upgrades **Workflow Knowledge Retriever Nodes** with DB mapping, metadata filters, and file whitelists (while keeping legacy `RAGFLOW_DATASET_MAP` fallback). |
| `src/backend/bisheng/workflow/nodes/qa_retriever/qa_retriever.py` | **Retained**: Routes Workflow QA Retriever Nodes to RAGFlow. |
| `src/backend/bisheng/knowledge/domain/services/knowledge_service.py` | **Modified**: Hooks library creation/deletion and proxies **Document Chunk View, Keyword Search, Edit & Delete** to RAGFlow. |

---

## 5. Beginner Step-by-Step Deployment Guide

You only need **1 internal RAGFlow instance** and **3 environment variables** in BiSheng. All traffic stays strictly on your internal network.

### Step 1: Prepare 2 Things in RAGFlow Web UI (~2 Minutes)

1. Deploy RAGFlow on your internal server (**Important**: For offline/intranet servers, use the **full** official RAGFlow Docker image, **NOT** the `-slim` image, so built-in DeepDoc models are included).
2. Log into the RAGFlow web interface:
   * **Set Default Models**: Click your top-right avatar → **Model Providers** → **System Model Settings**, then select and save your default internal **Embedding Model** and **LLM** (BiSheng's auto-created datasets will inherit this automatically).
   * **Generate an API Key**: Open **API** → **API Key** → create and copy a new key (looks like `ragflow-xxxxxxxxxxxxxxxxxxxx`).
3. Note your RAGFlow internal URL and port (default port is `9380`, e.g., `http://192.168.1.100:9380`).
   > 💡 **Tip**: Run `curl http://192.168.1.100:9380` from the BiSheng host machine to confirm the two servers can reach each other on the LAN.

---

### Step 2: Understand BiSheng's Two Backend Containers (Crucial!)

In `docker/docker-compose.yml`, the BiSheng backend runs as **two twin containers** built from the same image:
1. **`backend` (API Receptionist)**: Handles live web requests — creating spaces, checking permissions, running chat retrieval, and viewing chunks.
2. **`backend_worker` (Background Celery Worker)**: Handles async heavy jobs — **streaming uploaded PDFs/spreadsheets to RAGFlow, polling parse progress, and executing async deletions**.

> ⚠️ **Golden Rule**: You **MUST** add the 3 RAGFlow environment variables under **BOTH** `backend` and `backend_worker`!

---

### Step 3: Deploy (Choose Option A or Option B)

#### Option A: Standard Docker Image Build (Recommended)

**1) Build the custom BiSheng backend image from the repository root:**
```bash
cd /path/to/bisheng-ragflow
docker build -t bisheng-ragflow-backend:latest src/backend
```

**2) Prepare `docker/.env` (if deploying for the first time) and point to your new image:**
```bash
bash docker/install.sh --prepare-only
```
Edit `docker/.env` and update `BISHENG_BACKEND_IMAGE`:
```env
BISHENG_BACKEND_IMAGE=bisheng-ragflow-backend:latest
```

**3) Edit `docker/docker-compose.yml` and add the 3 environment variables to BOTH `backend` and `backend_worker`:**
> ⚠️ **YAML Format Note**: `docker/docker-compose.yml` uses **`KEY: 'VALUE'` colon syntax** under `environment:` (do not mix `- KEY=VALUE` dash syntax).

Under `backend:` → `environment:`:
```yaml
  backend:
    # ... keep existing settings unchanged ...
    environment:
      # ... keep existing variables unchanged ...
      USE_RAGFLOW: 'true'
      RAGFLOW_BASE_URL: 'http://<YOUR_RAGFLOW_LAN_IP>:9380'
      RAGFLOW_API_KEY: 'ragflow-xxxxxxxxxxxxxxxxxxxx'
```

Scroll down to `backend_worker:` → `environment:` and add the **exact same 3 lines**:
```yaml
  backend_worker:
    # ... keep existing settings unchanged ...
    environment:
      # ... keep existing variables unchanged ...
      USE_RAGFLOW: 'true'
      RAGFLOW_BASE_URL: 'http://<YOUR_RAGFLOW_LAN_IP>:9380'
      RAGFLOW_API_KEY: 'ragflow-xxxxxxxxxxxxxxxxxxxx'
```

**4) Start or update the services:**
* **Fresh installation**:
  ```bash
  bash docker/install.sh
  ```
* **Updating an already-running BiSheng stack**:
  ```bash
  docker compose --env-file docker/.env -f docker/docker-compose.yml up -d backend backend_worker
  ```

---

#### Option B: Zero-Build Volume Mount Upgrade (30-Second Hot Upgrade for Existing BiSheng)

Because this integration introduces **zero new Python dependencies** and auto-creates the mapping tables at runtime, you can hot-mount the source code directly into an existing compatible BiSheng deployment without rebuilding the Docker image:

1. Clone this repository onto your BiSheng server (e.g., `/opt/bisheng-ragflow`).
2. In your `docker/docker-compose.yml`, under **both** `backend` and `backend_worker`:
   * Add the 3 environment variables (`USE_RAGFLOW`, `RAGFLOW_BASE_URL`, `RAGFLOW_API_KEY`) under `environment:`;
   * Mount the `bisheng` Python package under `volumes:`:
     ```yaml
     volumes:
       # ... keep existing volume mounts ...
       - /opt/bisheng-ragflow/src/backend/bisheng:/app/bisheng
     ```
3. Recreate both containers:
   ```bash
   docker compose --env-file docker/.env -f docker/docker-compose.yml up -d backend backend_worker
   ```

---

## 6. 5-Minute Verification Checklist

Log into the BiSheng web UI (`http://<SERVER_IP>:3001`) as an **ordinary employee** and verify:

1. **Auto Dataset Creation**: Go to **Knowledge Space** → create a new space (e.g., `Test_Space_666`). Refresh your RAGFlow web UI — you will see a newly created dataset named `bs_t1_k..._Test_Space_666`!
2. **Silent Upload & DeepDoc Parsing**: Upload a PDF or Excel table in BiSheng. Wait for the status badge to turn **Parsed / Success**, then click the file name — you will see the chunks parsed by RAGFlow right inside BiSheng.
3. **Q&A & Source Citations**: Ask a question inside the Knowledge Space chat. BiSheng returns the answer along with clickable source document citations.
4. **Permission Isolation & Deletion**: Log in as a second employee who has no permission on that file and ask the same question — zero chunks are leaked. Delete the file in BiSheng — the document disappears from RAGFlow automatically.

---

## 7. Optional Tuning & Troubleshooting (FAQ)

### 1. Environment Variables Reference

| Variable | Default | Description |
| :--- | :--- | :--- |
| `USE_RAGFLOW` | `'false'` | **Master switch**: `'true'` enables RAGFlow; `'false'` instantly reverts to native BiSheng Milvus+ES |
| `RAGFLOW_BASE_URL` | `""` | Internal RAGFlow URL, e.g. `'http://192.168.1.100:9380'` |
| `RAGFLOW_API_KEY` | `""` | API key generated in RAGFlow (`ragflow-xxx`) |
| `RAGFLOW_EMBEDDING_MODEL` | RAGFlow default | Optional: Override embedding model for auto-created datasets (e.g. `'BAAI/bge-m3@Ollama'`) |
| `RAGFLOW_DEFAULT_PARSER_ID` | `'naive'` | Optional: Default parser template for non-table documents (spreadsheets auto-select `'table'`) |
| `RAGFLOW_PARSE_TIMEOUT` | Dynamic (10m–2h) | Optional: Max polling timeout in seconds for huge scanned PDFs |
| `RAGFLOW_DATASET_MAP` | `""` | Optional: Legacy static JSON map override (`'{"12":"ragflow_id"}'`), no longer needed for normal use |

### 2. Common Troubleshooting

* **Q: Uploaded files stay stuck on "Parsing" or fail immediately.**
  **A**: Check the Celery worker logs:
  ```bash
  bash scripts/deploy.sh logs worker
  ```
  The top 3 causes are:
  1. Forgot to add the 3 environment variables to `backend_worker`;
  2. Set `RAGFLOW_BASE_URL` to `127.0.0.1` instead of the host's real LAN IP (`127.0.0.1` inside a container points to the container itself!);
  3. Default Embedding model has not been configured in RAGFlow's **System Model Settings**.

* **Q: Do we need to recreate Knowledge Spaces that existed before enabling RAGFlow?**
  **A**: **No.** Lazy provisioning is built in: the moment anyone uploads a new file into an older space, BiSheng automatically creates its corresponding RAGFlow dataset and records the mapping.

* **Q: How do we roll back in an emergency if the RAGFlow server goes down for maintenance?**
  **A**: Change `USE_RAGFLOW: 'true'` to `'false'` in `docker/docker-compose.yml` and run `up -d backend backend_worker`. BiSheng reverts to its native engine within seconds.

---

## License

Released under the [Apache 2.0 License](LICENSE).
