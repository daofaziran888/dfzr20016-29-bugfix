# 客服意图自动分拣台

客服人员将用户咨询文本输入分拣台，系统基于本地规则匹配和文本相似度计算自动预测意图分类，低置信度转人工复核，复核结果回流参与下一次匹配优化。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 咨询登记 | `inquiry` | 咨询记录 | 用户编号、咨询内容、咨询渠道 |
| 意图预测 | `intent_predict` | 预测结果 | 原始咨询、预测分类、置信度分数 |
| 人工复核 | `human_review` | 复核记录 | 原预测分类、人工判定、修正原因 |
| 意图分类 | `category` | 意图类别 | 类别名称、关键词集、优先级 |
| 关键词库 | `keyword_lib` | 关键词 | 关键词、所属类别、匹配权重 |
| 相似案例 | `similar_case` | 历史案例 | 参考咨询、参考分类、相似度分值 |
| 用户反馈 | `feedback` | 反馈记录 | 关联咨询、反馈类型、反馈日期 |
| 转接路由 | `routing` | 路由规则 | 意图类别、目标坐席、转接条件 |
| 模型统计 | `model_stats` | 统计指标 | 统计日期、总预测量、准确率 |
| 批量导入 | `batch_load` | 导入批次 | 数据来源、导入数量、导入日期 |
| 坐席管理 | `agent` | 坐席信息 | 坐席姓名、技能组、在线状态 |
| 升级报送 | `escalation` | 升级记录 | 咨询编号、升级原因、当前处理 |
| 应答模板 | `template_reply` | 话术模板 | 模板名称、适用类别、话术内容 |
| 响应时效 | `sla` | 时效记录 | 咨询编号、首次响应、解决时长 |
| 质检抽样 | `quality` | 质检记录 | 被检咨询、质检标准、抽检评分 |
| 知识条目 | `knowledge` | 知识库 | 条目标题、所属分类、内容摘要 |
| 标注工具 | `label_tool` | 标注数据 | 原始文本、标注类别、标注人员 |
| 阈值配置 | `threshold` | 配置参数 | 参数名称、当前阈值、生效时间 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。

## 同文复核分歧与主管裁决（分拣台 `/desk/index.html`）

两条内容完全相同的反馈各自是带稳定身份的证据（`feedback.id` + 每次复核追加的
`feedback_revision`）。若它们按登记反序完成复核并给出不同主题，旧的按文本塌缩、
按 id 顺序最后写入的回流会让编号较高的旧决定覆盖最新判定。现在的办理规则：

1. **分歧不静默改派**：同文存在两个及以上不同的已确认结论、且没有当前有效裁决时，
   `/api/triage/predict` 返回 `suggested=null`、`state=divergence_open`，并在
   `divergence.evidence` 中逐条给出反馈编号、确切修订 id、主题、复核人与时间，
   同时标明 `evidence_mismatch=true`（所用分歧证据对不上）。
2. **人工分歧办理单**：主管在分拣台「人工分歧办理单」中按
   `[{feedback_id, revision_id}]` 引用 8、12 的特定修订并给出裁决主题，
   `POST /api/triage/adjudications` 立即返回 `受理编号`（`ADJ-YYYYMMDD-####`）。
   同一裁决（内容哈希或 `idempotency_key`）重复提交只生效一次，返回同一编号与
   `duplicate=true`。`GET /api/triage/adjudications/{no}` 按反馈编号和参与修订
   逐条核对（存在性、归属、标签一致性、是否已被更正替代）。
3. **三阶段分开办理**：裁决受理（已出编号，`accepted`）→
   `POST /api/triage/adjudications/{no}/release` 登记样本发布（`released`）→
   `POST /api/triage/adjudications/{no}/receipt` 登记模型样本接收回执（`effective`）。
   只有回执到达后裁决才成为「当前有效裁决」，后续同文预测以裁决主题为依据，
   响应状态为 `adjudication_effective`；受理中、回执未到的同文预测标记为
   `ruling_pending`（在途判断），其 `basis` 快照记录当时的待决受理单。
4. **历史可回查**：每次预测把当时实际使用的样本身份与裁决影响写入
   `feedback.basis_json`。`GET /api/triage/predictions/{id}/trace` 回答
   「这次模型到底受到哪一项有效裁决影响」，并给出同文证据时间线（含预测之后
   到达的反馈更正）；`POST /api/triage/predictions/{id}/recheck` 按当前生效
   裁决给出新建议，但不改写原预测保存的分数与样本。
5. **旧数据来历**：旧版只保存样本文字、没有修订身份的记录标记为
   `origin=legacy_text_only`、`provenance_verifiable=false`，界面显示
   「旧来历不可核实」，系统不按文本反推反馈编号。

主要接口（均在 `/api/triage` 下，另提供 `/api/divergence`、`/api/adjudications`
别名路由）：`GET /recent`、`POST /predict`、`POST /{id}/review`、
`POST /{id}/correction`、`GET /feedback/{id}`、`GET /divergences`、
`POST|GET /adjudications`、`GET /adjudications/by-evidence?feedback_ids=8,12`、
`GET /adjudications/{no}`、`POST /adjudications/{no}/release|receipt`、
`GET /adjudications/{no}/trace`、`GET /predictions/{id}/trace`、
`POST /predictions/{id}/recheck`。端到端场景测试见 `backend/tests/test_divergence.py`。
