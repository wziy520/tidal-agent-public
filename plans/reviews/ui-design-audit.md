# TidalAgent 控制台 UI/UX 设计审查

- 审查日期：2026-11-24
- 审查基准：`plans/specs/14-product-decisions.md`（核心循环、Q5/Q11/Q12/Q13/Q19）、`plans/specs/15-review-workbench.md`
- 实证方式：
  - 源码走查 `console/src/pages`、`components`、`hooks`、`api`、`i18n`
  - 视觉走查 `/tmp/tidal-shots/01-login..13-admin.png`
  - 复用 5173 dev server（MSW mock）实测，`agent-browser` 在 1440 / 1024 / 390 三档视口截图，覆盖 employee / platform-admin 两角色、选中态、批量弹窗、驳回弹窗、反馈弹窗
  - `axe-core 4.12.1` 自动审计（`wcag2a,wcag2aa`）+ `getComputedStyle` 实测对比度
  - 实测截图：`/tmp/ui-audit-review-fold.png`、`ui-audit-review-full.png`、`ui-audit-review-390.png`、`ui-audit-selected.png`、`ui-audit-batch.png`、`ui-audit-reject.png`、`ui-audit-feedback.png`、`ui-audit-dashboard2.png`、`ui-audit-showback-full.png`、`ui-audit-sched-full.png`、`ui-audit-mcp.png`、`ui-audit-credentials-full.png`、`ui-audit-usage.png`、`ui-audit-taskdetail.png`
- 范围限制：未接真实后端；未做深色模式（当前无深色主题）；未做真实读屏软件回归；antd 内部 `aria-describedby` 报错需人工复核。

---

## 0. 结论摘要

| 维度 | 评分 | 一句话判断 |
|---|---|---|
| 视觉打磨 | 6.5 / 10 | 品牌色与信息密度基本可控，但对比度、卡片空白、diff 可读性拖低质感 |
| 组件设计 | 7.0 / 10 | 审核组件拆分清晰、类型与 hooks 分层良好；缺统一 PageHeader/图表主题，a11y 语义不足 |
| 核心循环 UX | 6.0 / 10 | 入口与动作齐全，但「决策上下文 → 分发回执 → 反馈 → 回访」闭环不完整，反馈摩擦偏高 |
| 综合 | 6.5 / 10 | P0 功能已落地，距离「晨审循环体验」这一胜负手仍有明显打磨空间 |

**Top 3 设计问题**

1. **审核决策缺上下文、分发闭环不可见**：`GET /review/{task_id}` 已实现却未接线，卡片没有任务详情/步骤/日志入口；采纳前看不到分发目标（MR/文件同步），采纳后没有分发结果与回访入口。
2. **采纳后的反馈是高摩擦阻塞流**：每次采纳强制弹出 3 个必填项的反馈模态；批量采纳 N 项后连续弹出 N 次；「跳过」是二等按钮，且没有「稍后评价」承载位置。
3. **可访问性与细节打磨不足**：中/低风险徽标对比度仅 3.34/3.37，次级文本 3.31，「驳回」3.27，均低于 WCAG AA 4.5；diff 预览无等宽字体与 +/- 着色；仪表盘潮汐窗口卡存在约 240px 纯空白。

**问题计数**：P0 × 1，P1 × 13，P2 × 15，P3 × 9。

---

## 1. 视觉打磨评估（design-review）

### 1.1 做得好的地方

- **品牌基调统一**：主色 `#0e7490`、6px 圆角、深色侧栏 + 浅灰工作区，整体是克制的企业控制台气质。`App.tsx:27-34` 只做全局 token 覆盖，没有花哨主题。
- **无重度 AI-slop**：除登录页一处背景渐变外，没有玻璃拟态、霓虹发光、超大 emoji、无意义插图堆砌；卡片基本都有信息承载。
- **审核卡片结构合理**：标题 + 风险徽标 + 类型/时间/产物地址 + AI 自评 + 预览 + 动作区，信息顺序符合「先判断风险、再看依据、最后决策」。
- **任务详情页质量较高**：`ui-audit-taskdetail.png` 的二维信息表、状态时间线、深色日志区层次清晰，日志可读性好。
- **侧栏/顶栏稳定**：侧栏可折叠，顶栏只保留身份、角色、退出，没有多余入口。

### 1.2 间距节奏

- **页面头部间距不统一**：`ReviewWorkbench.tsx:92`、`DashboardPage.tsx:55`、`SchedulingPage.tsx:77` 使用 `marginBottom: 12`，而 `TasksPage.tsx:91`、`McpPage.tsx:132`、`CredentialsPage.tsx:40`、`SettlementsPage.tsx:85` 使用 16；标题有的 `margin: 0`，有的 `marginBottom: 4`。17 处页面各自复制标题块，导致节奏漂移（见 P2-7）。
- **审核卡片内部间距**：`ReviewCard.tsx:57` 的 `Space size={10}` 与区块内 `margin: '4px 0 0'` 混用，AI 自评、预览、动作区之间的呼吸感偏紧，尤其 12px 小标题与正文之间只有 4px。
- **仪表盘**：三张顶部卡片同一行，但潮汐窗口卡内容结束后留下约 240px 空白（`ui-audit-dashboard2.png`），节奏被卡片等高硬拉断。
- **用量页**：左侧趋势图与右侧配额卡等高，右侧内容只占上半部，留下约 300px 空白（`ui-audit-usage.png`）。

### 1.3 视觉层次与对齐

- **审核卡片双列时动作区不对齐**：第一张卡的动作在 y≈522，第二张在 y≈596；同一 Row 中卡片等高但内容不撑满，导致大片空洞且「采纳」按钮不在同一水平线（`ui-audit-review-fold.png`）。`ReviewWorkbench.tsx:133-147` 使用普通 `Row/Col`，没有把动作区固定到卡片底部。
- **仪表盘 Headroom 数值重复**：仪表盘内部渲染 `0.28`，下方又用 `28%` 大字重复表达（`HeadroomGauge.tsx:24-45`，`ui-audit-dashboard2.png`）。同一指标两种单位、两处主视觉，削弱层次。
- **调度页双标题、双 Tab**：外层「平台管理」H3（`AdminPage.tsx:28`）+ 内层「调度策略控制台」H3（`SchedulingPage.tsx:78`），视觉权重相同；外层横向 Tab 与内层 Tabs 样式接近，用户难以判断层级（`ui-audit-sched-full.png`）。
- **表头与内容对齐**：MCP 目录表格在 1440 下仍需要横向滚动，`映射角色` 被压缩为省略号，操作列固定悬浮，视觉重心被右移（`ui-audit-mcp.png`）。

### 1.4 色彩与对比度

用浏览器实测（白底、12–14px 文本）：

| 元素 | 实测颜色 | 对比度 | AA 4.5 结论 |
|---|---|---|---|
| 次级文本 `Typography.Text type="secondary"` | `rgba(0,0,0,0.45)` | **3.31:1** | 失败 |
| 中风险徽标 | `rgb(212,107,8)` on `rgb(255,247,230)` | **3.34:1** | 失败 |
| 低风险徽标 | `rgb(56,158,13)` on `rgb(246,255,237)` | **3.37:1** | 失败 |
| 高风险徽标 | `rgb(207,19,34)` on `rgb(255,241,240)` | 5.07:1 | 通过 |
| 「驳回」危险按钮 | `rgb(255,77,79)` on white | **3.27:1** | 失败 |

- axe 结果：审核页 13 个 `color-contrast` 节点，调度页 16 个，仪表盘 26 个；这不是个别页面问题，而是**全局 token 选择问题**（`App.tsx:27-34` 未覆盖 `colorTextSecondary` 与 Tag 调色板）。
- 图表使用 `@ant-design/plots` 默认浅色调色板（`UsageTrendChart.tsx:24-30`、`ShowbackPage` 趋势图），与品牌 teal 不一致；折线在白色背景上偏浅（`ui-audit-usage.png`）。
- 状态语义色基本正确：队列上升用红、下降用绿，风险三档有文案，不是纯颜色编码，值得保留。

### 1.5 字体与代码可读性

- **diff 预览是最大的字体问题**：`ReviewCard.tsx:18-29` 的 `PREVIEW_STYLE` 只设置 12px 与背景，没有 `fontFamily: monospace`，截图中的 diff 使用 UI 无衬线字体；`+/-` 行没有绿色/红色区分，没有行号，长路径靠 `wordBreak` 硬折行。审核员需要在密集文本中扫代码，这会显著降低准确率。
- 产物 URI 以 12px 次级色展示（`ReviewCard.tsx:63-65`），不可复制、无等宽字体、无 tooltip；hover 也无法查看完整地址。
- 数字排版：仅潮汐倒计时使用 `fontVariantNumeric: tabular-nums`（`WindowStatusCard.tsx:62-65`），KPI、表格金额、Token 数均为比例数字，纵向扫读时列不齐。
- 中英混排："diff" 硬编码在中文界面（`ReviewCard.tsx:90`），"Headroom"、"showback"、"chargeback"、"Band" 直接进入中文标题；部分属于领域词，但 "diff" 完全可以本地化为「变更摘要」。

### 1.6 一致性

- **页面骨架不统一**：17 个页面各自拼标题；任务详情用「返回 + 标题 + 刷新」横排（`TaskDetailPage.tsx:89-97`），其他页面是「标题 + 副标题」纵排；审核页 loading 用居中 `<Spin/>`（`ReviewWorkbench.tsx:123-126`），其余页面用 `PageSkeleton`。
- **任务类型选择态用蓝色** `#1677ff`（`StepTaskType.tsx:33-35`、`StepTemplate.tsx:67-72`），品牌主色是 teal `#0e7490`；选中卡片出现蓝色描边 + 蓝色浅底 + 蓝色「已选择」标签，与全局按钮/侧栏不一致（`ui-audit-tasknew-selected.png`）。
- **空态不统一**：审核/任务/图表使用 `EmptyState` 组件，凭据列表直接使用 antd Table 默认 `emptyText`（`CredentialTable.tsx` 末段），视觉上像「加载失败」而不是「尚无数据」。
- **日期格式不统一**：任务列表使用 `RelativeTime`（「13 分钟前」），审核卡片使用绝对时间 `formatDateTime`（`ReviewCard.tsx:60-62`）。

### 1.7 AI-slop 判断

整体**不属于**AI-slop：没有居中大标题+三列 feature card 的营销页结构，没有无意义渐变卡片、光晕、玻璃面板。

局部有两点轻微 slop 气味：

- 登录页全屏 `linear-gradient(135deg, #0f172a, #1e293b, #0e7490)` + 居中白卡（`LoginPage.tsx:69`），是典型「AI 生成的登录页」模板；作为内部系统可接受，但可改成纯色/品牌纹理，降低廉价感。
- 大量页面以「卡片套卡片」承载表单与图表（凭据、MCP、调度、用量），部分卡片内部又分块，层级靠边框堆叠而非留白/标题层级。

---

## 2. 组件设计评估（web-component-design）

### 2.1 拆分与复用

**优点**

- 审核域拆分清晰：`ReviewWorkbench`（页面编排）/ `ReviewCard`（单产物）/ `ReviewToolbar`（筛选批量）/ `RiskBadge` / `RejectDialog` / `EditAdoptModal` / `FeedbackModal`，职责单一，均导出显式 Props 接口。
- 领域组件按 feature 分目录（`components/review`、`scheduling`、`settlements`），符合「按领域而非按类型」的组织方式。
- `EmptyState`、`PageSkeleton`、`StateTag`、`ConfirmButton` 等通用件已抽取；`hooks/*` 按领域拆分，`queryKeys` 集中管理。
- 类型镜像完整：`api/reviewTypes.ts` 覆盖 ReviewItem / ReviewAction / 反馈 / 度量，snake_case 与后端一致。

**问题**

- **缺统一 `PageHeader`**：17 处重复标题+副标题逻辑，导致间距、返回按钮、刷新按钮位置各不相同；新增页面继续复制。
- **图表没有共享主题/封装**：`@ant-design/plots` 配置散落在 `HeadroomGauge`、`ThroughputChart`、`UsageTrendChart`、`AdoptionTrendChart`，颜色、轴标签、图例策略不一致；无法统一换色或做暗色模式。
- **审核详情能力存在但未用**：`api/review.ts` 的 `detail()` 无任何调用，`ReviewItem` 只有摘要字段；组件层没有 `ReviewDetailDrawer`，导致卡片被迫承载「决策所需的一切」，又承载不全。
- **`ReviewCard` 的 `busy` 粒度太粗**：页面把一个 `adoptMutation.isPending` 传给所有卡片（`ReviewWorkbench.tsx:139`），任一采纳进行中，全列表 checkbox/按钮全部禁用，没有「正在处理这一张」的局部反馈。
- **表格类组件宽度策略不统一**：MCP 使用 `scroll={{ x: 1280 }}` + 固定操作列，凭据 `x: 760`，结算 `x: 980`；在 1280 笔记本上，结算租户列会把 `t-team-data` 垂直折行（`/tmp/tidal-shots/08-settlements.png`）。

### 2.2 Props 与状态管理

- Props 接口总体干净：`ReviewCardProps` 把选择、采纳、驳回、修改后采纳拆成回调，页面持有状态，符合受控组件原则。
- **状态缺口**：
  - 审核队列没有分页/加载更多状态，`page: 1, limit: 50` 写死（`ReviewWorkbench.tsx:20-24`）。
  - 风险筛选变化不清空已选 id（`setRisk` 未联动 `setSelected`），被筛掉的 id 仍计入「已选 N 项」，但批量采纳只取当前渲染项（`ReviewWorkbench.tsx:68-69`）。
  - 批量采纳用 `Promise.all`（`:74-84`），任一失败即进入 catch，已成功项仍会被队列失效移除，但不给部分成功摘要、不推送已成功项的反馈，用户只看到一条通用错误。
  - 调度策略无 dirty 状态：保存按钮只在校验失败时禁用，未修改时仍可点；离开页面无未保存提示（`PolicyEditor.tsx:30-57`）。
- **加载/错误/空态覆盖**：审核、任务、仪表盘、调度、MCP、凭据均处理了 loading/error/empty，整体合格；差异在表现形式（Spin vs Skeleton vs Table 默认空态）。
- **不可变更新**：审核选择、调度草稿均使用复制/映射而非原地修改，符合项目编码规范，值得保留。

### 2.3 可访问性

axe 结果与人工检查合并：

- **对比度**：见 1.4，P0。
- **进度条无可访问名**：仪表盘租户用量 10 个 `Progress` 无 `aria-label`，axe 报 `aria-progressbar-name`（serious）；`TenantUsageTop.tsx:59-65`。
- **卡片不是列表/标题语义**：待审产物用 `Row/Col + Card`，卡片标题由 antd Card 渲染为 `div`，没有 `role="list"/"listitem"`，也没有 `aria-labelledby`；读屏用户无法感知「有 3 个待审产物」或按标题跳转。
- **动作按钮同名**：每张卡都有「采纳/驳回/修改后采纳」，可访问名完全相同（`ReviewCard.tsx:98-106`），读屏用户无法区分作用于哪一项；需 `aria-label="采纳：支付回调幂等修复"`。
- **评分控件可访问名含糊**：`Rate` 的每个星是 `radio "star star"`（`FeedbackModal.tsx:88-112`），两个评分组仅外层 `aria-label`，逐星无法读成「质量评分 1 星」。
- **图表无文本等价**：吞吐、用量、采纳率趋势均为 canvas/SVG，无 `aria-label`、无数据表替代；仪表盘 Headroom 有文字，但趋势图没有。
- **`<pre aria-label>` 不合规**：axe 报 `aria-prohibited-attr`（`ReviewCard.tsx:82,92`）；应改为 `<figure><figcaption>` 或给 `role="region"`。
- **键盘可达性**：主要按钮、复选框、Select 均可 Tab 到达；但采纳后焦点落在被移除的按钮上，没有 live region 宣告「已移除，队列还剩 N 项」。`App.tsx` 未使用 antd `App` 的 message 之外的 live region；反馈弹窗关闭后也不会把焦点送回原卡。
- **antd 内部 `aria-valid-attr-value`**：菜单项 `aria-describedby=":r3:"` 等报错为 axe incomplete，疑似 React 18 `useId` 冒号 ID 与 axe 解析问题；需读屏实测后决定是否升级/配置，暂列 P3。

### 2.4 响应式

- 1024：侧栏折叠为图标，审核单列，可用；但折叠后品牌只剩 "TidalAg..." 露出，侧栏头部文本未处理截断（`ui-audit-review-1024.png`）。
- 390：侧栏 68px 固定，内容区 322px；工具栏 Select 换行尚可，但：
  - 卡片 meta 行横向溢出：实测 `main.scrollWidth=410 > innerWidth=390`；产物 URI 的 `Typography.Text ellipsis` 在 flex 中宽度 373px，而卡片只有 246px（`ReviewCard.tsx:63-65`）。
  - 卡片标题被截断为「接口文档一致性巡检报…」，风险徽标仍占据右侧，标题可用宽度固定 168px。
  - 24px 高的 `size="small"` 按钮在触屏上偏小，低于 44px 推荐点击区。
- 1280：结算表格租户列折行；MCP 目录必须横向滚动；属于可接受但不够从容。

---

## 3. 核心循环 UX 评估

目标循环（14 号决策 §1）：**夜间批量执行 → 用户自主审核 → 采纳（→分发）→ 用户度量反馈**。

| 阶段 | 现状 | 评分 | 判断 |
|---|---|---|---|
| 入口 | 登录默认 `/review`（`router.tsx:36-37`），侧栏第一项「审核工作台」 | 7/10 | 符合 Q12，入口正确 |
| 待审队列 | 风险优先排序、风险筛选、卡片流 | 5/10 | 缺总量/风险概览、搜索、分页、历史 |
| 审核决策 | 采纳/驳回（附反馈重跑）/修改后采纳 | 6/10 | 动作齐全，缺任务上下文、分发目标、diff 可读性 |
| 分发 | 采纳后 toast「正在触发分发」 | 3/10 | 无目标预览、无结果回执、无 MR 链接 |
| 反馈 | 每次采纳弹反馈模态，3 项必填，可跳过 | 5/10 | 有闭环，但逐条阻塞、批量场景摩擦高 |
| 回访/追踪 | 采纳项从队列消失；任务详情无 review_state | 4/10 | 无法回看已采纳产物、无法确认分发结果 |
| **综合** | 功能覆盖 Spec 15 §1–§2，但体验闭环未闭合 | **6.0/10** | 下一阶段应优先补「上下文 + 回执 + 低摩擦反馈」 |

### 3.1 入口与首屏

- 默认首页正确，侧栏排序优于任务列表（任务在其后），符合「任务列表降二级」。
- **但首屏没有「今天要审什么」的全局感知**：顶部直接是筛选器，没有「待审 5 项 · 高风险 2 · 预计 20 分钟」这类工作量摘要；用户需要自己数卡片。
- **空态没有下一步**：`ReviewWorkbench.tsx:128-131` 只有一句「夜间批量执行完成后…」，没有「创建代码评审任务」「查看潮汐窗口倒计时」「查看上次执行」的 CTA。平台管理员登录后默认看到完全空白的审核工作台（`ui-audit-review-admin.png`），首体验较弱。

### 3.2 审核决策

- 风险优先排序 + 高/中/低徽标 + AI 自评，方向正确；驳回必须填写反馈，能反哺重跑，闭环设计好。
- **决策依据不足**：
  - 没有「查看任务详情/步骤产出/日志」入口；`GET /review/{task_id}` 已实现但未使用。
  - 没有「原始请求/任务标题之外的上下文」，例如涉及文件、变更行数、影响面。
  - diff 不是等宽字体、没有 +/- 着色，长 diff 被 168px 高度截断且需内部滚动。
- **采纳是不可逆的一键操作**（`ReviewCard.tsx:98`）：高风险项单击立即触发分发，无二次确认；低风险文件同步可能覆盖目标空间，但用户看不到目标。
- **批量采纳确认信息不足**：`ReviewWorkbench.tsx:150-160` 只显示「批量采纳 N 项产物？」和一段通用说明，不列标题、不列风险分布、不列分发目标；勾选中的高风险项也不会被单独提示。`Promise.all` 的部分成功/失败也没有结果页。

### 3.3 反馈闭环

- 反馈字段符合 Spec 15 §2：人时自评、质量、有用性、建议，且可跳过。
- **摩擦点**：
  1. 每次采纳后立即弹出，且 `time_saved_hours`、`quality_rating`、`usefulness` 三项必填；用户若只想快速采纳，需要点「跳过」。
  2. 批量采纳 N 项 → `feedbackQueue` 连续弹 N 次（`ReviewWorkbench.tsx:46-49,175-180`），每次都要跳过或填写，体验非常打断。
  3. 跳过不会留下「待评价」标记，之后无法补评；采纳项已从队列消失，也没有「已采纳」列表。
  4. 反馈提交成功后没有「查看价值看板」链接，度量价值不可见。
  5. 模态与采纳成功 toast 同时出现（`ui-audit-feedback.png`），注意力被两层提示分散。
- **低摩擦建议**：批量采纳只弹一次「为这 N 项打分」；单项采纳改为右下角非阻塞反馈卡/后续「待评价」入口；默认值用系数初估预填人时，星级可先不选但允许提交。

### 3.4 回访与追踪

- 采纳/驳回后项目从 pending 队列消失，无法回看；`ReviewListQuery.state` 虽支持其他状态，但 UI 固定 `state: 'pending'`（`ReviewWorkbench.tsx:20-24`）。
- 任务详情页没有 `review_state`、`adopted_at`、分发结果或「去审核」入口（`TaskDetailPage.tsx:89-155`），Spec 15 §1 要求 task 增 `review_state`，前端未呈现。
- 因此循环的最后一步「用户度量反馈 → 北极星指标」在产品上不可见，用户只能相信 toast。

---

## 4. 问题清单

> 证据格式：`文件:行号` 或截图路径；对比度为浏览器实测。工作量估算：S < 0.5d，M 0.5–2d，L > 2d。

### P0 — 阻断/严重可访问性

| ID | 问题 | 证据 | 修复建议 | 量 |
|---|---|---|---|---|
| **P0-1** | 全局文本/徽标对比度不达 WCAG AA，直接影响风险判断与「驳回」操作 | 实测：中风险 3.34、低风险 3.37、「驳回」3.27、次级文本 3.31（均 < 4.5）；axe：审核页 13 节点、调度 16、仪表盘 26 个 `color-contrast`；根因 `App.tsx:27-34` 未覆盖 `colorTextSecondary`，Tag 使用 antd 默认浅色底 | 在 `ConfigProvider` 覆盖 `colorTextSecondary`（建议 ≥ `rgba(0,0,0,0.65)`）、`colorTextTertiary`、`colorErrorText`；为 `RISK_META` 定义高对比前景/背景对（中风险用 `#ad4e00` 级别、低风险用 `#237804`）；「驳回」用 `#cf1322`；补 axe/对比度 CI 门禁 | S |

### P1 — 明显体验问题

| ID | 问题 | 证据 | 修复建议 | 量 |
|---|---|---|---|---|
| **P1-1** | 审核卡片缺任务上下文与详情入口，决策依据不足 | `api/review.ts` 的 `detail()` 无调用；`ReviewCard.tsx:40-95` 仅展示 AI 自评/摘要；`TaskDetailPage.tsx` 无 review 信息 | 接 `GET /review/{task_id}`，做右侧 Drawer：步骤产出、变更文件、日志、风险依据；卡片标题/「查看任务」链接到 `/tasks/:id` | M |
| **P1-2** | 采纳前看不到分发目标，采纳后没有分发回执 | `ReviewCard.tsx:98` 单击即采纳；`ReviewWorkbench.tsx:62,79` 只有「正在触发分发」toast；`ReviewItem` 不含分发目标 | 卡片底部展示「将创建 MR：repo/branch」或「同步至租户空间」；采纳后返回 `dispatch_status`/MR 链接，并在已采纳列表持续可见 | M |
| **P1-3** | 批量采纳确认信息不足，高风险无护栏，部分失败不可见 | `ReviewWorkbench.tsx:150-160` 仅通用文案；`:74-84` `Promise.all` + 单一 catch | 弹窗列出标题/风险/目标，按风险分组；高风险需显式勾选确认；逐项执行并汇总成功/失败，失败项保留可重试 | M |
| **P1-4** | 反馈逐条阻塞，批量采纳后连续 N 次弹窗，与「低摩擦」目标冲突 | `ReviewWorkbench.tsx:46-49,175-180`；`FeedbackModal.tsx:67-112` 三项必填 | 批量场景合并为一次「为 N 项打分」；单项改为非阻塞卡片或「稍后评价」；人时按系数预填；提供「全部跳过」 | M |
| **P1-5** | 队列只有 pending/前 50 条，无分页/历史/回访 | `ReviewWorkbench.tsx:20-24` 固定 `state:'pending', page:1, limit:50`；采纳后项消失 | 增加「待审/已采纳/已驳回」Tabs + 分页或无限加载；已采纳项展示分发状态、MR 链接、反馈入口 | M |
| **P1-6** | 默认首页无队列概览，空态无行动，首体验弱 | `ReviewToolbar.tsx:39-68` 以筛选器开头；`ReviewWorkbench.tsx:128-131` 空态无 CTA；`ui-audit-review-admin.png` 全空 | 顶部加「待审 5 · 高 2 · 今日已采纳 3」摘要；空态加「创建代码评审任务 / 查看窗口倒计时 / 查看价值看板」；管理员角色可默认 dashboard | S |
| **P1-7** | diff/代码预览不可读，产物地址不可复制 | `ReviewCard.tsx:18-29` 无等宽字体、无 +/- 着色、168px 高；`:63-65` URI 12px 无复制；`:90` 硬编码 'diff' | `font-family: ui-monospace`、+/- 行背景、行号、`展开`，复制按钮；URI 用 code + copy；中文化「变更摘要」 | M |
| **P1-8** | 仪表盘核心卡片大块空白、数值重复、图表轴拥挤且配色脱离品牌 | `WindowStatusCard.tsx:74` `height:'100%'`；`HeadroomGauge.tsx:24-45` 0.28 与 28% 重复；`ui-audit-dashboard2.png`；`UsageTrendChart.tsx:24-40` 默认浅色调色板 + 双图例；`ui-audit-usage.png` | 窗口卡去掉 `height:100%` 或补「下一窗口/本周期历史」；只保留一个 Headroom 主数值；统一图表主题（teal 系）、减少 x 轴刻度、移除重复 legend | M |
| **P1-9** | 可访问性语义缺失：进度条无名、卡片无列表/标题、同名按钮、图表无文本等价 | axe `aria-progressbar-name` 10 节点（`TenantUsageTop.tsx:59-65`）；`ReviewCard.tsx:98-106` 三按钮同名；`Rate` 星 radio 名 "star star"；图表无 aria/数据表 | 进度条加 `aria-label`；卡片容器 `role="list"`、标题 `aria-labelledby`；动作按钮 `aria-label="采纳：{title}"`；图表提供文字摘要或可展开数据表 | M |
| **P1-10** | 调度页双 H3、双 Tab、保存按钮悬在中部，层级与作用域不清 | `AdminPage.tsx:28` + `SchedulingPage.tsx:77-82`；保存区 `PolicyEditor.tsx:30-57` 位于暂停卡与 Band 卡之间；`ui-audit-sched-full.png` | 页面只保留一个 H1/面包屑；二级导航与页面 Tab 视觉区分；保存改为底部 sticky bar，显示 dirty 数、作用范围、离开拦截 | M |
| **P1-11** | 产品 IA 与 Q5 决策冲突：结算仍是一级导航且保留 chargeback，与 showback 并存 | `14-product-decisions.md` Q5/P1「chargeback 降级 showback，替代复杂结算」；`SideNav.tsx:107-115`；`SettlementsPage.tsx` 一级「结算中心」+ 生成结算单 | 将「结算」降级为「价值看板 → 账单/导出」子项，或改名「成本导出」；一级导航以「价值看板」为主；保留接口但隐藏 chargeback 流程 | M |
| **P1-12** | 任务详情与审核状态脱节，采纳后无法追踪 | `TaskDetailPage.tsx:89-155` 无 `review_state`/分发结果；`api/types.ts` 的 Task 无 review 字段；Spec 15 §1 要求 task.review_state | 任务详情增加「审核状态」块：待审/已采纳/已驳回、采纳时间、分发目标与结果、反馈摘要，并链接回工作台 | M |
| **P1-13** | 390px 下审核页横向溢出（WCAG 1.4.10 Reflow） | 实测 `main.scrollWidth=410 > innerWidth=390`；产物 URI 的 span 宽 373px，卡片仅 246px（`ReviewCard.tsx:63-65`）；`ui-audit-review-390.png` | meta 行允许换行/截断：`min-width:0` + `max-width:100%`，URI 单独一行 + 复制；移动端小于 480 时重新排布工具栏；在 320/360 加视口回归 | S |

### P2 — 打磨项

| ID | 问题 | 证据 | 修复建议 | 量 |
|---|---|---|---|---|
| **P2-1** | 双列审核卡片等高但内容不撑满，动作区不对齐、出现大片空白 | `ReviewWorkbench.tsx:133-147`；`ui-audit-review-fold.png` 第一张卡底部约 60px 空白、按钮 y 差 74px | 卡片改为 flex column，预览 `flex:1`，动作区 `margin-top:auto`；或按内容高度使用 masonry/单列 | S |
| **P2-2** | 工具栏无全选、无搜索、筛选项无数量，50 条时定位困难 | `ReviewToolbar.tsx:39-68`；`ReviewWorkbench.tsx` 无 select-all | 加「全选当前筛选」复选框、标题/产物搜索；筛选项显示计数（高 2、中 1、低 3） | S |
| **P2-3** | 切换风险筛选后已选 id 仍计入，批量作用范围与显示不一致 | `ReviewWorkbench.tsx:30,36,68-69`；`setRisk` 未清空 selected | `onRiskChange` 时 `setSelected([])`；或在工具栏明示「已选中有 2 项被筛选隐藏」 | S |
| **P2-4** | 全局 `busy` 一次采纳冻结全部卡片，无局部 loading | `ReviewWorkbench.tsx:38,139` 单一 `adoptMutation.isPending` | 维护 `pendingIds: Set`，按钮/卡片各自 loading；批量时显示每项状态 | S |
| **P2-5** | 审核 loading 使用居中 Spin，与其他页面 Skeleton 不一致，布局跳动 | `ReviewWorkbench.tsx:123-126` vs `PageSkeleton` | 使用 2 列卡片骨架，保持页面高度稳定 | S |
| **P2-6** | 「产物地址」标签下实际渲染的是 `diff_summary`，语义误导 | `ReviewCard.tsx:88-94`：标题为 `review.artifact`，内容固定 `item.diff_summary`；`ui-audit-review-fold.png` 中「产物地址」下是「文档变更摘要」 | 拆成「变更摘要」与「产物地址」两块；地址用 code + copy；补充真正 URI | S |
| **P2-7** | 页面头部 17 处复制，间距/返回/刷新位置不一致 | `ReviewWorkbench.tsx:92`、`TasksPage.tsx:91`、`McpPage.tsx:132`、`TaskDetailPage.tsx:89-97` 等 | 抽 `PageHeader`（title/subtitle/actions/back）统一 8/16 间距；任务详情改用它 | M |
| **P2-8** | 任务向导多一行冗余「第 1 步，共 6 步」，选中态蓝色与品牌 teal 冲突 | `TaskWizard.tsx:221` 可见 14px 文本 + Steps；`StepTaskType.tsx:33-35`、`StepTemplate.tsx:67-72` 使用 `#1677ff/#e6f4ff`；`ui-audit-tasknew-selected.png` | 该行改为 visually-hidden live region 或作为区块标题；选中态用 `token.colorPrimary`/`colorPrimaryBg` | S |
| **P2-9** | 用量图表双图例，前置 Tag 看似可交互；图表颜色/图例与品牌不一致 | `UsageTrendChart.tsx:30-40`：Tag 组 + chart `legend`；`ui-audit-usage.png` | 删除前置 Tag，保留一个 legend；或在 Tag 上加明确的筛选交互；统一 chart theme | S |
| **P2-10** | 凭据页表单占据首屏主位，提示重复，列表空态像错误 | `CredentialsPage.tsx:54-84` 全宽单列表单；重复 hint（表单内 + 底部）；`CredentialTable.tsx` 默认 emptyText；`ui-audit-credentials-full.png` | 表单折叠为「注册凭据」抽屉/按钮，列表置首；提示只保留一处；空态用 `EmptyState` 并给出绑定引导 | M |
| **P2-11** | MCP 目录每行都是 primary「启用」，视觉噪声大；表格横向滚动、角色列被压缩 | `CatalogTable.tsx:80-95` 每行 `type="primary"`；`:132` `scroll.x=1280`；`ui-audit-mcp.png` | 行内改 default/文本按钮，primary 只在首个推荐项；列优先级重排（名称、类别、认证、状态），工具数移入展开区 | S |
| **P2-12** | 结算表在 1280 宽度下租户 ID 垂直折行 | `/tmp/tidal-shots/08-settlements.png`；`SettlementTable.tsx` 租户列无宽度，`Typography.Text code` | 给租户列 `width: 150` 并 `ellipsis`，或去掉 code 样式；响应式隐藏次要列 | S |
| **P2-13** | 价值看板部门柱状图与下方明细表信息重复 | `ui-audit-showback-full.png`；`DepartmentRanking.tsx` | 保留图表时表格只展示 Top 3 + 展开；或图表仅在移动端降级为表格 | S |
| **P2-14** | 仪表盘 KPI 卡信息结构不一致：「今日准入/今日完成」无趋势，另两张有 | `QueueSummaryCards.tsx:23-35` | 四张统一为「值 + 环比/时段」；无数据时用占位而不是留空 | S |
| **P2-15** | 侧栏 13 项平铺，无分组；「新建任务」占用一级导航 | `SideNav.tsx:47-125`；`ui-audit-review-fold.png` | 分「工作台 / 执行 / 治理 / 设置」四组，用 antd Menu `type='group'`；「新建任务」改为任务页/工作台 CTA | S |

### P3 — nit

| ID | 问题 | 证据 | 修复建议 | 量 |
|---|---|---|---|---|
| **P3-1** | 登录页全屏三色渐变 + 居中白卡，模板感偏强 | `LoginPage.tsx:69`；`/tmp/tidal-shots/01-login.png` | 改纯色深底或低对比品牌纹理；保留单卡片即可 | S |
| **P3-2** | 18 处硬编码 hex/rgba 绕过设计 token | `StepTaskType.tsx:33-35`、`TaskLogViewer.tsx:101-102`、`MarginBars.tsx:22-24`、`LiveVolumePanel.tsx:35-37`、`QueueSummaryCards.tsx:18`、`TopBar.tsx:20` 等 | 收敛到 `theme` token 或 `constants/colors.ts`；图表/日志色板统一命名 | S |
| **P3-3** | 日期格式不统一：审核绝对时间 vs 任务相对时间 | `ReviewCard.tsx:60-62`；`TaskTable.tsx` 使用 `RelativeTime` | 统一「相对时间 + tooltip 绝对时间」 | S |
| **P3-4** | 中英混用：`diff`、`Headroom`、`showback`、`Band`、`chargeback` 直接进入中文文案 | `ReviewCard.tsx:90`；`HeadroomGauge` 标题；`SettlementsPage` 副标题 | 领域词保留英文时加中文括注；`diff` 改「变更摘要」 | S |
| **P3-5** | `<pre aria-label>` 属禁止属性，axe incomplete | `ReviewCard.tsx:82,92` | 用 `<figure><figcaption>` 或 `role="region"` + `aria-label` | S |
| **P3-6** | 修改后采纳/反馈弹窗关闭即丢弃内容，无确认 | `EditAdoptModal.tsx:26-40`；`FeedbackModal.tsx:27-40` | 有编辑内容时关闭前 `Modal.confirm`；或草稿自动保存 | S |
| **P3-7** | 预览 168px 固定高度截断，内部滚动无「展开」提示 | `ReviewCard.tsx:21` | 加「展开/收起」，或按内容高度 240–320 自适应 | S |
| **P3-8** | 采纳成功 toast 与反馈模态同时出现，注意力分散 | `ui-audit-feedback.png` | 反馈打开时抑制 toast，或把成功信息并入反馈标题区 | S |
| **P3-9** | antd Menu `aria-describedby` ID 含冒号，axe 报 incomplete；需读屏验证 | 审核/调度/仪表盘 axe `aria-valid-attr-value` 各 13–31 节点 | 用读屏（VoiceOver/NVDA）验证；必要时升级 antd 或配置 React `useId` 前缀，勿盲目改业务代码 | S |

---

## 5. 优先修复建议

### Sprint 1（先闭合核心循环，1–2 天）

1. **P0-1 对比度**：改 `ConfigProvider` token + 风险徽标自定义色 + 危险按钮色；这是全站最低成本、最高收益修复。
2. **P1-1 / P1-2 / P1-12**：接 `GET /review/{task_id}` 做详情 Drawer；卡片展示分发目标；任务详情增加 review 状态与分发结果。三者共同解决「决策没依据、采纳没回执、事后没追踪」。
3. **P1-5 / P1-6 / P1-3**：队列加「待审/已采纳/已驳回」+ 数量概览；批量弹窗列出条目与风险并逐项汇总结果。

### Sprint 2（降低摩擦与视觉打磨，2–3 天）

4. **P1-4**：反馈改为批量一次 + 可稍后评价；人时默认值。
5. **P1-7**：diff 等宽字体、+/- 着色、行号、展开、复制。
6. **P1-8 / P2-1 / P2-9**：仪表盘窗口卡空白、Headroom 重复、图表主题与刻度；审核卡片动作区固定底部。
7. **P1-10 / P1-11**：调度页单标题 + sticky 保存；结算降级进价值看板。

### Quick wins（半天内）

- P1-13 移动端 `min-width:0` / URI 换行。
- P2-3 筛选切换清空选择；P2-4 局部 loading；P2-6「产物地址」语义修正。
- P2-8 任务向导蓝色选中改 teal、冗余步骤行隐藏。
- P3-3 / P3-4 / P3-1 文案与登录页轻改。

### 验收与度量

- 设计验收：1440/1024/390（再补 320）四档截图；风险徽标、次级文本、危险按钮对比度 ≥ 4.5；axe `color-contrast` 0 violations（排除 antd 误报）。
- 核心循环埋点建议：`review_queue_view`、`review_item_expand`、`adopt_click`、`dispatch_result_view`、`feedback_open/submit/skip`、`feedback_batch_size`；重点看「采纳后 24h 反馈提交率」「批量采纳的平均中断次数」「已采纳回访率」。

---

## 6. 附录：实证摘录

- 对比度实测脚本结果：secondary 3.31、orange tag 3.34、green tag 3.37、red tag 5.07、danger 3.27。
- 390px：`innerWidth=390`、`main.scrollWidth=410`；`s3://tidal-artifacts/...` 元素宽 373px，卡片宽 246px。
- axe：审核页 `violations:1 (color-contrast 13 nodes)`；调度页 `color-contrast 16`；仪表盘 `aria-progressbar-name 10 + color-contrast 26`。
- 关键源码位置：
  - 审核页：`console/src/pages/ReviewWorkbench.tsx:20-24,46-49,68-84,123-148,150-180`
  - 审核卡：`console/src/components/review/ReviewCard.tsx:18-29,40-109`
  - 工具栏：`console/src/components/review/ReviewToolbar.tsx:39-68`
  - 反馈：`console/src/components/review/FeedbackModal.tsx:67-112`
  - 全局 token：`console/src/App.tsx:27-34`
  - 仪表盘：`console/src/components/dashboard/WindowStatusCard.tsx:74`、`HeadroomGauge.tsx:24-45`、`TenantUsageTop.tsx:59-65`
  - 调度：`console/src/pages/AdminPage.tsx:28`、`SchedulingPage.tsx:77-104`、`PolicyEditor.tsx:30-57`
  - 任务向导：`console/src/components/form/TaskWizard.tsx:219-226`、`StepTaskType.tsx:33-35`
  - 导航：`console/src/components/layout/SideNav.tsx:47-125`