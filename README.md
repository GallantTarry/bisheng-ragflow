<div align="center">

# BISHENG × RAGFlow 深度整合版

**让毕昇管人管账，让 RAGFlow 退居幕后干切文档和搜文档的苦力**

**[简体中文](README.md) | [English](README_EN.md)**

</div>

---

## 一、用一句话讲明白：这个项目做了什么？

原版 **BISHENG（毕昇）** 拥有极其成熟的企业级账号体系、多租户、多级文件夹权限、智能体（Assistant）和工作流编排界面；而 **RAGFlow** 拥有业界顶尖的 **DeepDoc 复杂 PDF 版面识别、跨页表格切分与混合检索能力**。

本项目把两者做成了**“前店后厂”**的无感融合：

* **前台掌柜（毕昇，员工唯一入口）**：普通员工每天登录的网页、看到的画面、点的每一个按钮（新建知识空间、建多级文件夹、传 PDF/Excel、设谁能看哪份文件、在聊天框提问），**跟原版毕昇 100% 一模一样，前端代码一行没改**，员工完全不知道背后还有个 RAGFlow。
* **后厨苦力（RAGFlow，纯幕后引擎）**：当员工在毕昇里点“上传文件”或“提问”时，毕昇后端在局域网内悄悄通过 HTTP API 把脏活累活（切 PDF、拆复杂表格、算向量、做混合检索）全派给内网的 RAGFlow 去干，干完再把结果包装成毕昇原版格式端给员工。
* **门禁绝不串门（文件级权限白名单）**：同一个知识空间里，哪怕员工 A 和员工 B 的文件存在同一个 RAGFlow 库里，提问时毕昇也会先用自己的权限系统（OpenFGA）算出**“当前提问的人有资格看哪几份文件”**，只把这几份文件的 `document_ids` 白名单递给 RAGFlow 去搜——**不该看的文件，连一个字都不会被搜出来**。

---

## 二、和早期“手动映射版”有什么区别？

| 对比维度 | 原版毕昇 | 早期静态映射版（3 文件只读版） | 本项目：全员全自动整合版 |
| :--- | :--- | :--- | :--- |
| **谁能用？** | 全员可用 | 仅管理员手动配好的固定库可用 | **全公司普通员工自由建空间、传文件** |
| **怎么传文档？** | 毕昇本地切分入 Milvus/ES | 管理员得去两个网页分别建库传文件 | **员工只在毕昇点上传，后台全自动推给 RAGFlow** |
| **需要改配置重启吗？** | 不需要 | 每建一个库都要改 `RAGFLOW_DATASET_MAP` 并重启 | **零人工干预、零重启，数据库自动记账映射** |
| **PDF / 复杂表格解析** | 基础解析器 | RAGFlow DeepDoc | **自动识别后缀：Excel/CSV 走 `table`，PDF/Word 走 DeepDoc `naive`** |
| **同空间多员工权限隔离** | 支持 | 不支持（按整库搜，容易越权漏数） | **严格文件级 `document_ids` 白名单隔离 + 二次兜底校验** |
| **覆盖哪些问答场景？** | 全场景 | 仅工作流检索节点 | **知识空间直接对话 + 智能体（Assistant）+ 工作流节点全覆盖** |
| **点进文档看切片列表** | 支持 | 点进去空白 | **透明代理 RAGFlow 切片查看、搜索、单段修改与删除** |

---

## 三、幕后全自动工作流程图（一看就懂）

```mermaid
flowchart LR
    subgraph Front["1. 员工日常操作（毕昇网页，0 变化）"]
        U["普通员工 A / B / C"]
        Act1["新建知识空间 / 文件夹"]
        Act2["上传或删除 PDF、Excel"]
        Act3["在空间 / 助手 / 工作流提问"]
        U --> Act1 & Act2 & Act3
    end

    subgraph BS["2. 毕昇后端（管人、管账、管门禁）"]
        Perm["OpenFGA 权限校验系统<br/>计算该员工可见的 file_ids"]
        DB[("MySQL 自动映射账本<br/>ragflow_space_map<br/>ragflow_file_map")]
        Worker["backend_worker (Celery)<br/>静默转发文件 + 每 3 秒轮询解析进度"]
    end

    subgraph RF["3. 内网 RAGFlow（纯幕后解析与检索引擎）"]
        RF_DS["自动建库 / 删库<br/>POST & DELETE /api/v1/datasets"]
        RF_DOC["DeepDoc 解析文档与表格<br/>/documents & /chunks"]
        RF_RET["按 document_ids 白名单精准检索<br/>POST /api/v1/retrieval"]
    end

    Act1 -->|"自动建库并记账"| DB
    DB <--> RF_DS
    Act2 -->|"入队异步任务"| Worker
    Worker -->|"流式传原文件 + 触发解析"| RF_DOC
    RF_DOC -->|"回写成功/失败状态"| Worker
    Worker -->|"记录毕昇文件ID ↔ RAGFlow文档ID"| DB
    Act3 --> Perm
    Perm -->|"查账本翻译成白名单"| DB
    DB -->|"携带 dataset_ids + document_ids"| RF_RET
    RF_RET -->|"反向还原毕昇 file_id 展示原文引用"| U
```

---

## 四、本项目到底改了哪些代码？（14 个后端文件导览）

> **前端 `src/frontend` 没有任何改动，也没有新增任何第三方 Python 依赖包。** 所有改造均收敛在 `src/backend` 内，并通过 `USE_RAGFLOW` 总开关控制，随时可一键切回原版。

### 1. 数据库“自动对照账本”层（记住毕昇 ID ↔ RAGFlow ID）
| 文件路径 | 作用说明（大白话） |
| :--- | :--- |
| `src/backend/bisheng/knowledge/domain/models/ragflow_mapping.py` | **新增**：定义 `ragflow_space_map`（空间对照表）和 `ragflow_file_map`（文件对照表），提供同步/异步读写接口，并支持热挂载自动建表。 |
| `src/backend/bisheng/core/database/alembic/versions/v3_1_0b2_ragflow_space_file_mapping.py` | **新增**：数据库启动升级脚本（容器启动跑 `alembic upgrade head` 时自动建好这两张表）。 |
| `src/backend/bisheng/core/database/tenant_filter.py` | **修改**：把这两张新表注册进毕昇的多租户隔离器，不同租户的数据天然隔离。 |

### 2. RAGFlow 通信客户端与核心调度大脑
| 文件路径 | 作用说明（大白话） |
| :--- | :--- |
| `src/backend/bisheng/knowledge/rag/ragflow_client.py` | **升级**：封装与内网 RAGFlow 通信的全部 HTTP 接口（建库、删库、传文件、设解析模板、触发解析、查进度、改删查切片、带白名单检索）及总开关判断。 |
| `src/backend/bisheng/knowledge/domain/services/ragflow_sync_service.py` | **新增**：核心编排大脑。负责并发防重自动建库、从毕昇 MinIO 取文件推给 RAGFlow、循环轮询解析进度、删文件联动清理、以及把毕昇文件 ID 翻译成 RAGFlow 白名单去检索。 |

### 3. “建库 / 上传 / 重试 / 删除”静默拦截钩子
| 文件路径 | 作用说明（大白话） |
| :--- | :--- |
| `src/backend/bisheng/api/services/knowledge_imp.py` | **修改**：拦截 Celery 首次上传与失败重试任务（`addEmbedding`）及删向量函数（`delete_vector_files`），开启开关后不再写本地 Milvus/ES，改为推给 RAGFlow 并回写状态。 |
| `src/backend/bisheng/worker/knowledge/file_worker.py` | **修改**：兼容知识空间里的“重新处理 / 重切分”按钮，点击后同样同步到 RAGFlow 重新解析。 |
| `src/backend/bisheng/knowledge/domain/services/knowledge_space_direct_delete_service.py` | **修改**：当员工在知识空间删单文件、删整个文件夹、清空空间或彻底删除知识空间时，同步删掉 RAGFlow 里的对应文档或整个 Dataset。 |

### 4. 全入口“文件级权限白名单”检索 & 切片详情页代理
| 文件路径 | 作用说明（大白话） |
| :--- | :--- |
| `src/backend/bisheng/knowledge/domain/services/knowledge_file_visibility_service.py` | **修改**：利用毕昇现成的权限引擎，导出当前提问员工有权访问的主版本文件 ID 列表（`list_retrievable_file_ids`）。 |
| `src/backend/bisheng/knowledge/domain/services/retrieval_engine.py` | **修改**：接管**“知识空间内直接对话”**和**“工作台检索”**，提问时强制带上该员工的 `document_ids` 白名单；若可见文件数为 0 直接拦截返回空。 |
| `src/backend/bisheng/knowledge/domain/services/space_flow_retrieval.py` | **修改**：接管**“智能体（Assistant）”**和**“绑定了知识空间的工作流节点”**，同样按开关执行文件级白名单检索。 |
| `src/backend/bisheng/workflow/common/knowledge.py` | **修改**：接管**“常规工作流知识库检索节点”**，支持动态映射表、元数据条件过滤与文件白名单，同时保留旧环境变量静态映射兜底。 |
| `src/backend/bisheng/workflow/nodes/qa_retriever/qa_retriever.py` | **保留兼容**：工作流 QA 知识库检索切流。 |
| `src/backend/bisheng/knowledge/domain/services/knowledge_service.py` | **修改**：① 建库/删普通库时联动 RAGFlow；② 代理文档详情页的**切片查看、关键词搜索、修改切片、删除切片**接口，员工点开文档看分段不再空白。 |

---

## 五、小白手把手部署教程（跟着做就能跑通）

整个部署只需要准备 **1 套内网 RAGFlow** + 给毕昇配 **3 行环境变量**。全程局域网通信，数据不出内网。

### 第 1 步：在 RAGFlow 网页准备 2 个信息（约 2 分钟）

1. 确保你的内网服务器已经跑起了 RAGFlow（**注意**：离线内网环境请务必使用 RAGFlow 官方完整版镜像，**不要用 `-slim` 精简版**，否则缺少内置模型和解析组件）。
2. 打开 RAGFlow 网页并登录：
   * **设好默认模型**：点击右上角头像 → **「模型提供商（Model Providers）」** → 在 **「系统模型设置（System Model Settings）」** 里选好你们内网的默认 **Embedding 模型** 和 **LLM 模型** 并保存（以后毕昇自动建库时就会默认用它）。
   * **复制 API Key**：点击左侧或右上角设置里的 **「API」** → 点击 **「API Key」** → 新建并复制这串密钥（长这样：`ragflow-xxxxxxxxxxxxxxxxxxxx`）。
3. 记下 RAGFlow 的内网访问地址，默认端口是 `9380`（例如 `http://192.168.1.100:9380`）。
   > 💡 **小贴士**：可以在毕昇所在的服务器上敲一行 `curl http://192.168.1.100:9380` 试试，只要有响应（哪怕返回 404 JSON）就说明网络是通的！

---

### 第 2 步：认识毕昇里的“两个双胞胎容器”（必看防踩坑！）

打开本项目的 `docker/docker-compose.yml` 你会看到，毕昇后端其实分成了**两个容器**同时干活：
1. **`backend`（前台接待员）**：负责接网页请求——建空间、算权限、提问检索、看切片列表归它管。
2. **`backend_worker`（后台搬运工）**：负责跑 Celery 异步苦力——**把员工上传的 PDF/Excel 搬运给 RAGFlow、盯着解析进度、异步删库归它管**。

> ⚠️ **防坑口诀**：下面配的 3 行环境变量，**`backend` 和 `backend_worker` 底下必须各粘一份，一个都不能漏！**

---

### 第 3 步：部署上线（以下两种方式任选其一）

#### 方式 A：标准镜像构建部署（推荐，适合全新安装或规范上线）

**1）在项目根目录打包新的毕昇后端镜像：**
```bash
cd /你的路径/bisheng-ragflow
docker build -t bisheng-ragflow-backend:latest src/backend
```

**2）如果是第一次部署毕昇，先初始化生成 `docker/.env` 配置文件：**
```bash
bash docker/install.sh --prepare-only
```
打开生成的 `docker/.env` 文件，找到 `BISHENG_BACKEND_IMAGE=` 这一行，改成你刚打好的本地镜像名：
```env
BISHENG_BACKEND_IMAGE=bisheng-ragflow-backend:latest
```

**3）打开 `docker/docker-compose.yml`，给 `backend` 和 `backend_worker` 加上 3 行环境变量：**
> ⚠️ **格式提醒**：本项目的 `docker-compose.yml` 里用的是 **`KEY: 'VALUE'` 冒号格式**（不要写成带短横线的 `- KEY=VALUE`，否则 Docker 会报 YAML 语法错）。

找到 `backend:` 下的 `environment:`，在末尾加上：
```yaml
  backend:
    # ... 上面的原有内容不用动 ...
    environment:
      # ... 原有环境变量保持不变 ...
      USE_RAGFLOW: 'true'
      RAGFLOW_BASE_URL: 'http://你的内网RAGFlow_IP:9380'
      RAGFLOW_API_KEY: 'ragflow-你刚才复制的密钥'
```

往下滑几行找到 `backend_worker:` 下的 `environment:`，在末尾加上**完全一样**的 3 行：
```yaml
  backend_worker:
    # ... 上面的原有内容不用动 ...
    environment:
      # ... 原有环境变量保持不变 ...
      USE_RAGFLOW: 'true'
      RAGFLOW_BASE_URL: 'http://你的内网RAGFlow_IP:9380'
      RAGFLOW_API_KEY: 'ragflow-你刚才复制的密钥'
```

**4）一键启动（或重启生效）：**
* 如果是**全新安装**毕昇：
  ```bash
  bash docker/install.sh
  ```
* 如果是**已经在跑的毕昇升级**：
  ```bash
  docker compose --env-file docker/.env -f docker/docker-compose.yml up -d backend backend_worker
  ```

---

#### 方式 B：免打包极速挂载升级（适合已有正在跑的原版毕昇，30 秒热升级）

因为本项目**没有新增任何第三方库**，且代码内置了数据库表自动检查创建，如果你服务器上已经有跑着的同版本毕昇，不想重新 `docker build`，可以直接把源码目录挂载进去覆盖：

1. 把本仓库代码放到服务器上（例如 `/opt/bisheng-ragflow`）。
2. 编辑你正在使用的 `docker-compose.yml`，在 `backend` 和 `backend_worker` 两个服务下：
   * 各自在 `environment:` 里加上上面那 3 行（`USE_RAGFLOW`、`RAGFLOW_BASE_URL`、`RAGFLOW_API_KEY`）；
   * 各自在 `volumes:` 里加一行代码挂载：
     ```yaml
     volumes:
       # ... 原有挂载保持不变 ...
       - /opt/bisheng-ragflow/src/backend/bisheng:/app/bisheng
     ```
3. 重启两个后端容器立即生效：
   ```bash
   docker compose --env-file docker/.env -f docker/docker-compose.yml up -d backend backend_worker
   ```

---

## 六、5 分钟验收测试（怎么确认大功告成了？）

部署启动后，用任意一个**普通员工账号**登录毕昇网页（默认 `http://服务器IP:3001`），按下面 4 步点一遍：

1. **测自动建库**：在毕昇左侧点「知识空间」→ 新建一个空间（比如叫 `测试空间666`）。此时切到 RAGFlow 网页刷新一下知识库列表，你会看到自动多出了一个 `bs_t1_k..._测试空间666` 的库！
2. **测静默上传解析**：回到毕昇的 `测试空间666`，点「上传文件」传一份复杂 PDF 或 Excel 表格。等状态从“解析中”变成绿色的 **“解析成功”**，点进这个文件名，能直接看到 RAGFlow 切出来的清晰段落列表。
3. **测问答与溯源**：直接在知识空间里向它提问文档里的内容，能准确答出并展示底部的来源文档引用卡片。
4. **测权限隔离与同步删除**：再换另一个没有该文件查看权限的员工账号提问同一问题，绝对搜不到任何内容；回到毕昇把该文件删掉，RAGFlow 对应库里的那份文档也会瞬间自动消失。

---

## 七、可选高级参数与常见问题急救包（FAQ）

### 1. 可选高级环境变量一览
除了必填的 3 项外，如有特殊需求可在 `backend` 与 `backend_worker` 中按需选配：

| 环境变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `USE_RAGFLOW` | `'false'` | **总开关**：`'true'` 走 RAGFlow；改成 `'false'` 重启即刻无损切回原版毕昇 Milvus+ES |
| `RAGFLOW_BASE_URL` | 空 | 内网 RAGFlow 地址，例如 `'http://192.168.1.100:9380'`（末尾不带斜杠也可） |
| `RAGFLOW_API_KEY` | 空 | RAGFlow 生成的 `ragflow-xxx` 密钥 |
| `RAGFLOW_EMBEDDING_MODEL` | 沿用 RAGFlow 默认设置 | 可选：强制指定自动建库用的 Embedding 模型名（如 `'BAAI/bge-m3@Ollama'`） |
| `RAGFLOW_DEFAULT_PARSER_ID` | `'naive'` | 可选：非表格类文档默认使用的解析模板（表格文件会自动识别走 `'table'`） |
| `RAGFLOW_PARSE_TIMEOUT` | 按文件大小动态计算（10 分钟～2 小时） | 可选：单个超大扫描件 PDF 最大等待解析秒数 |
| `RAGFLOW_DATASET_MAP` | 空 | 可选：兼容旧版手工静态映射 JSON（如 `'{"12":"ragflow_id"}'`），现在一般不再需要配置 |

### 2. 常见问题排查

* **Q：员工上传文件后一直转圈，或者显示“解析失败”怎么办？**
  **A**：直接看后台搬运工 `backend_worker` 的日志，一眼就能看到具体报错原因：
  ```bash
  bash scripts/deploy.sh logs worker
  ```
  90% 的原因是：① `backend_worker` 漏配了那 3 行环境变量；② `RAGFLOW_BASE_URL` 填成了 `127.0.0.1`（容器里的 `127.0.0.1` 指容器自己！请务必填**服务器真实局域网 IP**，如 `192.168.x.x`）；③ RAGFlow 网页右上角还没设置默认 Embedding 模型。

* **Q：以前在毕昇里早就建好的老知识空间，还要删了重建吗？**
  **A**：**不需要！** 代码做了“懒创建（Lazy Create）”兼容——老空间里只要新上传任意一份文件，后端发现账本里还没映射，就会自动在 RAGFlow 补建同名库并开始同步。

* **Q：万一内网 RAGFlow 机器临时停机维护，怎么紧急回退？**
  **A**：把 `docker-compose.yml` 里的 `USE_RAGFLOW: 'true'` 改成 `'false'`，执行 `up -d backend backend_worker` 重启，10 秒钟秒回毕昇原版引擎，业务不中断。

---

## 许可证（License）

本项目基于原版 BISHENG 开源协议（[Apache 2.0 License](LICENSE)）发布。
