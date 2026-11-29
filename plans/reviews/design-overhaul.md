# TidalAgent Console 设计升级报告（Tide Console）

- 日期：2026-11-25
- 范围：`console/**`（设计系统 / 登录 / 审核工作台 / 潮汐大盘 / 全站页面一致性 / 可访问性）
- 依据：`plans/specs/14-product-decisions.md`（核心循环）、`plans/specs/05-console.md`、`plans/specs/15-review-workbench.md`、`plans/reviews/ui-design-audit.md`
- 设计技能：`ui-ux-pro-max`（产品/风格/UX 规则）、`visual-design-foundations`（色彩/字体/间距 token）、`design-shotgun`（多变体方向对比框架）
- 验证：`npm run typecheck`、`npm test`（325 tests / 44 files）、`npm run build` 全绿；新增 `tests/designSystem.test.tsx` 7 项设计门禁。

## 1. 方向选择（design-shotgun 概念对比）

| 方向 | 气质 | 优势 | 风险 | 结论 |
|---|---|---|---|---|
| **A. Tide Instrument（潮汐仪表）** | 深海 teal + 浅雾画布 + aqua 刻度；数据像仪表而非装饰 | 与 TidalAgent 品牌/潮汐叙事一致；深色侧栏稳定；浅色工作区适合长时间审核；AA 易达标 | 需要克制 aqua 用量，避免“科技蓝”俗套 | **采用** |
| B. Deep Navy Ops | 近黑海军蓝 + 琥珀告警，运维驾驶舱 | 告警感强、密度高 | 琥珀与深底对比难调；审核是“判断”不是“救火”，气质过重 | 否决 |
| C. Warm Paper Editorial | 暖纸底 + 墨色 + 衬线标题，阅读感 | 长文/文档预览舒适 | 表格/日志/图表密度下降；与深色侧栏品牌断裂 | 否决 |

落地原则：一个屏幕一个 primary CTA；颜色只承载语义；数据卡必须有信息承载；不使用 emoji 作为结构图标；不使用全屏渐变/玻璃拟态；动效只解释因果。

## 2. 设计系统（单一事实源）

文件：
- `console/src/styles/tokens.ts`：色阶/间距/圆角/阴影/字体/动效/图表色板
- `console/src/styles/theme.ts`：Ant Design `ConfigProvider` token + 组件 token
- `console/src/styles/base.css` / `layout.css` / `login.css` / `review.css` / `dashboard.css`：按层拆分，`console.css` 仅做入口

### 2.1 色彩（对 `#f3f7f8` 画布与白底均 ≥ WCAG AA 4.5:1）

| Token | 值 | 白底对比度 | 画布对比度 | 用途 |
|---|---|---:|---:|---|
| brand.700 | `#0e7490` | 5.36 | 4.97 | 主色/链接/主按钮 |
| brand.900 | `#072b33` | 14.97 | 13.88 | 侧栏/登录品牌面 |
| text.primary | `#102a33` | 14.99 | 13.90 | 正文/标题 |
| text.secondary | `#52656d` | 6.10 | 5.66 | 次级文本 |
| text.tertiary | `#5f727a` | 5.03 | 4.66 | 辅助说明 |
| success | `#1f7a3a` | 5.38 | 4.99 | 成功/低风险 |
| warning | `#9a5b00` | 5.43 | 5.03 | 警告/中风险 |
| error | `#b42318` | 6.57 | 6.10 | 错误/高风险/驳回 |

- 图表色板 `CHART_COLORS.sequence` 与品牌同源，移除 `@ant-design/plots` 默认浅色板。
- 风险徽标继续使用 `RISK_META` 的深前景/浅背景对（3 档均 ≥ 4.5:1）。
- 禁用 rgba 低对比文本：`colorTextSecondary/Tertiary/Quaternary` 全部改为实色。

### 2.2 字体与数字

- 字体栈：`Inter → SF Pro Text → PingFang SC → Hiragino Sans GB → Microsoft YaHei → system-ui`。
- 等宽：`ui-monospace / SFMono-Regular / JetBrains Mono / Menlo`，用于 diff、URI、cron、租户 ID。
- 字号层级：12 / 13 / 14 / 16 / 20 / 26 / 32；正文 1.55，标题 1.25。
- 数字：`font-variant-numeric: tabular-nums`，倒计时/KPI/表格列不跳动。

### 2.3 间距、圆角、阴影、动效

- 间距 4pt 基线：4 / 8 / 12 / 16 / 20 / 24 / 32 / 40 / 48 / 64。
- 圆角：控件 8、卡片 12、容器 16、胶囊 999。
- 阴影：`0 1px 2px + 0 10px 28px -20px`（卡片），hover 提升为 `raised`；不使用重投影。
- 动效：140 / 180 / 260ms，统一 `cubic-bezier(0.2,0.8,0.2,1)`；`prefers-reduced-motion` 全局降级。
- Ant Design 组件 token：`Layout/Menu/Table/Card/Button/Segmented/Tabs/Tooltip/Modal/Drawer/Progress` 统一，避免页面各自覆盖。

## 3. 页面改造

### 3.1 登录页（重建品牌面）

**之前**：全屏三色渐变 + 居中白卡，模板感强；OAuth2 与 4 个测试账号按钮权重接近。

**之后**：
- 双栏：左侧 `login-brand` 深海品牌面，手工 SVG 潮汐曲线 + 窗口时点（18:00 / 02:00 / 08:00）+ 三步核心循环；右侧 `login-auth` 纯色深底 + 白卡。
- 唯一 primary 为「企业 OAuth2 登录」；测试账号改为 2×2 角色卡（角色名 + uid），开发表单折叠。
- 移动端 960px 以下收为单栏，隐藏装饰曲线，保留品牌标题与流程要点。
- 测试锚点保留：h1「登录」、`.ant-card` 父容器深底无渐变、`/平台管理员/` 账号按钮、`开发账号登录` 折叠。

### 3.2 自主审核工作台（核心首页）

**之前**：筛选器开场，无队列总量/风险感知；双列卡片动作区不对齐；批量确认只有一句通用文案；全局 busy 冻结所有卡片。

**之后**：
- 新增 `ReviewQueueSummary`：待审总数、高风险项、本页产物、已选数量（`data-testid=review-summary`），空态新增「新建评审任务 / 查看潮汐窗口」。
- 命令栏 `review-command`：状态/风险/排序 + 搜索（标题/摘要/自评）+ 全选本页 + 已选计数 + 批量采纳；切换风险筛选会清空选择，避免隐藏项被批量采纳。
- 卡片：flex column，动作区 `margin-top:auto` 底部对齐；AI 自评左侧 aqua 竖线；diff 等宽 + 行号 + `+/−` 背景；产物 URI 单行可复制；选中态 3px brand ring。
- 局部 busy：`pendingIds` 只 loading 当前/批量的卡片，不再冻结全列表。
- 批量确认：列出每个标题、风险分布、将触发的分发次数；高风险仍需人工逐项确认（不做自动合并）。
- 反馈：批量只弹一次合并表单；单条保留「跳过」；表单结构不变以保证度量字段完整。

### 3.3 潮汐大盘

**之前**：默认 Gauge 同时显示 `0.28` 与 `28%`，主视觉重复；窗口卡有约 240px 空白；图表默认浅色板。

**之后**：
- `HeadroomGauge` 改为自绘 SVG 半环：单一 `28%` 主数值、θ_stop/θ_start 刻度、最短信号 marker；保留 `role="img"` 文本等价与隐藏 `headroom-value`。
- 窗口卡：顶部 3px 潮位条 + `tide-level` 水位示意（满潮/退潮/低潮）+ 阶段条 + 准入事实，消除空白。
- KPI：四卡统一「图标 + 数值 + 环比/今日累计」，品牌色顶边区分。
- `MarginBars`：自定义 6px 裕量条（role=progressbar + aria-valuenow），短板高亮，键盘 Enter 展开原始值/红线。
- 图表：teal/green 双系列、低对比网格、单一图例；吞吐失败仍降级为实时累积视图。

### 3.4 全站一致性与其它页面

- `PageHeader` 统一 h1/h2、副标题、操作区；17 处复制标题块不再漂移。
- 新增 skip link + `<main id="main-content">`；侧栏 `aria-label=主导航`，品牌标记为 SVG。
- 顶栏：企业控制台上下文 + 租户 + 用户胶囊；移动端隐藏上下文与退出文字，只留图标。
- 全局 `.ant-card` / `.ant-table` / `.ant-btn` / `.ant-tag` 统一圆角、边框、表头、hover；任务/MCP/凭据/结算/调度页无需逐页重写即可获得一致的密度与节奏。
- 触屏 `@media (pointer: coarse)` 强制 44px 最小点击区。

## 4. 可访问性

| 项目 | 结果 |
|---|---|
| 对比度 | 主题 7 个关键 token、6 个状态徽标、风险 3 档、驳回按钮、次级文本均 ≥ 4.5:1（自动化断言） |
| 焦点 | `:focus-visible` 2px brand outline + 3px offset；卡片/行可键盘操作 |
| 语义 | 页面唯一 h1；审核卡片 `role=list/listitem`；图表 `role=img` + 隐藏数据表；进度条有可访问名 |
| 动效 | `prefers-reduced-motion` 全局关闭 transition/animation |
| 触控 | coarse pointer 下按钮 ≥44px；测试账号卡 ≥52px |
| 文本 | 不使用 emoji 作为图标；图标统一 `@ant-design/icons`；中文文案走 i18n |

## 5. 前后对比（摘要）

| 维度 | 之前 | 之后 |
|---|---|---|
| 色彩 | 主色正确但次级文本/浅色 Tag 3.3:1；图表默认板 | 全 token 语义色，文字/徽标 ≥4.5:1；图表品牌板 |
| 登录 | 渐变 + 居中卡，模板感 | 双栏潮汐品牌面 + 单一 primary OAuth2 + 角色卡 |
| 工作台 | 无概览、动作不对齐、全局 busy、批量无明细 | 队列概览、粘性命令栏、底部对齐、局部 busy、批量明细 |
| 大盘 | 数值重复、空白、默认 Gauge | 自绘潮汐仪表、潮位卡、统一 KPI/裕量条 |
| 一致性 | 17 处页面头、18 处硬编码色 | PageHeader + token + 分层 CSS |
| AI-slop | 登录渐变、卡片套卡片 | 纯色/数据承载/单一 CTA/无装饰性动效 |

## 6. 测试与构建证据

- `tests/designSystem.test.tsx`：7 项（token 对比度、色阶/间距/字体/动效、登录双栏纯色底、OAuth2 唯一 primary、队列概览、Headroom 单值仪表）。
- `tests/apiAlignment.test.ts`：73 端点路径/方法门禁。
- 既有 `uiPolish.test.tsx` / `reviewAccessibility.test.tsx` / `reviewDiff.test.tsx` 全部保持通过。
- 全量：44 files / 325 tests 通过（见 `/tmp/tidal-test-final.log`）。
- `npm run build`：通过；首屏 JS gzip 约 486KB（antd 418.59 + index 34.15 + react 21.68 + query 12.11），图表 chunk 仅 `/dashboard` 加载。

## 7. 关键文件

- Token/主题：`console/src/styles/tokens.ts`、`theme.ts`、`base.css`、`layout.css`、`login.css`、`review.css`、`dashboard.css`
- 登录：`console/src/pages/LoginPage.tsx`
- 工作台：`console/src/pages/ReviewWorkbench.tsx`、`components/review/{ReviewQueueSummary,ReviewToolbar,ReviewCard,DiffPreview,FeedbackModal}.tsx`
- 大盘：`console/src/pages/DashboardPage.tsx`、`components/dashboard/{HeadroomGauge,WindowStatusCard,QueueSummaryCards,MarginBars}.tsx`
- 布局：`console/src/components/layout/{AppLayout,SideNav,TopBar}.tsx`
- 测试：`console/tests/designSystem.test.tsx`、`console/tests/apiAlignment.test.ts`