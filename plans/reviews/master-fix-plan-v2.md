# 整体修复计划 v2（价值断链 + UI，91 项）

> 来源：chain-value-rnd（26）+ chain-value-business（27）+ ui-design-audit（38）。
> 核心症结：**提交→模板→handler 三套参数契约不一致，真实提交端到端可执行 0**；审核-分发闭环名存实亡。
> 分 4 路并行修复（文件边界互斥），TDD，P0-P3 全修。

## 修复路 A：提交契约统一 + 工作流入口 + 密级（核心 P0，13 项）
- 统一 submit/template/runtime handler 参数契约（单一真相：WorkflowDef.params_schema 驱动 submit 校验 + handler 输入）
- 工作流提交入口：submit API/UI 增 workflow_id 选择，135 工作流可提交端到端跑通
- 密级入口 + L3 强制（禁降级 L2）+ 审核人分离（非仅本人）+ 采纳分发策略（机密非强制 file_sync）
- 批量子任务/矩阵支持
- 边界：apiserver schemas/task_submit/template_support + tidal/workflow+clearance + agent-runtime handler 参数适配 + console 提交向导 + console/api/types.ts

## 修复路 B：审核-分发闭环 + 审核 UX（P0+P1，~15 项）
- 采纳→代码建 MR（默认）+ 分发回执 + review detail API 接入
- 审核卡片 diff/预览（等宽字体+/-着色）+ 任务详情 + 已采纳历史回访
- 批量采纳反馈摩擦：单次合并反馈替逐条弹窗
- 风险徽标/驳回对比度≥4.5:1
- 边界：apiserver review router/service + console review 组件

## 修复路 C：连接器 + 周期订阅（P1，~12 项）
- PLM/MES/QMS 连接器（大型科技制造企业 制造链）
- 周期订阅（14 条周期故事：周报/月结/合规巡检 cron 触发）
- 边界：mcpgateway adapters + apiserver subscription router/service + alembic

## 修复路 D：非审核 UI 打磨（P1/P2/P3，~20 项）
- 仪表盘空白/间距/层次；任务/MCP/凭据/结算页对比度/组件状态（loading/empty/error）/可访问性/响应式
- 边界：console 非 review 页 + 共享样式

## 验收
- 真实提交→执行→审核→采纳建 MR→反馈→度量 端到端跑通（代表性 大型科技制造企业/研发/职能故事各≥1）
- 135 工作流可提交；密级 L3 强制；周期订阅触发
- 核心循环 UX 闭环（决策上下文+分发回执+历史+低摩擦反馈）
- 全量+真实 PG 0 失败；UI 对比度达标
