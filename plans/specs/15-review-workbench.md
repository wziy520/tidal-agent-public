# P0 自主审核工作台 + 用户度量反馈 + 代码 Review 楔子

> 共识基准：14-product-decisions.md。核心循环：夜间批量执行 → 用户自主审核 → 采纳 → 用户度量反馈。
> 本 Spec 定义 P0 实现。遵循契约§9 信封 + API 全面对齐（api-alignment-audit 修复后）。

## 1. 自主审核工作台（用户随时自助审核，登录默认首页）

### 后端 API（apiserver，owner-scoped，RBAC employee+）
- `GET /api/v1/review/queue?state=pending&risk=&page=&limit=` → 当前用户待审产物列表
  （产物级：task_id/title/task_type/artifact_uri/diff_summary/ai_self_review/risk_level/created_at）。
  风险排序：high→medium→low；仅返回 owner_uid==当前用户 且 task 终态 SUCCEEDED 且有产物。
- `GET /api/v1/review/{task_id}` → 产物详情（diff/文档预览 + AI 自评 + 步骤产出 + 风险标记）
- `POST /api/v1/review/{task_id}/adopt` → 采纳：标记 adopted + 触发 distributor
  （代码 MR-only / 文件自动同步用户租户空间 + IM 通知）；写审计；记采纳事件（度量）
- `POST /api/v1/review/{task_id}/reject` body{feedback, rerun: bool} → 驳回：
  rerun=true 附反馈重跑（新任务关联原任务）；否则标记 rejected；反馈存任务记录
- `POST /api/v1/review/{task_id}/adopt-with-edits` body{edited_artifact} → 人工修改后采纳
- 模型：ReviewItem / ReviewAction（frozen）；task 增 review_state(pending/adopted/rejected/adopted_edited) + adopted_at

### 前端（console，默认首页 /review）
- 产物卡片流：每卡片 diff/文档预览 + AI 自评摘要 + 风险徽标 + 采纳/驳回/修改后采纳按钮
- 批量采纳（多选）+ 风险筛选/排序 + 驳回反馈对话框（rerun 开关）
- 采纳后弹出**用户度量反馈表单**（见§2）
- 登录后默认路由 /review（原 /tasks 降二级导航）

## 2. 用户度量反馈（采纳后用户主动提交）

- `POST /api/v1/tasks/{task_id}/feedback` body{time_saved_hours: float, quality_rating: 1-5,
  usefulness: 1-5, suggestions: str} → 存 FeedbackRecord（owner_uid/task_id/...）；写审计
- `GET /api/v1/tasks/{task_id}/feedback` → 查反馈
- 模型：FeedbackRecord（frozen）；反馈反哺北极星（实际人时校准估算系数）+ agent 改进（suggestions 入任务记录）
- 前端：采纳成功后反馈表单（人时自评/质量星级/有用性/建议），可跳过

## 3. 度量与 showback 看板

- `GET /api/v1/metrics/adoption?period=&tenant=` → 采纳率 = adopted/(adopted+rejected) + 趋势
- `GET /api/v1/metrics/value?period=&tenant=` → 节省人时 = Σ(系数初估 + 用户反馈校准) + 任务数 + 质量均分
- `GET /api/v1/metrics/showback?period=` → 部门/租户价值看板（用量+人时+采纳率，替代复杂结算）
- 人时系数 config（review=0.5/单测=1.0/文档=0.3，可配置）；用户 feedback.time_saved 优先于系数
- 前端：showback 看板页（趋势图 + 部门排行 + 质量分布）

## 4. 代码 Review 楔子（端到端打通 + 标杆）

- 复用 review task_type + workflow def（US-1xx review 类）+ 共享引擎 + review handler
- 标杆配置：平台研发团队租户；预置代码 Review 模板（git_clone→llm_review→risk_flag→artifact→待审）
- 端到端：提交代码 Review 任务→夜间执行→产物入 review queue→用户自主审核→采纳建 MR→反馈→度量
- 推广物料：标杆案例模板（节省人时/采纳率展示）+ 快速开始文档

## 5. 文件边界与 TDD

- 后端：services/apiserver/routers/{review,feedback,metrics}.py（新）+ services/{review_service,feedback_service,metrics_service}.py
  + schemas + tidal/models.py（ReviewItem/FeedbackRecord additive）+ alembic 迁移 + tests/unit/apiserver/{review,feedback,metrics}
- 前端：console/src/pages/ReviewWorkbench.tsx + components/review/* + api/{review,feedback,metrics}.ts
  + mocks + 路由默认 /review + tests
- 楔子：agent-runtime/workflows/（code_review 模板）+ 标杆配置 + scripts/demo_code_review.sh
- TDD：review queue owner 隔离/采纳触发分发/驳回重跑/反馈存储/采纳率计算/人时校准/越权 先行
- 覆盖率≥85%；API 契约对齐（前端类型↔后端 schema↔MSW）；保持全量绿

## 6. 验收

- 用户登录默认见待审产物卡片流；采纳→代码建 MR/文件同步+通知；驳回可附反馈重跑
- 采纳后提交反馈（人时/质量/有用性/建议）入库
- 采纳率/节省人时/showback 看板可查
- 代码 Review 楔子端到端跑通（fake e2e + 标杆配置）
- 全量回归绿 + API 对齐≥95%
