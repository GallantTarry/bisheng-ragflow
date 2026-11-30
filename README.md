# BISHENG（毕昇）对接内网 RAGFlow 知识库说明
![图解.png](%E5%9B%BE%E8%A7%A3.png)
![嵌入知识库.png](%E5%B5%8C%E5%85%A5%E7%9F%A5%E8%AF%86%E5%BA%93.png)
本项目在原版 BISHENG 后端中新增了 RAGFlow 检索适配层。启用后，**用户界面、账号权限和工作流编排仍使用毕昇，底层的复杂文档解析与检索由内网部署的 RAGFlow 引擎完成**。两套系统通过局域网 HTTP API 通信，无外网流量。

---

## 一、前提条件

1. **内网已部署 RAGFlow**（离线环境请使用官方完整版 Docker 镜像，勿用 `-slim` 精简版）。
2. 毕昇后端服务器能够通过内网 IP 和端口（默认 `9380`）访问到 RAGFlow 服务。
3. RAGFlow 与毕昇均配置为调用内网本地模型（大模型 / Embedding / Rerank），确保数据不出内网。

---

## 二、核心改动文件

| 文件路径 | 作用 |
| :--- | :--- |
| `src/backend/bisheng/knowledge/rag/ragflow_client.py` | 新增：内网 RAGFlow HTTP 客户端及总开关控制 |
| `src/backend/bisheng/workflow/common/knowledge.py` | 修改：拦截工作流文档知识库检索，按映射切流至 RAGFlow |
| `src/backend/bisheng/workflow/nodes/qa_retriever/qa_retriever.py` | 修改：拦截工作流 QA 节点检索，按映射切流至 RAGFlow |

---

## 三、部署与配置步骤

### 1. 在 RAGFlow 准备知识库与密钥
1. 登录内网 RAGFlow 网页，新建知识库并上传、解析文档。
2. 在浏览器地址栏复制该知识库的 **`dataset_id`**（`id=` 后面的字符串）。
3. 在 RAGFlow 右上角个人设置中生成一个 **`API Key`**。

### 2. 在毕昇中建立占位知识库
1. 登录毕昇网页，新建一个同名知识库（仅用于界面选择和权限分配，无需在毕昇内重复上传文档）。
2. 在浏览器地址栏记下该知识库的数字 ID（例如 `12`）。

### 3. 更新毕昇后端并配置环境变量
使用本仓库代码重新构建后端镜像（或将上述 3 个 `.py` 文件挂载覆盖到现有后端容器），并在毕昇的 `docker-compose.yml` 后端服务中添加以下环境变量：

```yaml
environment:
  # 总开关：true 启用 RAGFlow 检索，false 恢复毕昇原版检索
  - USE_RAGFLOW=true
  # 内网 RAGFlow 服务地址
  - RAGFLOW_BASE_URL=http://<内网RAGFlow_IP>:9380
  # RAGFlow API Key
  - RAGFLOW_API_KEY=ragflow-xxxxxxxxxxxxxxxx
  # 知识库 ID 映射：{"毕昇知识库ID": "RAGFlow的dataset_id"}，支持配置多个
  - RAGFLOW_DATASET_MAP={"12":"ragflow_dataset_id_xxx"}
