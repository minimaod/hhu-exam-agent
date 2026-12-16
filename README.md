# 河海大学考试复习助手

面向高校期末备考场景的 AI 复习全栈 Agent 平台，已备案并部署公网运行。学生无需登录即可查找和下载历年原卷，登录后可围绕已审核真题、题目截图、手写解题过程与个人 PDF 讲义开展多轮复习。

- **在线访问**：[https://hhu-exam.online/](https://hhu-exam.online/)
- **问题反馈**：[GitHub Issues](https://github.com/minimaod/hhu-exam-agent/issues/new)

## 核心功能

| 模块 | 能力说明 |
| --- | --- |
| 历年试卷库 | 访客免登录浏览与下载 13 门课程、162 份历年原卷 PDF |
| 审核真题混合检索 | 检索 1,573 道已审核真题，支持按考点/题型筛选与原卷物理页溯源回看 |
| 图文辅导与拍照作答 | 支持题干文字、题目截图及手写解题过程照片输入，分步诊断、提示或生成变式练习 |
| 自适应冲刺计划 | 根据目标日期、每日时间、真实考情与学习记忆生成可编辑冲刺计划，按独立作答证据过关或重排 |
| 个人资料与 OCR 工作台 | 上传个人讲义或扫描 PDF，逐页 OCR 识别并在工作台按知识点双向联动笔记、知识图谱、自测与 AI 追问 |
| 错题本与跨会话记忆 | 记录错题、区分独立作答与看答案对照表现，支持用户纠正与持续排除失效记忆 |
| 账号防刷与计费隔离 | 支持邮箱验证码注册（含人机校验与频控）及邀请码兜底，免费体验额度用尽后可无缝配置个人 API Key |

## 系统架构与工程亮点

```text
React 19 + TypeScript + KaTeX (SSE 流式工作台 / 确认卡 / 知识图谱)
                        │
                        ▼  Nginx (HTTPS / 路径级限流 / SSE 透传)
FastAPI 分层服务 (鉴权与账号隔离 / 传输层发送前扣额 / Trace 与管理员诊断台)
   ├── 自研有界 Agent Loop (24 工具 Native Tool Calling / 权限与答案门禁 / Pending Action)
   ├── 双源 Agentic RAG (SQLite 事实库 + BM25 + BGE/Qdrant + RRF / 个人扫描 PDF 跨源翻页反查)
   ├── Context Engineering (单调前缀缓存稳定 / 主回复后置语义压缩 / 单题与纯概念快路径)
   └── 异步与存储演进 (SQLite 单机模式  ⇄  PostgreSQL 16 + 独立 Worker + Redis 7 + 独立 Qdrant)
```

1. **自研有界 Agent Loop 与安全边界**：不依赖重型黑盒框架，基于 Native Tool Calling 自研 24 工具调度循环，落地 `Plan → Execute → Diagnose → Adapt → Replan` 冲刺闭环；将权限校验、对象归属、版本校验与答案门禁下沉至服务端工具层，对敏感或歧义操作通过持久化确认卡（Human-in-the-Loop）挂起并支持断连幂等恢复。
2. **双源 Agentic RAG 与上下文工程**：公共真题库采用 BM25 + 本地 BGE / Qdrant 向量检索与 RRF 融合排序，按不可变 build 与原卷 SHA-256 指纹校验出处；私有讲义与扫描 PDF 支持 Agent 跨源翻页精读、提取考点反查真题与受控改写，正文隔离为不可信工具数据。长对话采用主回复落盘后触发的后置语义压缩，兼顾前缀缓存稳定与早期结论留存。
3. **Trace / Eval 闭环与推理成本治理**：记录从客户端首字渲染到后端阶段、工具执行及 Token 缓存命中的全链路轻量 Trace，支持管理员脱敏导出 Bad Case 并通过 CLI 离线/实模回归。通过动态工具裁剪、前缀缓存稳定与快路径优化显著降低单题延迟与推理费用；传输层采用发送前计数，支持站内免费额度与个人 API Key 计费隔离。
4. **多进程高并发演进**：默认支持 SQLite 单机快速启动，同时支持切换到 PostgreSQL 16 + 独立异步资料 Worker（`FOR UPDATE SKIP LOCKED` 队列领取、租约心跳、`fencing token` 防覆写与断点续跑）+ Redis 7 Lua 跨进程分通道限流 + 独立 Qdrant 服务（Alias 零停机切换与故障自动降级 BM25）。

> **版本说明**：仓库 `main` 包含最新研发完成的上下文压缩、Agentic RAG、自适应冲刺计划及多进程高并发架构代码；公网线上站点按稳定发布节奏灰度运行（公开代码不含真实原卷 PDF、已审核私有题库与生产密钥）。

## 目录结构

| 目录 | 说明 |
| --- | --- |
| `app/conversations/` | 自研有界 Agent Loop、24 工具协议、安全门禁、确认卡、后置语义压缩与历史管理 |
| `app/study_plans/` | 考情画像、自适应冲刺规划与作答驱动的诊断重排服务 |
| `app/question_bank/`、`app/questions/` | 审核真题事实库、BM25/Qdrant 混合检索、原卷指纹校验与故障降级 |
| `app/materials/` | 个人 PDF 解析与 OCR、复习工作台产物、PostgreSQL 持久任务队列与独立 Worker |
| `app/memory/`、`app/mistakes/` | 可追溯跨会话学习记忆与错题本 |
| `app/quota/`、`app/auth/`、`app/model_settings/` | 邮箱/邀请码鉴权、传输层扣额、Redis 跨进程限流与个人 API Key 隔离 |
| `app/tracing/`、`evals/` | 全链路轻量 Trace、脱敏 Bad Case 导出与离线/实模评测脚本 |
| `app/db/`、`tools/` | SQLite/PostgreSQL 双库契约、双向迁移、Qdrant 版本发布与双进程压测演练工具 |
| `frontend/` | React 19 + TypeScript + Vite + Tailwind + KaTeX 前端应用与流式工作台 |
| `tests/` | 后端单元、集成、迁移与多进程并发自动化测试套件 |

## 本地运行

### 1. 基础环境与单机模式（SQLite）

准备 Python 3.12、Node.js 24、`uv` 和 `pnpm`。将 [.env.example](.env.example) 复制为根目录 `.env` 并填写模型接口配置（密钥仅保存在本地后端 `.env`）。

```powershell
# 启动后端
uv sync
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

另开终端启动前端：

```powershell
cd frontend
pnpm install --frozen-lockfile
pnpm dev
```

访问 `http://127.0.0.1:5173`（Vite 自动将 `/api` 代理至后端），OpenAPI 文档位于 `http://127.0.0.1:8000/docs`。首次注册可通过命令行生成邀请码或按 `.env.example` 配置邮箱验证码：

```powershell
uv run python -m app.auth.cli create-invite --label "本地测试" --expires-in-days 7
```

### 2. 多进程模式（PostgreSQL + Redis + 独立 Worker + 远程 Qdrant）

在 `.env` 中配置 `HHU_STUDY_DB_BACKEND=postgres`、`HHU_PG_DSN`、`HHU_REDIS_URL`、`HHU_MATERIAL_WORKER_MODE=queue` 及 `HHU_QDRANT_URL` 后，可并行启动多个 FastAPI 进程（以不同 `HHU_NODE_ID` 区分）与独立资料 Worker：

```powershell
uv run python -m app.materials.worker
```

数据库双向迁移与 Qdrant 零停机发布工具位于 `tools/r010_pg_migrate.py` 与 `tools/r010_qdrant_publish.py`。

### 3. 本地数据与测试

- 仓库自带公开试卷目录 [data/papers/catalog.json](data/papers/catalog.json)；真实原卷 PDF、已审核题库与本地学习库需另行准备。
- 后端测试：`uv run pytest tests -q`
- 前端检查与构建：`cd frontend && pnpm typecheck && pnpm test && pnpm build`
