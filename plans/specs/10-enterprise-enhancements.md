# Spec 10：企业级增强主 Spec（迭代 1 实现蓝图）

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：实现蓝图（待评审）
> 绑定输入：`plans/reviews/baseline-review.md`（75.2 分、Top8 缺口）、`plans/research/07-market-scan.md`
> （B-18/B-19/B-21/B-22/B-25/B-26/B-27/B-30）、`plans/research/08-data-sovereignty-enterprise.md`
> （E01–E20）、`plans/specs/01a-domain-contract.md`、`00-architecture-brief.md`、`plans/MATURITY.md`、
> `plans/usecases/mfg-type-manufacturing.md`、`rnd-type-rnd.md`。
> 实现边界：本 Spec 只定义**增量契约与文件边界**，不重写既有 Spec；所有改动必须 additive，
> 既有测试、既有 API、既有数据必须保持可用。任何偏离记录 `plans/QUESTIONS.md`。

---

## 0. 摘要、权重影响与优先级

### 0.1 本轮要解决什么

基线 75.2 分不是“骨架不成立”，而是三类缺口没有闭环：

1. **产品定位级缺口**：D5=65、D6=50。Tenant 只有 `employee/team`，无法表达 BU→事业部→部门→科室→员工；
   无 OrgUnit/Membership/ProjectGrant/Clearance，无 ABAC 四决策点，无数据分级、气隙、WORM 审计。
2. **上线级缺口**：runner 无 `main.py`，compose 用空 `RunnerServices()` 启动，生产 launch/drain 必然 502；
   D2 的主链路只在 fake-first 中闭环。
3. **风险级缺口**：模型预算 Redis 故障 fail-open；无虚拟密钥与模型白名单；凭据无 lease/续租/批量吊销；
   多仓 changeset 缺失；DR 只有文档；真实 PG/K8s 验证未执行。

本 Spec 用五个互斥工作流覆盖上述缺口，并把“可验证的负向测试”作为验收硬门槛：
外部端点必须启动失败、越权必须 100% 拒绝、Redis 故障必须拒绝、未签名镜像必须拒绝、
离职必须 1 小时内全量失效、审计篡改必须可定位。

### 0.1.1 实现状态快照（迭代 3 末，供 D9 一致性审计）

| 工作流 | 已设计 | 已实现 | 未接线 / 剩余缺口 |
|---|---|---|---|
| E1 层级多租户 + ABAC | 契约、域模型、四 PEP | OrgUnit/Grant/Clearance、配额树、namespace pool、PEP-1..4 入请求路径、ABAC 默认 enforce | policy 非独立 Deployment（进程内 PDP）；Tenant API 未开放 `org_unit` |
| E2 数据主权强制 | L1–L4、五层 egress、气隙 A/B/C、WORM/Merkle | 五层决策 API、气隙 values、WORM 落 PG、负向测试 | 出口网关仅 `/check` 无转发；启动自检默认关；DNS RPZ 仅 ConfigMap |
| E3 模型网关 + 凭据生命周期 | 预算 fail-closed、虚拟密钥、lease、审批 | 预算 fail-closed、虚拟密钥、credential lease、审批仓 PG 持久化 | 签名器仍乐观 HMAC（`kms://` 仅标签），无真实 KMS/HSM |
| E4 多仓 changeset + runner 装配 | batch spec、plan/changeset、runner main | 多仓 changeset 状态机、runner `services.runner.main` 生产装配、PG 适配器 | 控制台无 plan/changeset 视图 |
| E5 HA/DR + 可观测 | PDB/反亲和、PG HA、备份/PITR、告警/大盘 | 真实 failover/PITR 演练脚本与产物、CNPG/备份模板、12 条告警 | 默认 HA/备份关闭（opt-in）；CNPG operator、告警投递、LGTM 未实测 |
| E6 自助 MCP/API | 见 Spec 11 | 三方式自助、PAT、平台 MCP Server 扩展 | 真实 MCP adapter、Harbor 自动化、真实 IdP SCIM 未闭合 |

> 状态口径：**已实现** = 有代码路径 + 可执行测试；**未接线** = 设计/代码存在但未进入生产请求路径或无运行验证。

### 0.2 权重影响排序（按独立加权增益）

| 排序 | 工作流 | 影响维度（权重） | 基线→目标 | 独立加权增益 | 说明 |
|---:|---|---|---|---:|---|
| 1 | **E1 层级多租户 + ABAC** | D5 企业集成（12）+ D4 安全（16） | D5 65→85；D4 78→85 | **+3.52** | 产品定位地基；决定能否服务 大型科技制造企业 类组织；同时解锁 E2/E4 的属性输入 |
| 2 | **E2 数据主权强制** | D6 数据主权（8）+ D4 安全（16） | D6 50→80；D4 78→82 | **+3.04** | 最低维；合规一票否决；负向测试最硬 |
| 3 | **E3 模型网关加固 + 凭据生命周期** | D4 安全（16）+ D2 核心（14）+ D10 分发（4） | D4 78→84；D2 82→87；D10 78→82 | **+1.82** | 失控 Agent 烧穿预算、凭据长期化的直接风险 |
| 4 | **E4 多仓 changeset + runner 生产装配** | D2 核心（14）+ D10 分发（4）+ D1 架构（12） | D2 82→90；D10 78→88；D1 86→88 | **+1.76** | runner 是“能否上线”的一票否决；changeset 是 P0 场景成立条件 |
| 5 | **E5 HA/DR + 可观测完善** | D7 可观测与运维（10） | D7 67→80 | **+1.30** | RTO/RPO 与演练证据；不阻塞主链路但阻塞 95 分 |

> 增益按“单工作流独立完成、fresh review 去重后”的上限估算，不可简单相加；E1 的 D4 增益与 E2/E3
> 存在重叠，最终由独立评审按证据去重。排序依据是加权增益，不是工作量；E1 最高优先，
> 但 E4 的 runner 子任务因“低工作量 × 阻断上线”作为 Wave 0 立即并行启动。

### 0.3 实施波次（并行开发排期）

| 波次 | 工作流/子任务 | 目的 | 退出条件 |
|---|---|---|---|
| W0（第 1 周） | E4-T7/T8/T9（runner 生产装配）；E3-T1/T2/T3（预算 fail-closed、虚拟密钥、模型白名单） | 先修“上线一票否决”和“烧穿预算” | compose/helm 真实装配 runner；Redis 故障拒绝；外部模型别名不可绕过 |
| W1（第 2–4 周） | E1 全量；E2-T1/T3/T5（分级、Cilium、端点白名单） | 建立组织/ABAC 地基与主权负向测试 | 四决策点拒绝用例全绿；外部端点启动失败 |
| W2（第 4–6 周） | E2-T4/T6/T7/T8/T9；E4-T1..T6（changeset） | 主权闭环与多仓分发 | 气隙 B 档可部署；500 repo preview/partial 可追踪 |
| W3（第 6–8 周） | E3-T4..T9（lease/审批）；E5 全量 | 凭据生命周期与 HA/DR | 离职 1h 吊销；备份恢复演练通过 |
| W4（第 8–10 周） | 真实 PG/K8s/10k 验证；fresh review | 解除 D3/D4/D7 的 80% 上限 | 真实报告入库；复评 ≥86 |

### 0.4 五个工作流一览

| 工作流 | 核心交付 | 新增文件数（估） | TDD 任务卡 | 主要风险 |
|---|---|---:|---:|---|
| E1 | OrgUnit/Membership/Grant/Clearance、配额树、OPA 四 PEP、namespace pool、生命周期 | 18–22 | 10 | OPA 热路径单点；组织树质量；属性隐私 |
| E2 | L1–L4 分级、五层 egress、气隙 A/B/C、本地遥测、域内供应链、Merkle/WORM | 16–20 | 9 | 气隙更新滞后；Cilium 语义陷阱；存储成本 |
| E3 | 预算 fail-closed、虚拟密钥、模型白名单、credential lease、审批 | 10–14 | 9 | 别名绕过；续租竞态；审批体验 |
| E4 | batch spec、plan/changeset、preview/partial/reconcile、runner main、PG 装配 | 12–16 | 9 | 批量 PR 风暴；生产装配遗漏；PG 锁 |
| E5 | PDB/反亲和、PG HA、备份/PITR、DR 演练、告警/大盘 | 10–14 | 8 | 数据服务运维复杂度；演练环境 |

---

## 1. 全局约束与 additive 原则

### 1.1 不可破坏的兼容性

1. **旧模型旧字段不变**：`Task`、`Tenant`、`TenantQuota`、`DistributionTarget`、`DistributionRecord`、
   `SettlementRecord` 的既有字段、校验、状态迁移保持原语义；新增字段必须有默认值或 `None`，
   旧构造调用不需要修改。
2. **旧 API 不变**：`/api/v1/tasks`、`/api/v1/tenants`、`/api/v1/credentials`、分发/结算端点保持路径与信封；
   新能力通过新路径或可选字段暴露，不改变既有状态码语义。
3. **旧数据可读**：Alembic 迁移只做 `ADD COLUMN`/新表/新索引；不做破坏性改列、不改既有枚举的存储值。
   新枚举值（如 `Tenant.kind` 增加 `org_unit`）属于 additive，旧值 `employee/team` 继续有效。
4. **旧测试不回归**：每个工作流合并前跑 `platform/tests`、`deploy/tests`、`console` 全量；
   新代码覆盖率 ≥85%，域核心新增文件 ≥95%。
5. **生产路径不允许 fake-first**：runner 生产装配、模型网关预算、凭据 lease、审计锚定必须有真实依赖
   或明确的 fail-closed 行为；内存实现只能用于开发/测试，且必须由配置显式选择。

### 1.2 文件边界与并行开发规则

- 每个工作流拥有**互斥**的文件集合（见 §7）。同一文件只能有一个 owner；跨工作流依赖通过
  **稳定接口/新文件**连接，不允许两个工作流同时改同一文件。
- 共享文件 `tidal/models.py`、`tidal/config.py` 归 E1；`tidal/errors.py`、`tidal/ports.py`、
  `tidal/adapters/pg_schema.py` **本轮不修改**，新端口/新错误/新表分别定义在各自新模块与新迁移中。
- 共享部署文件 `deploy/helm/tidal-agent/values.yaml`、`_helpers.tpl`、`Chart.yaml` 归 E5；
  其他工作流使用独立 `values-*.yaml` 覆盖或新模板文件，不直接改共享 values。
- 任何跨边界调用必须先在本文档 §8 的契约表中登记函数签名；实现方按签名编码，测试用 fake 验证。

### 1.3 安全与审计默认值

- **默认拒绝**：策略引擎、egress、模型端点、工具调用、凭据使用、数据读取全部 default deny；
  异常路径一律 deny，不允许“降级为允许”。
- **审计先行**：高风险动作（策略拒绝、凭据签发/续租/吊销、预算拒绝、分发 preview/execute、
  审计锚定、备份/恢复）先写审计再返回；审计写失败则动作失败（fail-closed）。
- **硬拒绝不可覆盖**：出口管制、L4 跨域、离职账号、制裁名单命中，普通管理员不可放行；
  只能走 break-glass（双人、时限 ≤4 小时、全量审计、24 小时内复核）。
- **敏感属性最小化**：国籍/常驻/许可证只在受控项目授权时采集；不进入 LLM prompt、不进入普通日志、
  不在控制台向无关人员展示。
- **时间与版本可追溯**：每次决策记录 `policy_version`/`bundle_digest`；审计锚定使用域内时间源；
  配置变更写审计并带变更人。

---

## 2. E1 层级多租户 + ABAC（D5 12 / D4 16）

### 2.1 影响维度与权重

- **D5 企业集成（权重 12）**：基线 65。当前 Tenant 仅 `employee/team`，无组织层级、矩阵项目、密级、
  成本中心。E1 完成后可表达 大型科技制造企业 的“集团→事业部群→BU→部门→科室→员工”和 大型科技制造企业 的“产品线×职能×平台”
  三重矩阵；D5 目标 85。
- **D4 安全与隔离（权重 16）**：基线 78。当前只有四角色 + `owner_uid` 硬判断。E1 引入属性化授权与
  四决策点，使“员工×项目×数据域×密级”可表达；D4 目标 85。
- 独立加权增益约 **+3.52**，为本轮最高。E1 是 E2（数据分级属性）、E3（凭据使用决策）、
  E4（placement 决策）的共同地基，必须先定契约，允许其他工作流按契约并行编码。

### 2.2 设计

#### 2.2.1 两层租户模型（治理租户 + 执行命名空间池）

30 万员工不能建 30 万个 namespace。按每人 8 个对象估算，仅 etcd 就要承载 240 万对象；
Capsule/HNC 的 namespace 创建 webhook 也会进入每次入职的关键路径。E1 采用两层：

| 层 | 对象 | 数量级 | 承载 | 机制 |
|---|---|---:|---|---|
| 治理租户 | BU/事业部（OrgUnit kind=bu/division） | 30–200 | 配额上限、计费、策略域、跨部门共享 | Capsule Tenant、Kueue ClusterQueue、ABAC 域 |
| 执行命名空间 | 部门/科室（dept/section） | 1,000–5,000 | Pod 隔离、网络策略、ResourceQuota | namespace pool、Cilium、gVisor |
| 身份与配额主体 | 员工/项目成员 | 10⁴–10⁵ | 提交权、用户配额、公平调度、凭据 | OIDC/SCIM、PG 配额树、DRF |
| 任务沙箱 | 单次 Agent 任务 | 10⁴ 并发 | 不可信代码执行 | Job + 每任务 SA + RuntimeClass |

- 员工默认**不分配 namespace**；只有 L4 涉密人员、需要独立节点池/独立配额的少数用户，
  才分配 `tidal-u-<uid>`。
- 执行 namespace 由池预创建并复用：`tidal-dept-<code>`、`tidal-team-<code>`；池维护 warm/cold 水位，
  任务到达时 `acquire` 绑定，任务结束 `release` 并清理 per-task 对象。
- 每个任务创建**独立 ServiceAccount** `task-<task_id[:8]>` 与**独立 NetworkPolicy**（默认拒绝，
  仅放行 DNS/model-gateway/mcp-gateway/对象存储/runner）；namespace 级 ResourceQuota 由平台配额树
  预先计算，不由每个任务各写一份。
- 标签统一：`tidal.io/org-path`、`tidal.io/bu`、`tidal.io/division`、`tidal.io/department`、
  `tidal.io/cost-center`、`tidal.io/data-domain`、`tidal.io/clearance`、`tidal.io/export-control`、
  `tidal.io/managed-by=tidal`。Cilium/Kyverno/计费/审计都按这些标签选择。

#### 2.2.2 组织、成员、项目授权与密级

```python
# platform/tidal/org.py（新增，纯域，frozen）
class OrgKind(str, Enum):
    GROUP="group"; BG="bg"; BU="bu"; DIVISION="division"; DEPT="dept"; SECTION="section"

class DataLevel(str, Enum):
    L1="L1"; L2="L2"; L3="L3"; L4="L4"   # 与 08 报告 L1–L4 对齐；大型科技制造企业 L0–L3 映射见 E2

class OrgUnit(BaseModel):                 # frozen
    id: str; parent_id: str | None; kind: OrgKind; name: str
    path: str                             # group/bu-auto/div-power/dept-battery/sec-cell
    cost_center: str | None; data_domain: str | None
    sovereignty_profile: str | None; status: Literal["active","archived"]
    def is_ancestor_of(self, other: "OrgUnit") -> bool: ...
    @property
    def depth(self) -> int: ...

class Membership(BaseModel):              # frozen
    uid: str; org_unit_id: str; title: str
    employment_type: Literal["full_time","contractor","intern"]
    valid_from: datetime; valid_to: datetime | None
    status: Literal["active","suspended","terminated"]

class ProjectGrant(BaseModel):            # frozen
    uid: str; project_id: str
    role: Literal["viewer","contributor","reviewer","owner"]
    data_levels: frozenset[DataLevel]; need_to_know: bool
    sponsor: str; expires_at: datetime

class Clearance(BaseModel):               # frozen
    uid: str; level: DataLevel; scope: str; basis: str
    reviewed_at: datetime; expires_at: datetime

class PrincipalAttributes(BaseModel):     # frozen，策略输入，不含密码/令牌
    uid: str; org_path: str; bu: str; division: str | None; department: str | None
    roles: frozenset[str]; clearance: DataLevel
    projects: frozenset[str]; need_to_know: frozenset[str]
    nationality: str | None; residency: str | None
    export_license_ids: frozenset[str]
    employment_type: str; status: Literal["active","suspended","terminated"]
```

有效权限 = **RBAC（平台能力）∩ ABAC（项目/数据/密级）∩ 密级 ≥ 数据级别 ∩ 需要知道**；
组织归属只授予本 BU 数据，跨 BU 必须有对方 BU 的 `ProjectGrant`（双签）。`need_to_know=true` 的项目
即使密级足够也必须有显式 grant，默认拒绝。授权有期限、季度复核；离职/调岗自动失效。

#### 2.2.3 层级配额继承

不依赖 Kubernetes 原生 ResourceQuota（它不继承）。三层：

1. **平台配额树（权威）**：PG 表 `org_unit` + `org_quota(org_unit_id, max_concurrent, daily_cpu_hours,
   daily_tokens, weight, borrow_limit, parent_id)`；`membership` 挂用户配额。
   叶子有效配额 = 祖先路径上各层剩余额度的最小值；子层不得超过父层剩余；借用只允许在
   窗口开启且父层有 headroom 时发生，借用上限由 `borrow_limit` 控制。
2. **Kueue（准入）**：每 BU 一个 ClusterQueue，同 cohort 允许借调；每团队 namespace 一个 LocalQueue；
   窗口开关继续用 `stopPolicy: HoldAndDrain`。
3. **Capsule（K8s 安全网）**：每 BU 一个 Tenant，`resourceQuotas.scope=Tenant` 把配额聚合到租户级，
   避免“每个 namespace 各一份上限”导致总量翻倍；Capsule 只做兜底，配额计算在平台侧。

配额决策返回 `QuotaDecision(allowed, limiting_ancestor, remaining, borrowed)`，让用户看到
“为什么排队/被拒”，而不是只看到 429。

#### 2.2.4 OPA 风格策略引擎与四个决策点

- **PDP 选型**：OPA 作为策略决策点，Rego 策略仓库 `tidal-policy`；应用层通过 sidecar/HTTP 调用；
  K8s admission 用 Gatekeeper 或 Kyverno 覆盖渲染安全（gVisor/非 root/禁 hostPath）。
- **策略分发**：CI 用 cosign 签 bundle；OPA 启动验签；bundle 版本固定，按 BU 灰度；
  组织/项目/工具授权变更通过 OPAL 或短轮询推送，撤销事件主动失效缓存。
- **决策输入**：`DecisionRequest(request_id, operation, subject: PrincipalAttributes,
  resource: ResourceAttributes, action: ActionAttributes, context: ContextAttributes)`。
- **决策输出**：`Decision(allowed, decision_id, policy_version, policy_id, reason, obligations,
  hard_deny)`；拒绝必须返回“哪条策略、缺什么属性”，但不泄露他人敏感属性。
- **四个 PEP**：

| PEP | 位置 | 决策 | 失败行为 |
|---|---|---|---|
| PEP-1 提交准入 | apiserver `POST /tasks` | 能否提交该 task_type、data_level、分发目标 | 403 + 原因；不创建任务 |
| PEP-2 调度放置 | scheduler admission / runner | 节点池、RuntimeClass、egress profile、模型端点 | 不满足则排队/拒绝，不降级到低安全池 |
| PEP-3 工具与凭据 | mcp-gateway / distributor / vault.use | 能否调用该 tool、用哪个凭据、参数约束 | 拒绝调用；凭据不注入 |
| PEP-4 数据读取 | egress gateway / 数据网关 | 行过滤、列掩码、前缀、导出 | 返回空/掩码；记录拒绝 |

- **不可覆盖硬拒绝**：`export_control`（受控技术 + 无有效许可证 + 国籍/常驻地限制）、
  `clearance_insufficient`、`zone_mismatch`（Z3/Z4）、`account_disabled`、`sanctioned_entity`、
  `airgap_violation`。硬拒绝返回 `hard_deny=true`，普通 BU 管理员/平台管理员不可放行；
  只能 break-glass（双人 + 时限 + 全量审计）。
- **持续鉴权**：长任务每 15 分钟重新评估；权限撤销在下一个决策点生效，不能等任务结束。
- **ReBAC 子集**：用 `Membership`/`ProjectGrant` 关系表回答“任务/凭据/仓库是否属于你”，
  不引入 OpenFGA 运行时；owner 判断集中到 `authz`，消灭散落 if。

#### 2.2.5 租户生命周期

以 HR/IdP 为权威源，SCIM 2.0 同步，平台侧 saga（幂等、可重放、每步审计）：

| 事件 | 动作 | SLA | 关键控制 |
|---|---|---|---|
| 入职 | 建身份 → 同步组织/职级 → 建 membership → 基础配额 → 默认 project grant → 通知 | 1 工作日 | 最小权限；默认无 L3/L4 |
| 调岗 | 更新 org-path → 重算配额 → 撤销不再需要的 grant → 保留产物并标记归属 | 4 小时 | 旧权限即时失效；跨 BU 双签 |
| 离职 | 禁用账号 → 撤销 session/JIT token/lease → 取消运行任务（checkpoint）→ PVC 快照 90 天 → 审计 | 1 小时内禁权；90 天清理 | owner 重分配；防幽灵账号 |
| 长期休假 | 暂停提交与凭据使用，保留数据 | 即时 | 可 break-glass 恢复 |
| 孤儿账号 | 每日与 HR 对账；无有效雇佣关系 → 隔离区 | 24 小时 | 告警 + 人工复核 |

离职事件必须能**主动吊销未过期 token/lease**（token 版本号/撤销列表），不能只依赖 TTL；
否则“已离职但 token 还有 20 分钟”就是窗口。E1 通过 `revoke_prefix(uid)` 调用 E3 的 lease 批量吊销。

### 2.3 additive 接口

```python
# platform/tidal/org.py
class OrgUnitRepo(Protocol):
    async def get(self, id: str) -> OrgUnit | None: ...
    async def by_path(self, path: str) -> OrgUnit | None: ...
    async def children(self, parent_id: str) -> list[OrgUnit]: ...
    async def save(self, unit: OrgUnit) -> None: ...

class MembershipRepo(Protocol):
    async def by_uid(self, uid: str) -> Membership | None: ...
    async def list_by_org(self, org_unit_id: str) -> list[Membership]: ...
    async def save(self, m: Membership) -> None: ...

class ProjectGrantRepo(Protocol):
    async def active_for(self, uid: str, now: datetime) -> list[ProjectGrant]: ...
    async def save(self, g: ProjectGrant) -> None: ...
    async def revoke(self, uid: str, project_id: str, actor: str) -> None: ...

class ClearanceRepo(Protocol):
    async def active_for(self, uid: str, now: datetime) -> list[Clearance]: ...

# platform/tidal/quota_tree.py
class QuotaTree:
    def effective(self, org_unit_id: str) -> EffectiveQuota: ...
    def check(self, org_unit_id: str, usage: Usage, requested: Request) -> QuotaDecision: ...

# platform/tidal/authz.py
class PolicyEngine(Protocol):
    async def decide(self, req: DecisionRequest) -> Decision: ...

class ResourceAttributes(BaseModel):  # frozen
    kind: Literal["task","tool","credential","data","distribution"]
    owner_bu: str | None; project: str | None; data_level: DataLevel
    zone: str | None; export_controlled: bool; eccn: str | None
    need_to_know: bool; template_id: str | None; trust_level: str | None

class ActionAttributes(BaseModel):    # frozen
    operation: str; task_type: str | None; tool: str | None
    write: bool; destination: str | None

class ContextAttributes(BaseModel):    # frozen
    window_open: bool; headroom: float; ip_zone: str | None
    device_posture: str | None; risk_score: int; request_ts: datetime
```

- `Tenant` additive：`kind` 增加 `"org_unit"`；新增可选 `org_unit_id: str | None = None`、
  `bu: str | None = None`、`data_domain: str | None = None`、`sovereignty_profile: str | None = None`。
- `TenantQuota` additive：`storage_gb: float = 0`、`mcp_calls_per_day: int = 0`、`egress_gb: float = 0`。
- `Task` additive：`org_unit_id: str | None = None`、`project_id: str | None = None`、
  `data_level: DataLevel = DataLevel.L2`、`zone: str | None = None`；旧构造不传即默认。
- API（apiserver，信封同 §9）：
  `GET/POST /api/v1/org/units`、`GET/PUT /api/v1/org/members/{uid}`、
  `GET/POST /api/v1/projects/{project_id}/grants`、`GET/POST /api/v1/clearances`、
  `POST /internal/v1/policy/decide`、`POST /api/v1/policy/explain`、
  `POST /internal/v1/identity/events`（SCIM webhook，服务令牌）。
- 配置：`TIDAL_POLICY_MODE=off|shadow|enforce`（**生产默认 `enforce`**，`off/shadow` 仅用于灰度或故障回退）、
  `TIDAL_POLICY_BUNDLE_URL`、`TIDAL_POLICY_CACHE_TTL_S=30`、`TIDAL_POLICY_FAIL_MODE=closed`、
  `TIDAL_NAMESPACE_POOL_MIN=20`、`TIDAL_NAMESPACE_POOL_MAX=5000`。
- 指标：`policy_decisions_total{pep,result,hard_deny}`、`policy_decision_latency_seconds`、
  `policy_bundle_age_seconds`、`namespace_pool_in_use`、`quota_denied_total{level}`、
  `identity_saga_failures_total{event}`。

### 2.4 文件边界（E1 独占）

- `platform/tidal/org.py`（新）、`platform/tidal/authz.py`（新）、`platform/tidal/quota_tree.py`（新）
- `platform/tidal/models.py`（既有，唯一 owner：Tenant/TenantQuota/Task additive 字段）
- `platform/tidal/config.py`（既有，唯一 owner：org/policy/pool 配置）
- `platform/tidal/adapters/pg_org.py`（新：OrgUnit/Membership/Grant/Clearance/Quota 表适配）
- `platform/alembic/versions/0002_org_abac.py`（新）
- `platform/services/policy/**`（全新：`pdp.py`、`opa.py`、`bundle.py`、`decision_log.py`、`explain.py`、
  `client.py`、`routes.py`、`settings.py`、`metrics.py`、`main.py`）
- `platform/services/identity_sync/**`（全新：`scim.py`、`saga.py`、`reconcile.py`、`token_revoker.py`、
  `routes.py`、`settings.py`、`main.py`）
- `platform/services/apiserver/authz_dep.py`（新）、`routers/org.py`（新）、`routers/policy.py`（新）、
  `routers/tasks.py`（既有，PEP-1 hook）
- `platform/services/apiserver/routers/tenants.py`（若存在，仅 additive 字段，E1 唯一 owner）
- `platform/services/scheduler/admission.py`（既有，PEP-2 hook）、`scheduler/quota_gate.py`（新）
- `platform/services/mcpgateway/policy.py`（既有）、`mcpgateway/policy_gate.py`（新）
- `platform/services/distributor/authz_gate.py`（新）
- `platform/services/runner/namespace_pool.py`（新）、`runner/provisioner.py`（既有，namespace 供应）
- `deploy/helm/tidal-agent/templates/clusterqueue.yaml`、`localqueue-system.yaml`（既有，多 BU 化）
- `platform/tests/unit/org/**`、`tests/unit/policy/**`、`tests/unit/identity_sync/**`、
  `tests/e2e/test_abac_four_peps.py`、`tests/integration/test_org_quota_pg.py`

> 不修改：`tidal/ports.py`、`tidal/errors.py`、`tidal/adapters/pg_schema.py`、其他服务文件。
> E3/E4 通过 `services/policy/client.py` 的稳定签名调用，不依赖 E1 内部实现。

### 2.5 TDD 任务卡（10）

| # | 任务卡 | RED 测试要点 | GREEN 验收 |
|---|---|---|---|
| E1-T1 | 组织域模型 | OrgUnit 路径/父子环/kind 层级非法；Membership 有效期；Grant 过期；Clearance 越级；frozen 不可变 | `tidal/org.py` 单测 ≥95%；非法组合全部 `ValidationError` |
| E1-T2 | 配额树 | 祖先 min；子超父拒绝；借用上限；窗口关闭不可借；多级 reason 链；并发扣减 | `tidal/quota_tree.py` 表驱动；`QuotaDecision` 可解释 |
| E1-T3 | 策略客户端与 bundle | bundle 未签名/过期/版本回滚拒绝；缓存 30s；撤销主动失效；OPA 超时 fail-closed | `services/policy` 单测；`policy_bundle_age` 告警 |
| E1-T4 | Rego 四决策点决策表 | 允许/拒绝/硬拒绝；出口管制无证；L4 跨域；need-to-know；离职；zone；策略版本记录 | `opa test` 全绿；决策表快照；拒绝含 policy_id |
| E1-T5 | PEP-1 提交准入 | 越权提交 403 且不建任务；硬拒绝不可被 tenant-admin 覆盖；obligations 传递；审计 | `routers/tasks.py` e2e；任务表零新增 |
| E1-T6 | PEP-2 调度放置 | 节点池/RuntimeClass/egress/model 不匹配；排队 vs FAILED；不降级低安全池；持续鉴权 | scheduler admission 单测 + e2e；blocked_reason 可见 |
| E1-T7 | PEP-3 工具与凭据 | 工具白名单；凭据 scope 不足；跨项目 tool；拒绝时凭据不注入；审计 | mcp-gateway/distributor gate 单测；vault 不被调用 |
| E1-T8 | 命名空间池 | acquire/release；warm/cold 水位；5000 上限；per-task SA/netpol；L4 专属 ns；耗尽排队 | `namespace_pool.py` 单测；Capsule Tenant 渲染 golden |
| E1-T9 | 生命周期 saga | 入职/调岗/离职幂等；离职 1h 撤销 token/lease；PVC 快照；孤儿对账；审计 | `identity_sync` 单测 + PG 集成；撤销列表可查 |
| E1-T10 | 控制台/API 解释 | org tree/grant/clearance API 信封；explain 不泄露他人属性；分页；RBAC 守卫 | API e2e；控制台类型契约；审计链可验证 |

### 2.6 验收标准

1. 大型科技制造企业 组织样例可完整导入：6 个 BG、30+ BU、1,000+ 部门、10,000+ 科室、40 万成员；
   导入幂等、可重放、错误可定位。
2. 四决策点越权用例 100% 拒绝并留痕；硬拒绝无法被 tenant-admin/platform-admin 普通策略覆盖。
3. 策略决策 p99 < 5ms（sidecar 本地缓存命中）；OPA 不可用时 fail-closed，不允许“无策略放行”。
4. 30 万员工不建 30 万 namespace；执行 namespace 稳定在 5,000 以内；pool 耗尽时排队而非崩溃。
5. 配额继承不翻倍：Capsule Tenant 聚合 + 平台配额树一致；子层超父层 100% 拒绝。
6. 离职 1 小时内 session/JIT/lease/token 全量失效；孤儿账号 24 小时内隔离。
7. 既有 1,899 测试不回归；新增单测覆盖率 ≥85%，域核心 ≥95%；ruff 全绿。

---

## 3. E2 数据主权强制（D6 8 / D4 16）

### 3.1 影响维度与权重

- **D6 数据主权与本地化（权重 8）**：基线 50，是最低维。当前只有两层 egress 默认拒绝，
  模型端点可填任意 `https://api.openai.com`，无气隙、无 DNS/Cilium、无 WORM、无本地 OTel。
  E2 完成后 D6 目标 80。
- **D4 安全与隔离（权重 16）**：基线 78。五层 egress、端点白名单、气隙供应链、Merkle/WORM
  补齐“数据不出域”的可验证证据；D4 目标 82。
- 独立加权增益约 **+3.04**，排序第 2。数据主权是 大型科技制造企业 的“不可协商约束”，
  误放行代价高于任何性能优化。

### 3.2 设计

#### 3.2.1 数据分级 L1–L4 与区域 Z0–Z4

采用四级分类，并与国家标准三级框架对齐：

| 级别 | 定义 | 示例 | 允许区域 | egress | 加密 | 保留 | 审批 |
|---|---|---|---|---|---|---|---|
| L1 公开 | 已公开或可公开 | 宣传材料、开源代码 | 任意 | 公网白名单 | 传输 TLS | 30 天 | 无 |
| L2 内部 | 内部一般数据 | 内部文档、非敏感代码 | Z1/Z2 | 仅域内 | 静态加密 | 90 天 | 无 |
| L3 机密 | 研发/业务机密 | 产品代码、BOM、工艺参数、客户数据 | Z2 | 仅域内服务 | 信封加密 | 180 天 | 数据 owner |
| L4 涉密/核心 | 核心算法、受控技术、密钥材料 | 核心工艺、出口管制技术 | Z3 独立池 | 无 | HSM + 国密 | 按法规（可达 3 年） | 双人 + 安全 |

- **与 大型科技制造企业 L0–L3 映射**：大型科技制造企业 的 L0→Tidal L1、L1→L2、L2→L3、L3→L4；导入适配器负责映射，
  不允许同一数据在两套标签下出现不同结论。
- **区域**：Z0 公网、Z1 办公、Z2 研发、Z3 涉密、Z4 生产 OT。跨域流动矩阵默认拒绝；
  唯一通道是数据交换网关（DEX）：申请（用途/接收方/期限）→ 审批（owner + 安全）→ DLP/脱敏/水印
  → 传输并审计。Agent 不得自行调用 DEX，只能引用模板中已审批的数据引用。
- **降级**必须做内容清洗与人工复核，不能只改标签；降级事件进审计链。

#### 3.2.2 五层 egress 默认拒绝

单靠 Kubernetes NetworkPolicy 不够：CNI 未覆盖的 Pod 默认全通；FQDN 策略依赖 DNS 应答，
存在解析后 IP 复用的 TOCTOU；应用层仍可把数据编码进合法请求。E2 叠五层：

| 层 | 控制 | 失败模式 | 验收 |
|---|---|---|---|
| L1 路由/防火墙 | 研发域 VRF 无 0/0 默认路由；仅放行白名单 CIDR | 配置漂移、双网卡 | 每月路由表基线比对 |
| L2 K8s 网络 | CiliumClusterwideNetworkPolicy 默认拒绝 egress/ingress；显式 deny 元数据 169.254.0.0/16；按 BU 拒绝跨 BU | 未被策略选中的 Pod 全通 | 逃逸演练 100% 阻断 |
| L3 出口网关 | 唯一出域路径；FQDN/SNI 白名单、方法/路径、速率、DLP、审计 | 直连 IP、DNS 隧道 | 网关外 egress 连接数为 0 |
| L4 DNS | 内部根域；RPZ 阻断外部解析；禁 DoH/DoT 外发；只允许内部 resolver | 应用内置 DoH | 外部域名解析成功率 0 |
| L5 应用 | model-gateway 端点白名单；MCP host 白名单；git remote 白名单；SSRF 防护 | 配置错误、开源库回连 | 启动自检 + 运行时探针 |

**Cilium 语义陷阱必须写进实现与测试**：ClusterwideNetworkPolicy 必须至少有一条 `egress` 或
`egressDeny` 规则才生效，空规则集不会自动拒绝；`deny` 优先于 `allow`，因此不能写
“egressDeny all + egress allow DNS”（会把 DNS 一起封掉）。正确写法是只列 egress allowlist，
未列出的出站由策略隐含拒绝，再对元数据网段单独 `egressDeny`；`ingressDeny: fromEntities: ["all"]`
用于 Agent Pod 不需要入站的场景。NTP 与内部 registry 必须显式放行，否则审计时间戳/镜像拉取失败。

#### 3.2.3 模型端点内网白名单与启动负向自检

- `EndpointConfig.base_url` 必须匹配 `*.corp.internal`（可配置后缀集合）；Pydantic 校验器在配置加载时
  拒绝任何外部域名，配置中心写入时同样拒绝。即使有人改了 ConfigMap，进程也起不来。
- 启动自检做一次**负向解析测试**：尝试解析 `api.openai.com`、`huggingface.co`、`pypi.org`，
  必须全部失败；任一成功即 `readyz=false` 并退出。这把“禁外部 API”从运维约定变成运行时不变量。
- 推理与 Agent 镜像统一注入 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、`DO_NOT_TRACK=1`、
  `ANONYMIZED_TELEMETRY=False`；启动脚本检查这些变量，缺失即失败。
- 容量不足时返回 429/排队，**禁止 fallback 到公有云**；model-gateway 出站 NetworkPolicy 只允许
  内部推理 Pod。L4 任务使用独立推理端点，prompt/response 不写入共享缓存。

#### 3.2.4 气隙模式 A/B/C 与导入流水线

| 模式 | 网络形态 | 适用 | 允许的出站 | 代价 |
|---|---|---|---|---|
| A 物理气隙 | 无任何 WAN 连接；单向导入 | L4 涉密、出口管制项目、核心工艺 | 无 | 更新慢、运维重 |
| B 逻辑隔离 | 研发域内网；无公网默认路由；仅域内服务 | L3 机密（研发基线） | 域内 Git/制品/模型/对象存储 | 中 |
| C 受限互联 | 域内 + 只读公网代理（白名单、内容清洗） | L1 公开资料检索 | 只读 HTTP 代理 | 低，但必须 DLP |

默认部署 B 档；涉密 BU/出口管制用 A 档独立集群；C 档只对 L1 开放，代理返回内容剥离脚本、
外链、追踪像素。导入流水线（A 档）：DMZ 暂存 → 恶意软件扫描 + SBOM diff + 许可证扫描 →
cosign 离线公钥验签 + manifest 哈希校验 → 双人复核 → 单向二极管 → 内部 Harbor/模型 registry
以 digest 固化 → 蓝绿健康检查（精度/tokenizer/延迟/OOM）→ 失败回退 → 留痕审计。
气隙时间源用内部 NTP/GPS；离线 License 预置到期日，避免证书过期导致整域停机。

#### 3.2.5 本地遥测闭环与域内供应链

- OTel Collector 以 DaemonSet 部署，exporter 只指向域内 OTLP；移除所有 SaaS exporter；
  Prometheus/Thanos、Loki、Tempo、Grafana 全部自建；Grafana 不装回连外部更新检查的插件。
- 上线前用抓包验证“零外部连接”；推理框架/Agent/License 的 phone-home 域名在 DNS RPZ 与防火墙
  双重阻断；LLM 调用日志按数据级别加密，PII 写入前脱敏。
- 供应链：唯一入口 Harbor，按 BU 分 project，push 即扫描，digest 固定；上游镜像只经 DMZ proxy cache；
  Python 内部 PyPI（devpi/Nexus）+ `--require-hashes`；npm 内部 Verdaccio + `ignore-scripts=true`；
  cosign **密钥模式**（气隙无法访问 Fulcio/Rekor）+ 离线公钥预置；未签名镜像 admission 拒绝；
  SBOM（Syft）归档与 diff 门禁；BuildKit 禁 `docker.sock`。

#### 3.2.6 审计 WORM 与 Merkle 锚定

- 留存分层：热 PostgreSQL 分区 180 天；温对象存储 1 年；冷 WORM/Object Lock 合规模式 3 年
  （涉密按法规）。180 天来自《网络安全法》六个月底线；等保 2.0 三级还要求审计记录不可删除/修改/覆盖。
- 每日对当日审计哈希链生成 **Merkle root**，用独立 KMS 密钥签名（与审计管理员分离），
  写入启用 Object Lock 的 WORM 桶；锚点记录当日区间、条目数、前一日 root、签名。
- 校验 API：按 entry_id 返回 Merkle proof；批量校验 100 万条 <5 秒；篡改任一条可定位到条目与批次。
- 审计审计者：谁查询/导出审计日志本身也记审计；审计员只读。
- 与“被遗忘权”冲突：删除 payload、保留哈希与删除标记；锚点记录该区间发生合规删除，
  链仍可验证但内容不可恢复。

### 3.3 additive 接口

```python
# platform/tidal/sovereignty.py（新增）
class Zone(str, Enum): Z0="Z0"; Z1="Z1"; Z2="Z2"; Z3="Z3"; Z4="Z4"

class DataClass(BaseModel):          # frozen
    level: DataLevel                 # 复用 E1 的枚举
    zone: Zone; tags: frozenset[str]
    owner_bu: str | None; retention_days: int
    export_controlled: bool = False

class ExportControl(BaseModel):      # frozen
    controlled: bool; eccn: str | None; itar: bool = False
    destination_countries: frozenset[str] = frozenset()
    license_ids: frozenset[str] = frozenset()

class SovereigntyProfile(BaseModel): # frozen
    mode: Literal["airgap_a","airgap_b","airgap_c"]
    allowed_zones: frozenset[Zone]
    endpoint_suffixes: frozenset[str]      # 例如 {".corp.internal"}
    telemetry_local_only: bool = True
    external_fallback: bool = False        # 永远 False；配置为 True 启动失败

class FlowDecision(BaseModel):       # frozen
    allowed: bool; reason: str; required_approvals: tuple[str, ...] = ()

def check_flow(src: DataClass, dst_zone: Zone, subject: PrincipalAttributes) -> FlowDecision: ...
def endpoint_allowed(url: str, profile: SovereigntyProfile) -> bool: ...
def merkle_root(hashes: Sequence[str]) -> str: ...
def merkle_proof(hashes: Sequence[str], index: int) -> tuple[str, ...]: ...
def verify_proof(leaf: str, proof: Sequence[str], root: str) -> bool: ...
```

- 端口：`AuditAnchorRepo(append_root/latest/proof)`、`EgressPolicyRepository` 定义在各自新模块，
  不改 `tidal/ports.py`。
- API：`GET /api/v1/audit/proof/{entry_id}`、`POST /internal/v1/audit/verify`（服务令牌）、
  `GET /api/v1/sovereignty/status`（当前 profile/zone/negative-DNS 结果）、
  `GET /api/v1/data/classes`（只读元数据）。
- 配置：`TIDAL_SOVEREIGNTY_PROFILE=airgap_b`、`TIDAL_MODEL_ENDPOINT_SUFFIXES=.corp.internal`、
  `TIDAL_DNS_NEGATIVE_CHECK=api.openai.com,huggingface.co,pypi.org`、
  `TIDAL_EGRESS_GATEWAY_ADDR`、`TIDAL_AUDIT_WORM_BUCKET`、`TIDAL_MERKLE_SIGNING_KEY_REF`。
- 指标：`egress_denied_total{layer,reason}`、`dns_external_resolution_total`、
  `model_endpoint_rejected_total`、`audit_anchor_age_seconds`、`audit_verify_duration_seconds`、
  `airgap_import_failures_total`。

### 3.4 文件边界（E2 独占）

- `platform/tidal/sovereignty.py`（新）、`platform/tidal/merkle.py`（新，或并入 sovereignty 但只 E2 改）
- `platform/services/runner/renders/egress.py`（新）、`runner/renders/tenant.py`（既有，唯一 owner）
- `platform/services/egressgateway/**`（全新：`main.py`、`config.py`、`policy.py`、`fqdn.py`、`dlp.py`、
  `audit.py`、`routes.py`、`metrics.py`）
- `platform/services/modelgateway/sovereignty_check.py`（新，仅端点白名单/负向自检，
  不修改 E3 的 `config.py/schemas.py`）
- `platform/services/apiserver/audit_anchor.py`（新）、`routers/audit_proof.py`（新）、
  `data_read_gateway.py`（新，PEP-4 执行点）
- `deploy/helm/tidal-agent/templates/networkpolicy-platform.yaml`（既有，唯一 owner）、
  `networkpolicy-cilium.yaml`、`egress-gateway.yaml`、`dns-rpz.yaml`、`otel-collector.yaml`、
  `loki.yaml`、`tempo.yaml`、`minio-worm.yaml`（均新）
- `deploy/helm/tidal-agent/values-airgap-a.yaml`、`values-airgap-b.yaml`、`values-airgap-c.yaml`（新）
- `deploy/helm/tidal-agent/templates/configmap-platform.yaml`（既有，唯一 owner：OTel 环境变量）
- `deploy/kyverno/verify-images.yaml`（新）、`scripts/airgap/**`、`scripts/sovereignty/**`（新）
- `platform/alembic/versions/0003_sovereignty.py`（新：`audit_anchor`、`data_class` 元数据表）
- `platform/tests/unit/sovereignty/**`、`tests/unit/renders/test_egress.py`、
  `tests/e2e/test_sovereignty_negative.py`、`deploy/tests/test_airgap.py`

> 不修改：`modelgateway/config.py`、`schemas.py`（E3）；`deploy/helm/values.yaml`（E5）；
> `deployment-*.yaml`（E5，除 runner 归 E4）。E2 通过 `configmap-platform.yaml` 注入 OTel 环境变量。

### 3.5 TDD 任务卡（9）

| # | 任务卡 | RED 测试要点 | GREEN 验收 |
|---|---|---|---|
| E2-T1 | 分级与流向域模型 | L1–L4 非法组合；未知 zone→deny；跨域矩阵逐格；L4 无 egress；大型科技制造企业 L0–L3 映射 | `sovereignty.py` 单测 ≥95%；矩阵表驱动 |
| E2-T2 | Merkle 锚定 | 空批次；奇数节点提升；root 稳定；proof 验证；篡改一条定位；UTF-8/排序 | `merkle.py` 单测 + 1 万条基准；篡改必失败 |
| E2-T3 | Cilium egress 生成器 | 空规则不生效；deny 优先；显式放行 DNS/NTP/registry；元数据 deny；跨 BU 拒绝；标签选择 | golden YAML；`cilium policy validate`（可用时）；逃逸用例 |
| E2-T4 | 出口网关与 DNS RPZ | FQDN/SNI 白名单；DoH/DoT 阻断；直连 IP 拒绝；TOCTOU 二次校验；审计字段 | `egressgateway` 单测；外部解析成功率 0 |
| E2-T5 | 模型端点白名单与自检 | 外部 base_url 启动失败；负向 DNS 任一成功→not ready；`external_fallback=true` 拒绝启动；HF 离线变量 | `modelgateway` 启动 e2e；配置错误即退出 |
| E2-T6 | 气隙 profile 与导入 | A/B/C values 渲染；manifest 签名；SBOM diff；4-eyes；digest 固定；蓝绿回退 | `deploy/tests/test_airgap.py`；A 档无出站 |
| E2-T7 | 本地遥测闭环 | OTel 只配域内 exporter；SaaS exporter 出现即失败；Loki/Tempo 就绪；零外部连接脚本 | 渲染校验；抓包报告脚本退出 0 |
| E2-T8 | 域内供应链 | Harbor 按 BU；cosign key-mode；未签名镜像拒绝；内部 PyPI hash 锁；BuildKit 禁 docker.sock | Kyverno 策略测试；未签名镜像 100% 拒绝 |
| E2-T9 | 审计 WORM 与校验 API | 180d/1y/3y 策略；Object Lock 合规；root 签名；100 万条 <5s；删除 payload 保留哈希；审计审计者 | `audit_anchor` 单测 + 基准；篡改定位报告 |

### 3.6 验收标准

1. 从任意 Agent Pod 访问公网、外部模型 API、云元数据、跨 BU Service，100% 阻断并留痕；
   `169.254.169.254`、kubelet 10250、etcd 2379 显式拒绝。
2. 模型网关配置任意外部 `base_url` 时进程拒绝启动；启动负向解析 `api.openai.com/huggingface.co/pypi.org`
   全部失败；`external_fallback` 永远不可开启。
3. B 档默认部署可在无公网环境完整跑通 P0 故事；A 档导入包可复现、可验签、可回滚。
4. 未签名镜像、未授权 egress、未授权工具调用 100% 拒绝；运行时零公网拉取。
5. 审计 100 万条校验 <5 秒；篡改任一条可定位；WORM 桶不可删改；锚点签名与审计管理员分离。
6. 本地遥测抓包显示零外部连接；Grafana/Loki/Tempo 全内网可用。
7. 既有测试不回归；新增覆盖率 ≥85%；ruff 全绿。

---

## 4. E3 模型网关加固 + 凭据生命周期（D4 16 / D2 14 / D10 4）

### 4.1 影响维度与权重

- **D4 安全与隔离（权重 16）**：预算 fail-open 与凭据长期化是两个直接风险；E3 完成后 D4 目标 84。
- **D2 核心功能（权重 14）**：模型白名单/虚拟密钥让“任务级预算与模型治理”真正可用；D2 目标 87。
- **D10 分发与结算（权重 4）**：usage 的 `tokens_out` 恒 0、无 per-model 归因；E3 补齐成本口径，
  D10 目标 82。
- 独立加权增益约 **+1.82**，排序第 3。E3 的 W0 子任务（预算 fail-closed、虚拟密钥、模型白名单）
  工作量小、风险高，必须最先上线。

### 4.2 设计

#### 4.2.1 预算 fail-closed

现状 `modelgateway/quota.py:46-54` 在 Redis 异常时 `return unlimited()`，等于“Redis 挂了就不限预算”，
失控 Agent 可烧穿月配额。E3 改为：

- 默认 `TIDAL_MGW_BUDGET_FAIL_MODE=closed`。Redis 读写异常 → `BudgetResult(False, "budget_unavailable")`
  → HTTP 503 + `Retry-After`，**不调用上游**。
- 允许显式 `degrade_to_usage_repo=true`：仅当 `UsageRepo` 是权威且可读时，回退到 PG 日聚合；
  PG 也不可用仍拒绝。禁止“无数据即放行”。
- 熔断：连续 N 次 Redis 失败打开 budget 熔断，快速失败并告警 `mgw_budget_unavailable_total`；
  恢复后 half-open 试探，不一次性放开。
- 预算检查顺序固定为：**认证 → 模型别名解析 → 白名单 → 预算 → 路由**。预算必须用解析后的
  deployment 与逻辑模型双重校验，防止 LiteLLM #24770 式绕过。
- 预算 key 含 `(tenant_id, task_id, model)`；租户日预算、任务生命周期预算、per-model 预算三层；
  超限返回 429 与明确错误码，让 Agent 优雅退出而不是无限重试。

#### 4.2.2 虚拟密钥层级与模型白名单

- 三级 key：平台根 key（仅运维）→ 租户 key（长期，绑定租户预算）→ 任务临时 key
  （TTL ≤ 任务最大时长，绑定任务预算、模型白名单、rpm/tpm）。Agent 沙箱只拿到任务临时 key，
  且该 key 只能访问 model-gateway。
- 任务 key 由 apiserver 内部端点在任务准入后签发；通过 projected token/CSI 挂载，
  **禁止环境变量**（会出现在 `/proc/<pid>/environ`、崩溃 dump、子进程继承）。
- `VirtualKey` 携带 `allowed_models`（逻辑模型名集合）、`budget`、`rpm`、`tpm`、`expires_at`、
  `task_id`/`tenant_id`/`owner_uid`。网关 JWT claims 增加 `tidal:models`、`tidal:key_id`、
  `tidal:budget_scope`。
- 请求中的 `model` 只作为逻辑名；网关先解析为 deployment，再用**解析后的 deployment 所属模型**
  校验白名单与预算；请求体禁止直接指定 `deployment`/`upstream` 字段（`extra="forbid"` 或显式拒绝）。
- 模型管理接口（新增/改别名/改权重）必须写审计、触发预算重算、进入灰度；未授权管理员不可改。
- 未知别名返回 400；key 不含该模型返回 403；模型白名单与预算拒绝都写决策审计。

#### 4.2.3 凭据租约（Vault dynamic secrets 式）

现状 JIT 只有 TTL 上限、scope 防升级、任务结束吊销；缺 lease_id/续租/批量吊销/审批。E3 新增：

```python
# platform/tidal/lease.py（新增，frozen）
class LeaseStatus(str, Enum):
    ACTIVE="active"; RENEWED="renewed"; REVOKED="revoked"; EXPIRED="expired"

class CredentialLease(BaseModel):        # frozen
    lease_id: str; credential_id: str; task_id: str; owner_uid: str
    scope: dict[str, Any]
    issued_at: datetime; ttl_s: int; renew_count: int = 0; max_renews: int = 3
    status: LeaseStatus = LeaseStatus.ACTIVE
    revoked_at: datetime | None = None; revoke_reason: str | None = None
    def needs_renewal(self, now: datetime, threshold: float = 0.5) -> bool: ...
    def renewed(self, now: datetime, ttl_s: int) -> "CredentialLease": ...
    def revoked(self, now: datetime, reason: str) -> "CredentialLease": ...
    def is_active(self, now: datetime) -> bool: ...

class SensitiveCredentialPolicy(BaseModel):  # frozen，独立表，不改 Distribution 模型
    credential_id: str; requires_approval: bool = False
    approver_roles: frozenset[str] = frozenset({"tenant-admin"})
    dual_approval: bool = False; max_ttl_s: int = 3600
```

- **签发**：任务开始或首次 `vault.use` 时签发；TTL = min(请求 TTL, 任务窗口剩余, 凭据剩余有效期,
  租约上限)。写 `credential_lease` 表与审计 `credential.lease_issued`。
- **续租**：TTL 过半且任务仍在运行 → 续租；续租前重新校验 `credential.owner_uid == task.owner_uid`、
  任务状态、窗口、凭据 status、策略决策；任一失败 → 吊销并让任务失败/告警。续租次数 ≤ `max_renews`。
- **吊销触发**：任务正常结束、取消/失败、窗外使用、跨 owner 使用、策略拒绝、凭据吊销、离职。
  安全触发自动执行，不依赖人工。
- **批量吊销**：`revoke_prefix(uid)` 按 owner 吊销全部 lease；`revoke_prefix(host)` 按 host 吊销；
  离职 saga 调用，1 小时内收敛。撤销列表/版本号用于无法即时删除的 JIT token。
- **审批**：敏感凭据（生产 repo、财务系统）标记 `requires_approval`；每次任务使用需说明理由、
  指定时长，tenant-admin 审批；L4 双人审批；审批记录入哈希链审计；审批只授权本次 lease，
  不改变凭据长期状态；超时未审批自动拒绝。
- **凭据使用策略**：`vault.use` 在解密前调用 E1 `PolicyEngine.decide(CREDENTIAL_USE)`；
  拒绝时凭据不注入、不进入解密；PEP-3 与租约绑定，策略撤销在下一个决策点生效。

#### 4.2.4 成本归因

- `metering.py` 记录 `tenant_id/task_id/model/deployment/tokens_in/tokens_out/cost/latency`；
  `usage_service` 修复 `tokens_out=0`，按输入/输出分离聚合；结算/日报可按租户、模板、模型解释
  “这一夜花了多少、花在哪”。
- 成本口径不接受 Agent 自报；网关计量为权威；usage 与结算对账差异告警。

### 4.3 additive 接口

```python
# platform/tidal/lease.py
class LeaseRepo(Protocol):
    async def create(self, lease: CredentialLease) -> None: ...
    async def get(self, lease_id: str) -> CredentialLease | None: ...
    async def by_task(self, task_id: str) -> list[CredentialLease]: ...
    async def by_owner(self, owner_uid: str, active_only: bool = True) -> list[CredentialLease]: ...
    async def save(self, lease: CredentialLease) -> None: ...
    async def revoke_prefix(self, *, owner_uid: str | None = None, host: str | None = None,
                            reason: str, now: datetime) -> int: ...
    async def sweep_expired(self, now: datetime) -> int: ...

class LeaseService:   # 纯编排，依赖 vault/ports/policy，不直接 I/O
    async def issue(self, credential_id: str, *, task_id: str, owner_uid: str, ttl_s: int) -> CredentialLease: ...
    async def use(self, lease_id: str, *, task_id: str, owner_uid: str) -> AsyncContextManager[bytes]: ...
    async def renew(self, lease_id: str, *, now: datetime) -> CredentialLease: ...
    async def revoke(self, lease_id: str, *, reason: str, actor: str) -> None: ...
```

- `VirtualKey`/`Budget` 定义在 `modelgateway/virtual_keys.py`；`BudgetGuard` 协议在 `modelgateway/budget.py`。
- `Credential` additive：不修改 `tidal/distribution.py`（E4 owner）；审批元数据放
  `SensitiveCredentialPolicy` 独立表，按 `credential_id` 关联。
- API：`POST /internal/v1/model-keys`（apiserver 签发任务 key）、`POST /internal/v1/model-keys/{id}/revoke`；
  `GET /api/v1/credentials/{id}/leases`、`POST /api/v1/credentials/{id}/leases/{lease_id}/renew`、
  `POST /api/v1/credentials/leases/revoke-prefix`（tenant-admin/platform-admin）、
  `POST /api/v1/credentials/{id}/approval`（审批）。
- 配置：`TIDAL_MGW_BUDGET_FAIL_MODE=closed`、`TIDAL_MGW_DEGRADE_TO_USAGE_REPO=false`、
  `TIDAL_MGW_TASK_KEY_TTL_S=86400`、`TIDAL_VAULT_LEASE_MAX_RENEWS=3`、
  `TIDAL_VAULT_LEASE_RENEW_THRESHOLD=0.5`、`TIDAL_VAULT_SENSITIVE_APPROVAL=true`。
- 指标：`mgw_budget_decisions_total{result,scope}`、`mgw_budget_unavailable_total`、
  `mgw_model_denied_total{reason}`、`credential_lease_active`、`credential_lease_renew_total{result}`、
  `credential_lease_revoke_total{reason}`、`credential_approval_pending_age_seconds`。

### 4.4 文件边界（E3 独占）

- `platform/tidal/lease.py`（新）、`platform/tidal/adapters/vault_lease.py`（新）
- `platform/tidal/adapters/vault.py`（既有，唯一 owner：use 集成策略/lease）
- `platform/services/modelgateway/config.py`、`schemas.py`、`quota.py`、`service.py`、`auth.py`、
  `metering.py`、`routing.py`、`circuit.py`、`proxy.py`、`ratelimit.py`、`upstream.py`（既有，唯一 owner）
- `platform/services/modelgateway/virtual_keys.py`、`budget.py`（新）
- `platform/services/apiserver/routers/credentials.py`（新或既有，E3 唯一 owner）、
  `routers/model_keys.py`（新）
- `platform/alembic/versions/0004_leases_keys.py`（新：`credential_lease`、`sensitive_credential_policy`、
  `virtual_key`、`model_budget`）
- `platform/tests/unit/modelgateway/**`、`tests/unit/vault/test_lease.py`、
  `tests/e2e/test_budget_failclosed.py`、`tests/e2e/test_lease_lifecycle.py`

> 不修改：`tidal/distribution.py`（E4）；`modelgateway/sovereignty_check.py`（E2，E3 调用）；
> `services/policy/**`（E1，E3 通过 client 调用）；`services/distributor/**`（E4）。

### 4.5 TDD 任务卡（9）

| # | 任务卡 | RED 测试要点 | GREEN 验收 |
|---|---|---|---|
| E3-T1 | 预算 fail-closed | Redis 异常→503；不调用上游；`degrade_to_usage_repo` 语义；熔断；恢复试探；告警 | `quota.py` 单测；故障注入 e2e |
| E3-T2 | 虚拟密钥模型与签发 | root/tenant/task 层级；TTL 上限；模型集合；rpm/tpm；任务绑定；越权签发拒绝 | `virtual_keys.py` 单测；key 不含明文上游密钥 |
| E3-T3 | 别名解析与白名单 | 别名→deployment；请求直指 deployment 拒绝；未知别名 400；key 不含模型 403；模型管理变更审计 | `service.py` e2e；绕过用例 100% 拒绝 |
| E3-T4 | 多维预算 | 租户/任务/per-model；日/任务生命周期；估算 vs 实际；429；重置；并发扣减 | 预算表驱动；超限不扣费 |
| E3-T5 | 租约模型 | 签发/续租/吊销/过期；TTL ≤ 窗口；50% 续租；max_renews；frozen 迁移；非法迁移 | `lease.py` 单测 ≥95% |
| E3-T6 | 续租与吊销触发 | 跨 owner/任务不符/窗外/策略拒绝/取消；自动吊销；`revoke_prefix(uid)`；离职集成 | `LeaseService` e2e；吊销 100% 收敛 |
| E3-T7 | 敏感凭据审批 | requires_approval；理由/时长；L4 双人；超时拒绝；审批只授权本次；审计 | 审批 API e2e；未审批不签发 |
| E3-T8 | 任务 key 注入与吊销 | projected token/CSI；禁止 env；任务结束吊销；离职批量吊销；日志无明文 | runner e2e；`/proc` 扫描无 key |
| E3-T9 | 网关 API/指标/审计 | 401/403/429/503；信封；指标 label；决策审计；错误不泄露上游/密钥 | API e2e；审计链验证 |

### 4.6 验收标准

1. Redis 故障时预算 100% 拒绝，无上游请求；恢复后自动 half-open，不一次性放行。
2. 任何通过别名/部署名/请求字段绕过模型白名单或预算的尝试 100% 拒绝；模型管理变更可追溯。
3. 任务临时 key TTL ≤ 任务窗口；沙箱环境变量/`/proc`/日志中无 key；任务结束 key 立即失效。
4. 凭据 lease 续租前重新校验 owner/task/策略/窗口；跨 owner/窗外/策略拒绝 100% 自动吊销。
5. 离职 1 小时内 `revoke_prefix(uid)` 吊销全部 lease 与 JIT token；批量吊销可审计、可重放。
6. 敏感凭据未审批不签发；L4 双人审批；审批记录入哈希链。
7. `tokens_out` 不再恒 0；成本可按 tenant/task/model 归因；既有测试不回归。

---

## 5. E4 多仓 changeset 分发 + runner 生产装配（D2 14 / D10 4 / D1 12）

### 5.1 影响维度与权重

- **D2 核心功能（权重 14）**：runner 无生产入口导致“提交→调度→真实 K8s Job”未闭环；多仓 changeset
  缺失导致“一夜改几百 repo”退化为单仓执行器。E4 完成后 D2 目标 90。
- **D10 分发与结算（权重 4）**：单 target、无 preview/partial/reconcile；E4 完成后 D10 目标 88。
- **D1 架构与设计（权重 12）**：runner 生产装配恢复“scheduler→JobLauncher→runner”的分层闭环；
  D1 目标 88。
- 独立加权增益约 **+1.76**，排序第 4；但 runner 子任务是“上线一票否决”，作为 W0 立即执行。

### 5.2 设计

#### 5.2.1 多仓 changeset：spec → preview → execute → reconcile

借鉴 Sourcegraph Batch Changes，但执行仍发生在 TidalAgent 沙箱，distributor 只负责分发：

1. **声明式 batch spec**：`distribution.yaml` 声明目标 repo 查询/白名单、base/head 分支策略、
   产物到变更的映射、draft/自动合并、最大目标数、限流。意图可版本化、可 review。
2. **plan 与 changeset 一等对象**：`DistributionPlan` 一次分发计划；`Changeset` 每个 repo 一个，
   记录 repo/base/head/commit/PR/状态/错误/重试次数。旧 `DistributionRecord` 保留，单目标路径不变。
3. **preview（dry run）**：只读，生成每个 repo 的 diff 摘要、冲突检测、预计 PR 数、预计限流耗时；
   不写任何远端。用户确认后才 execute。
4. **execute**：每个 changeset 独立执行、独立重试；一个 repo 失败不回滚其他 repo；
   全部结束进入 `delivered/partial/failed`；控制台明确展示“哪些成功、哪些失败、失败原因”。
5. **reconcile**：定期轮询 PR 状态（open/merged/closed），更新 changeset；已合并/关闭进入终态；
   stale 计划告警；不重复开 PR。
6. **安全**：凭据仍由服务端代理，按 repo 最小权限签发；`owner_uid` 强绑定不变；绝不 force-push；
   非快进回退 MR；draft PR 优先；按团队聚合通知，避免 review 风暴。
7. **幂等键**：`(plan_id, repo, base_branch, change_hash)`；重复执行不重复开 PR。
8. **限流**：按代码托管 host 做令牌桶，按 repo 分组，避免触发二级限流。

#### 5.2.2 状态机

```python
# platform/tidal/changeset.py（新增，frozen）
class ChangesetState(str, Enum):
    PENDING="pending"; PREVIEWING="previewing"; PREVIEWED="previewed"
    QUEUED="queued"; EXECUTING="executing"; OPEN="open"; MERGED="merged"
    CLOSED="closed"; FAILED="failed"; SKIPPED="skipped"

class PlanState(str, Enum):
    DRAFT="draft"; PREVIEWING="previewing"; PREVIEWED="previewed"
    EXECUTING="executing"; DELIVERED="delivered"; PARTIAL="partial"
    FAILED="failed"; CANCELLED="cancelled"

class ChangesetTarget(BaseModel):    # frozen
    repo: str; base_branch: str; head_branch: str
    change_hash: str; draft: bool = True; title: str | None = None

class DistributionPlan(BaseModel):   # frozen
    plan_id: str; task_id: str; owner_uid: str
    targets: tuple[ChangesetTarget, ...]
    state: PlanState = PlanState.DRAFT
    created_at: datetime; updated_at: datetime

class Changeset(BaseModel):          # frozen
    changeset_id: str; plan_id: str; repo: str
    base_branch: str; head_branch: str
    commit_sha: str | None = None; pr_url: str | None = None
    state: ChangesetState = ChangesetState.PENDING
    attempts: int = 0; error: str | None = None
    updated_at: datetime
```

迁移表以常量导出，非法迁移抛 `InvalidTransition`。`partial` 表示至少一个成功且至少一个失败；
`failed` 表示全部失败；`delivered` 表示全部成功。`OPEN/MERGED/CLOSED` 由 reconcile 驱动，
不阻塞 plan 终态（plan 的 `delivered/partial` 指“已成功创建 changeset”，不是“已合并”）。

#### 5.2.3 runner 生产装配（脱离 fake-first）

现状：`platform/services/runner/` 无 `main.py`；`deploy/compose/docker-compose.yml:159-170` 用
`create_app(RunnerServices())` 启动所有依赖为 None 的 runner；Dockerfile 默认 apiserver；
Helm runner 未覆写 command。E4 新增：

- `services/runner/main.py`：加载 settings → 构建 PG 仓储（TaskRepo/RunMetadataRepo/AuditRepo/
  UsageRepo/CredentialRepo）→ KubernetesGateway → JobControlService → Informer/Reconciler →
  HeartbeatService → PresignService → NamespacePool（E1）→ PolicyEngine client（E1）→
  启动 uvicorn + 后台任务；缺失任一必需依赖则启动失败，**不允许 None 依赖**。
- `services/wiring/production.py`：`build_production_runner(settings) -> RunnerServices`，
  返回所有字段非 None 的装配；`production` 模式下若检测到 memory 仓储直接拒绝启动。
- `services/runner/repositories_pg.py`：PG-backed `RunMetadataRepo`/`TaskRepo` 适配，保留
  `updated_at` 乐观锁；任务队列继续 `FOR UPDATE SKIP LOCKED`；迁移由 0005 创建。
- `RunnerServices` additive：新增 `namespace_pool`、`policy_client`、`production: bool` 字段，
  默认 None/False，旧构造仍可用；`create_app` 在 production 模式校验非 None。
- compose：runner command 改为 `python -m services.runner.main`，注入 PG/Redis/S3/K8s 配置；
  Helm `deployment-runner.yaml` 覆写 command/args 与 readiness/liveness；`helm test` 冒烟
  `/readyz` 且执行一次 launch/cancel（fake K8s 或预发集群）。
- 优雅停机：SIGTERM → 停止接新任务 → informer 停止 → 对运行中 Job 发 drain → 等待
  `terminationGracePeriodSeconds` → 退出；不得丢心跳/丢状态。

### 5.3 additive 接口

```python
# platform/tidal/changeset.py
class ChangesetRepo(Protocol):
    async def save_plan(self, plan: DistributionPlan) -> None: ...
    async def get_plan(self, plan_id: str) -> DistributionPlan | None: ...
    async def plans_by_task(self, task_id: str) -> list[DistributionPlan]: ...
    async def save_changeset(self, cs: Changeset) -> None: ...
    async def changesets(self, plan_id: str) -> list[Changeset]: ...
    async def by_state(self, state: ChangesetState) -> list[Changeset]: ...

class BatchSpec(BaseModel):          # frozen
    version: Literal["v1"] = "v1"
    repos: tuple[str, ...]
    base_branch: str; head_branch_template: str
    change_source: str                 # 产物映射规则，非任意脚本
    draft: bool = True; max_targets: int = 500
    rate_limit_per_host: int = 10
```

- 解析器 `parse_batch_spec(yaml_text) -> BatchSpec`：严格 schema、拒绝未知字段、repo 必须在
  owner 凭据/组织白名单内、`max_targets ≤ 500`、分支名安全校验、拒绝路径遍历。
- API：`POST /api/v1/distribution-plans`（body: batch spec 或 task_id；返回 preview）、
  `POST /api/v1/distribution-plans/{id}/execute`、`GET /api/v1/distribution-plans/{id}`、
  `POST /api/v1/changesets/{id}/retry`、`POST /api/v1/distribution-plans/{id}/cancel`；
  内部 `POST /internal/v1/plans/{task_id}/preview`。
- 配置：`TIDAL_DISTRIBUTOR_MAX_TARGETS=500`、`TIDAL_DISTRIBUTOR_PREVIEW_TTL_S=3600`、
  `TIDAL_DISTRIBUTOR_RATE_LIMIT_PER_HOST=10`、`TIDAL_RUNNER_MODE=production|memory`、
  `TIDAL_RUNNER_REQUIRE_PG=true`。
- 指标：`distribution_plan_state_total{state}`、`changeset_state_total{state}`、
  `changeset_retry_total{repo}`、`changeset_preview_duration_seconds`、
  `runner_ready_dependencies{name}`、`runner_launch_total{result}`。

### 5.4 文件边界（E4 独占）

- `platform/tidal/changeset.py`（新）、`platform/tidal/distribution.py`（既有，唯一 owner）
- `platform/services/distributor/planner.py`、`executor.py`、`service.py`、`store.py`、`routes.py`、
  `gitproxy.py`、`filesync.py`、`webhook.py`、`jit.py`（既有，唯一 owner）
- `platform/services/distributor/changeset.py`、`batchspec.py`、`reconcile.py`（新）
- `platform/services/runner/main.py`、`repositories_pg.py`（新）
- `platform/services/runner/app.py`、`gateway.py`、`jobs.py`、`informer.py`、`reconciler.py`、
  `heartbeat.py`、`presign.py`、`launcher.py`、`config.py`（既有，唯一 owner）
- `platform/services/wiring/production.py`（新）
- `deploy/compose/docker-compose.yml`（runner service，唯一 owner）
- `deploy/helm/tidal-agent/templates/deployment-runner.yaml`（既有，唯一 owner）
- `platform/alembic/versions/0005_changesets.py`（新：`distribution_plan`、`changeset`、
  `runner_run_metadata` 索引）
- `platform/tests/unit/changeset/**`、`tests/unit/distributor/**`、`tests/unit/runner/**`、
  `tests/e2e/test_multi_repo_changeset.py`、`tests/e2e/test_runner_production_wiring.py`

> 不修改：`services/distributor/lease.py`（E3 不建此文件，lease 在 vault 层）；`services/policy/**`（E1）；
> `deploy/helm/values.yaml`（E5）；其他 deployment 模板（E5）。

### 5.5 TDD 任务卡（9）

| # | 任务卡 | RED 测试要点 | GREEN 验收 |
|---|---|---|---|
| E4-T1 | batch spec 解析 | 未知字段拒绝；repo 白名单；max_targets>500；分支非法；路径遍历；change_source 非脚本 | `batchspec.py` 单测；非法 spec 全拒绝 |
| E4-T2 | plan/changeset 状态机 | 非法迁移；partial 语义；attempts 上限；终态；幂等键；frozen | `changeset.py` 单测 ≥95% |
| E4-T3 | preview | 零远端写入；diff 摘要；冲突检测；预计 PR/耗时；权限预检；preview 过期 | `preview` e2e；假宿主写调用数为 0 |
| E4-T4 | execute/partial/retry | 每 repo 独立；一个失败不回滚；重试≤3；draft 优先；令牌桶；审计 | 500 repo 模拟；partial 汇总正确 |
| E4-T5 | reconcile | 轮询 open/merged/closed；stale 告警；不重复开 PR；终态更新 | 假宿主状态机 e2e |
| E4-T6 | API 与通知聚合 | owner 绑定；team 聚合；信封；403/409；cancel 关闭 draft；审计 | API e2e；通知不泄露 params |
| E4-T7 | runner main 装配 | 所有依赖非 None；缺失配置启动失败；PG 仓储；K8s gateway；informer；心跳/presign | `main.py` 单测；`readyz` 依赖表 |
| E4-T8 | PG 生产仓储 | 乐观锁冲突；SKIP LOCKED 不重复；迁移可回滚；production 拒绝 memory | PG 集成（有 DSN 时）；无 DSN skip 但单测覆盖 |
| E4-T9 | compose/helm + e2e | command 正确；helm test；submit→launch→heartbeat→complete；drain；空 RunnerServices 拒绝 | compose smoke；helm template 断言；e2e 全绿 |

### 5.6 验收标准

1. `helm install` 后 runner `/readyz` 为 true，提交任务能真实创建 K8s Job 并回写状态；
   compose 不再出现空 `RunnerServices()`。
2. production 模式下缺失 PG/K8s/S3 配置启动失败；memory 仓储只在 `TIDAL_RUNNER_MODE=memory` 可用。
3. 一次 plan 可覆盖 500 个 repo；preview 零写入；execute 部分成功进入 `partial` 且逐 repo 可重试；
   reconcile 能收敛 merged/closed。
4. 幂等键保证重复执行不重复开 PR；绝不 force-push；非快进回退 MR；draft 默认。
5. 批量通知按团队聚合；控制台/ API 能回答“哪些成功、哪些失败、为什么”。
6. 优雅停机不丢心跳/状态；drain 后运行中任务可恢复。
7. 既有分发/结算测试不回归；新增覆盖率 ≥85%。

---

## 6. E5 HA/DR + 可观测完善（D7 10）

### 6.1 影响维度与权重

- **D7 可观测与运维（权重 10）**：基线 67。大盘/告警/runbook/leader/PDB 已有，但备份/恢复演练缺失、
  runner 装配破坏可运维性、无 Loki/Tempo、告警未到人。E5 完成后 D7 目标 80。
- 独立加权增益约 **+1.30**，排序第 5。E5 不阻塞主链路，但 DR 证据是 95 分与合规审计的硬要求。

### 6.2 设计

#### 6.2.1 控制面韧性与反亲和

- 所有控制面 Deployment 默认 ≥2 副本；PDB `minAvailable=1`（runner 可 `maxUnavailable=1`，
  但必须保证 in-flight 任务有 drain）；`topologySpreadConstraints` 按 `kubernetes.io/hostname`
  与可用区打散；关键服务 required anti-affinity，避免同节点双副本。
- `priorityClassName: tidal-control-plane`（高于 agent）；`terminationGracePeriodSeconds` ≥ drain
  预算；`preStop` 先摘流量再退出；`startupProbe` 防慢启动被误杀；`readinessGates` 等待依赖
  （PG/Redis/K8s API/策略 bundle）。
- 控制面幂等：reconciler 以 `resourceVersion`/`updated_at` 乐观锁；outbox 事件至少一次投递；
  leader 用 Redis lease + fence + PG CAS（既有 `scheduler/leader.py`/`fence.py` 保留），
  E5 补故障切换测试与陈旧 leader 隔离。
- Kueue/Koordinator 不可用时的降级：停止新准入、保留已运行任务、告警；不绕过窗口/配额。

#### 6.2.2 PG HA、Redis 与对象存储

- PG：CloudNativePG 3 实例（或企业外部 RDS），`synchronous_commit=remote_apply`，pgBouncer
  连接池；主备切换后应用重连（指数退避）；迁移 Job 单实例执行，带 advisory lock。
- Redis：Sentinel/Cluster 3 节点，AOF `everysec`；budget/ratelimit 客户端支持 failover 重连；
  E3 的 fail-closed 语义在 Redis 切换期间保持拒绝，不因重连窗口放行。
- 对象存储：MinIO 4 节点纠删码（或企业 S3），版本化开启；审计桶启用 Object Lock；
  产物/检查点桶与审计桶分离，密钥分离。

#### 6.2.3 备份、PITR 与恢复演练

- 每日全量 base backup + 持续 WAL 归档到域内对象存储；加密（KMS）；保留 30 天；
  每月首个全备保留 90 天；备份失败/延迟告警。
- PITR：恢复到任意时间点；恢复到临时 namespace 跑校验（行数、关键表、审计链 verify、
  应用 smoke），通过后才允许生产切换。
- `scripts/dr/drill.py`：编排“快照→恢复→校验→smoke→报告”；记录 RTO/RPO 实测值；
  `scripts/restore/restore_pg.py`、`restore_minio.py` 可单独执行；每季度演练一次，报告入库。
- 目标：RTO ≤ 30 分钟、RPO ≤ 5 分钟；演练失败必须开缺陷并阻断发布。

#### 6.2.4 DR 场景与故障预案

| 场景 | 预案 | 验证 |
|---|---|---|
| PG 主库故障 | 自动 failover；应用重连；检查复制延迟与数据一致性 | 杀主演练；RTO/RPO 记录 |
| Redis 故障 | Sentinel 切换；预算/限流 fail-closed；恢复后 half-open | 杀主演练；无超预算请求 |
| 对象存储节点故障 | MinIO 纠删码自愈；上传重试；审计桶只读保护 | 摘节点演练；数据可读 |
| 控制面节点故障 | PDB + 反亲和 + 重新调度；leader 重新选举 |  Drain 节点；无重复调度 |
| 区域/机房故障 | 域内备份恢复；DNS/入口切换；只读降级 | 半年一次桌面+部分实操 |
| 审计锚定失败 | 阻断高风险动作；告警；补锚定后恢复 | 注入 KMS/桶故障 |

#### 6.2.5 告警补全与可观测

至少补齐以下告警（Prometheus 规则 + Alertmanager 路由 + runbook 链接）：

1. `RunnerNotReady`：`/readyz` 失败 >2 分钟或依赖缺失。
2. `PolicyBundleStale`：bundle 年龄 >24h 或验签失败。
3. `PolicyDenySpike`：硬拒绝/越权拒绝 5 分钟 >阈值（安全信号）。
4. `BudgetUnavailable`：Redis/PG 预算不可用 >1 分钟。
5. `LeaseExpirySurge`：租约过期/吊销异常升高。
6. `AuditAnchorFailed`：Merkle 锚定失败或年龄 >26h。
7. `ChangesetPartialStuck`：partial 计划 >24h 未收敛。
8. `BackupFailed` / `WALArchiveLag`：备份失败或 WAL 延迟 >15 分钟。
9. `PGReplicationLag`：复制延迟 >30 秒。
10. `RedisFailover`：主备切换事件。
11. `EgressDeniedSpike`：egress 拒绝异常升高（可能是逃逸/配置错误）。
12. `CertificateExpiry`：内部 TLS/客户端证书 <30 天。

大盘：cluster-inference、tidal-scheduling、tenant 保留；新增 sovereignty（egress 拒绝、端点拒绝、
DNS 负测、审计锚定）、DR（备份年龄、复制延迟、恢复演练结果）、cost（tenant/model/tokens_in/out）。
SLO burn rate 告警；窗口内预期抢占抑制，避免噪声。

### 6.3 additive 接口与配置

- 不新增业务 API；运维 API：`GET /internal/v1/ops/backup/status`、`POST /internal/v1/ops/dr/drill`
  （platform-admin + 服务令牌，审计）。
- Helm values additive：`backup.enabled`、`backup.schedule`、`backup.retentionDays`、
  `postgres.ha.replicas`、`redis.sentinel.enabled`、`minio.erasure.enabled`；
  旧 values 不传使用默认，不破坏渲染。
- 配置：`TIDAL_BACKUP_BUCKET`、`TIDAL_BACKUP_KMS_KEY_REF`、`TIDAL_DR_RTO_MINUTES=30`、
  `TIDAL_DR_RPO_MINUTES=5`、`TIDAL_ALERT_RUNBOOK_BASE_URL`。
- 指标：`backup_last_success_timestamp`、`wal_archive_lag_seconds`、`pg_replication_lag_seconds`、
  `dr_drill_duration_seconds`、`dr_drill_success`、`alert_delivery_failures_total`。

### 6.4 文件边界（E5 独占）

- `deploy/helm/tidal-agent/values.yaml`、`Chart.yaml`、`templates/_helpers.tpl`（既有，唯一 owner）
- `deploy/helm/tidal-agent/templates/deployment-apiserver.yaml`、`deployment-scheduler.yaml`、
  `deployment-watchdog.yaml`、`deployment-model-gateway.yaml`、`deployment-mcp-gateway.yaml`、
  `deployment-console.yaml`（既有，唯一 owner；runner 归 E4）
- `deploy/helm/tidal-agent/templates/poddisruptionbudget.yaml`、`hpa.yaml`、`servicemonitor.yaml`
  （既有，唯一 owner）
- `deploy/helm/tidal-agent/templates/backup-cronjob.yaml`、`wal-archive.yaml`、`pg-cluster.yaml`、
  `redis-cluster.yaml`、`minio-cluster.yaml`（新）
- `deploy/prometheus/rules/**`（既有，唯一 owner）、`deploy/alertmanager/**`（既有/新）
- `deploy/grafana/dashboards/**`（既有，唯一 owner；新增 sovereignty/dr/cost）
- `scripts/dr/**`、`scripts/restore/**`（新）
- `deploy/tests/test_ha.py`、`test_backup.py`、`test_dr.py`、`test_alerts.py`（新/既有）
- `plans/specs/07-runbook.md`（既有，唯一 owner：DR/备份/告警章节更新）

> 不修改：`deploy/helm/tidal-agent/templates/networkpolicy-*.yaml`、`egress-gateway.yaml`、
> `otel-collector.yaml`、`loki.yaml`、`tempo.yaml`、`minio-worm.yaml`（E2）；`deployment-runner.yaml`
> 与 `docker-compose.yml`（E4）。

### 6.5 TDD 任务卡（8）

| # | 任务卡 | RED 测试要点 | GREEN 验收 |
|---|---|---|---|
| E5-T1 | PDB/反亲和/拓扑 | 副本数 <2；PDB minAvailable；required anti-affinity；spread；terminationGrace；priority | `helm template` 断言；`test_ha.py` |
| E5-T2 | PG HA | 3 副本；同步提交；pgBouncer；failover 重连；迁移单实例；复制延迟 | 渲染 + 预发 failover 演练 |
| E5-T3 | 备份/WAL/PITR | 每日全备；WAL 归档；加密；保留；恢复到临时 ns；行数/审计链校验 | `test_backup.py`；PITR 演练通过 |
| E5-T4 | DR 演练脚本 | 快照→恢复→校验→smoke→报告；RTO/RPO 实测；故障注入；失败阻断 | `scripts/dr/drill.py` dry-run + 预发实操 |
| E5-T5 | Redis/MinIO HA | Sentinel/Cluster；AOF；MinIO 纠删码/版本化/Object Lock；切换测试 | 渲染 + 杀主演练；数据可读 |
| E5-T6 | 告警补全 | 12 条规则语法/阈值；runbook 链接；inhibit；窗口抑制；路由到值班 | `promtool test rules`；`test_alerts.py` |
| E5-T7 | 大盘/SLO | sovereignty/dr/cost 大盘 JSON；burn rate；tenant 视图；无空 panel | Grafana 渲染校验；查询可执行 |
| E5-T8 | runbook/演练记录 | DR/备份/告警章节；值班表；季度演练；证据归档 | `07-runbook.md` 更新；演练报告入库 |

### 6.6 验收标准

1. 控制面任一单节点故障不影响服务；PDB 阻止同时驱逐双副本；leader 切换无重复调度。
2. PG 主库故障自动 failover，RTO ≤ 30 分钟、RPO ≤ 5 分钟（预发实测并记录）。
3. 每日备份成功、WAL 归档延迟 <15 分钟；恢复演练能恢复到临时 namespace 并通过校验。
4. Redis 切换期间预算 fail-closed，无超预算请求；MinIO 单节点故障数据可读。
5. 12 条告警可触发、可路由到值班、带 runbook；窗口内预期事件被抑制。
6. 新大盘能回答“主权是否闭环、DR 是否就绪、钱花在哪”；无空 panel/坏查询。
7. 既有部署测试不回归；新增测试覆盖渲染、脚本 dry-run、告警规则；ruff 全绿。

---

## 7. 文件边界互斥总表

> 同一路径只能出现在一个 owner 下。`新增` 表示本轮创建；`既有` 表示修改但唯一 owner。
> 未列出的文件默认不动；若必须动，先在本表登记并通知相关 owner。

| Owner | 目录/文件 | 类型 | 关键约束 |
|---|---|---|---|
| E1 | `platform/tidal/org.py`、`authz.py`、`quota_tree.py` | 新增 | 纯域、frozen、无 I/O |
| E1 | `platform/tidal/models.py`、`config.py` | 既有 | 只做 additive 字段；不改旧校验 |
| E1 | `platform/tidal/adapters/pg_org.py`、`alembic/versions/0002_org_abac.py` | 新增 | 只新增表/列/索引 |
| E1 | `platform/services/policy/**`、`identity_sync/**` | 新增 | 独立服务；不 import 其他服务内部 |
| E1 | `services/apiserver/routers/{org,policy,tasks}.py`、`authz_dep.py` | 新增/既有 | PEP-1；tasks.py 唯一 owner |
| E1 | `services/scheduler/admission.py`、`quota_gate.py` | 既有/新增 | PEP-2；不改 loop/main |
| E1 | `services/mcpgateway/{policy,policy_gate}.py`、`services/distributor/authz_gate.py` | 既有/新增 | PEP-3 薄 gate |
| E1 | `services/runner/{namespace_pool,provisioner}.py` | 新增/既有 | 池化；不碰 runner main |
| E1 | `deploy/helm/.../clusterqueue.yaml`、`localqueue-system.yaml` | 既有 | 多 BU 化；不改 values.yaml |
| E2 | `platform/tidal/sovereignty.py`、`merkle.py` | 新增 | 复用 E1 DataLevel |
| E2 | `services/runner/renders/{egress,tenant}.py` | 新增/既有 | 渲染 only；不碰 runner main |
| E2 | `services/egressgateway/**` | 新增 | 独立服务；PEP-4 执行 |
| E2 | `services/modelgateway/sovereignty_check.py` | 新增 | 不碰 E3 的 config/schemas |
| E2 | `services/apiserver/audit_anchor.py`、`routers/audit_proof.py`、`data_read_gateway.py` | 新增 | 不改既有 audit.py |
| E2 | `deploy/helm/.../networkpolicy-*.yaml`、`egress-gateway.yaml`、`dns-rpz.yaml`、`otel-collector.yaml`、`loki.yaml`、`tempo.yaml`、`minio-worm.yaml`、`values-airgap-*.yaml`、`configmap-platform.yaml` | 既有/新增 | 不碰 deployment-*.yaml |
| E2 | `deploy/kyverno/verify-images.yaml`、`scripts/{airgap,sovereignty}/**` | 新增 | 负向测试脚本 |
| E3 | `platform/tidal/lease.py`、`adapters/vault_lease.py`、`adapters/vault.py` | 新增/既有 | vault.use 唯一 owner |
| E3 | `services/modelgateway/{config,schemas,quota,service,auth,metering,routing,circuit,proxy,ratelimit,upstream}.py` | 既有 | 网关唯一 owner |
| E3 | `services/modelgateway/{virtual_keys,budget}.py` | 新增 | 不碰 sovereignty_check |
| E3 | `services/apiserver/routers/{credentials,model_keys}.py` | 新增/既有 | 审批/lease/key API |
| E3 | `alembic/versions/0004_leases_keys.py` | 新增 | 只新增表 |
| E4 | `platform/tidal/{changeset,distribution}.py` | 新增/既有 | distribution 唯一 owner |
| E4 | `services/distributor/{planner,executor,service,store,routes,gitproxy,filesync,webhook,jit,changeset,batchspec,reconcile}.py` | 既有/新增 | distributor 唯一 owner |
| E4 | `services/runner/{main,repositories_pg,app,gateway,jobs,informer,reconciler,heartbeat,presign,launcher,config}.py` | 新增/既有 | runner 唯一 owner |
| E4 | `services/wiring/production.py`、`deploy/compose/docker-compose.yml`、`deploy/helm/.../deployment-runner.yaml` | 新增/既有 | compose 唯一 owner |
| E4 | `alembic/versions/0005_changesets.py` | 新增 | 只新增表 |
| E5 | `deploy/helm/tidal-agent/{values.yaml,Chart.yaml,templates/_helpers.tpl}` | 既有 | 部署共享唯一 owner |
| E5 | `deploy/helm/.../deployment-{apiserver,scheduler,watchdog,model-gateway,mcp-gateway,console}.yaml`、`poddisruptionbudget.yaml`、`hpa.yaml`、`servicemonitor.yaml` | 既有 | 不碰 runner/主权模板 |
| E5 | `deploy/helm/.../{backup-cronjob,wal-archive,pg-cluster,redis-cluster,minio-cluster}.yaml` | 新增 | HA/DR |
| E5 | `deploy/prometheus/rules/**`、`deploy/alertmanager/**`、`deploy/grafana/dashboards/**` | 既有/新增 | 告警/大盘唯一 owner |
| E5 | `scripts/{dr,restore}/**`、`deploy/tests/test_{ha,backup,dr,alerts}.py`、`plans/specs/07-runbook.md` | 新增/既有 | DR 证据 |

**共享只读契约**：`tidal/ports.py`、`tidal/errors.py`、`tidal/adapters/pg_schema.py` 本轮不改；
新端口/错误/表分别落在各自模块与迁移。违反此规则视为评审阻断项。

---

## 8. additive 契约总表

| 契约 | 归属 | additive 方式 | 兼容性说明 |
|---|---|---|---|
| `Tenant.kind` 增加 `org_unit`；新增 `org_unit_id/bu/data_domain/sovereignty_profile` | E1 | 新枚举值 + 可选字段默认 None | 旧 `employee/team` 构造不变；旧 API 不返回新字段或返回 null |
| `TenantQuota` 增加 `storage_gb/mcp_calls_per_day/egress_gb` | E1 | 默认 0 | 旧配额校验不变；0 表示不限制/未启用 |
| `Task` 增加 `org_unit_id/project_id/data_level/zone` | E1 | 可选/默认 L2/None | 旧任务读取默认 L2；不改变状态机 |
| `PrincipalAttributes/ResourceAttributes/ActionAttributes/ContextAttributes` | E1 | 新模型 | 策略输入；不进入持久化任务记录 |
| `PolicyEngine.decide` | E1 | 新 Protocol | OPA/内存实现可替换；异常 deny |
| `QuotaTree.effective/check` | E1 | 新纯函数 | 不依赖 K8s；调度器调用 |
| `OrgUnit/Membership/ProjectGrant/Clearance` | E1 | 新 frozen 模型 | 独立表；不改变 Tenant 主键 |
| `DataClass/Zone/ExportControl/SovereigntyProfile/FlowDecision` | E2 | 新模型 | `DataLevel` 复用 E1；非法组合拒绝 |
| `merkle_root/proof/verify` | E2 | 新纯函数 | 不改 `tidal/audit.py`；输入为哈希序列 |
| `endpoint_allowed` | E2 | 新纯函数 | E3 配置加载时调用；失败即启动失败 |
| `VirtualKey/Budget/BudgetGuard` | E3 | 新模型/Protocol | 旧 `TokenBudgetGuard` 保留但默认 fail-closed |
| `CredentialLease/LeaseRepo/LeaseService` | E3 | 新模型/Protocol | 不改 `Credential`/`DistributionRecord`；审批元数据独立表 |
| `SensitiveCredentialPolicy` | E3 | 新模型/表 | 按 credential_id 关联；无记录视为不需要审批 |
| `DistributionPlan/Changeset/ChangesetTarget/BatchSpec` | E4 | 新模型 | 旧 `DistributionTarget/Record` 保留；单目标路径继续可用 |
| `ChangesetRepo` | E4 | 新 Protocol | 与旧 `Distributor` 端口并存；执行器按 plan 分派 |
| `RunnerServices` 增加 `namespace_pool/policy_client/production` | E4 | 可选字段默认 None/False | 旧 `create_app(RunnerServices())` 仍可构造，但 production 校验拒绝 |
| `build_production_runner` | E4 | 新函数 | 返回全非 None；memory 模式显式 |
| Helm `backup.*`/`postgres.ha.*`/`redis.sentinel.*`/`minio.erasure.*` | E5 | 新 values 默认关闭/单副本 | 旧 values 渲染不变；生产 overlay 开启 |
| 新告警/大盘 | E5 | 新文件 | 不改既有规则语义；窗口抑制保持 |

**API 信封**：所有新增 API 继续使用 `{success,data,error,meta}`；错误码新增
`policy_denied`、`export_control_denied`、`budget_unavailable`、`lease_expired`、`lease_revoked`、
`approval_required`、`changeset_partial`、`namespace_pool_exhausted`、`sovereignty_violation`，
HTTP 状态按 403/409/429/503 映射，不改变既有错误码。

---

## 9. 实施顺序、依赖与总体验收

### 9.1 依赖图

```
E1-T1/T2 (org/quota) ──► E1-T3/T4 (policy) ──► E1-T5/T6/T7 (PEP-1/2/3)
        │                         │
        │                         └──► E3-T6/T7 (lease 策略/审批)
        │                         └──► E2-T4 (PEP-4 数据读取)
        └──► E1-T8 (namespace pool) ──► E4-T7/T8 (runner 装配)
E2-T1 (classification) ──► E2-T3/T5 (egress/endpoint) ──► E2-T9 (audit WORM)
E3-T1/T2/T3 (W0) ──► E3-T4/T5 (budget/lease) ──► E3-T6/T7/T8
E4-T1..T6 (changeset) 可与 E3 并行；E4-T7..T9 (runner) 为 W0，优先
E5 与全部并行；DR 演练依赖 E2 的 WORM 桶与 E4 的 runner 就绪
```

### 9.2 合并门禁

每个工作流合并前必须：

1. `platform/.venv/bin/python -m pytest platform/tests -q` 全绿（既有 1,899 + 新增）。
2. `platform/.venv/bin/coverage report` 新增文件 ≥85%，域核心 ≥95%。
3. `ruff check platform agent-runtime scripts deploy` 全绿（含 deploy/tests，修复基线 29 错）。
4. `PYTHONPATH=platform platform/.venv/bin/python -m pytest deploy/tests -q` 全绿。
5. `console: npx vitest run` 与 `tsc -b && vite build` 全绿（涉及控制台契约时）。
6. 新增负向测试：越权、外部端点、未签名镜像、Redis 故障、lease 跨 owner、changeset 部分失败、
   备份恢复；每条必须有“拒绝/失败”断言，不只测成功路径。
7. 审计链 `verify_chain` 在新增动作后仍可验证；敏感字段扫描（秘密串不出现在日志/审计/异常）。

### 9.3 总体验收口径（迭代 1）

- 从任意 Agent Pod 访问公网/外部模型/元数据/跨 BU 服务，**100% 阻断并留痕**。
- 未签名镜像、未授权工具、无证受控数据访问，**100% 拒绝**。
- Redis 故障时模型预算 **100% 拒绝**；别名/部署绕过 **100% 拒绝**。
- 离职 **1 小时内**全量 token/lease/session 失效；批量吊销可审计。
- 审计 **100 万条校验 <5 秒**，篡改 1 条可定位；WORM 桶不可删改。
- 一次 changeset plan 覆盖 **500 repo**，preview 零写入，partial 可逐 repo 重试，reconcile 收敛。
- runner 生产装配 **无 None 依赖**；compose/helm 可真实 launch/cancel；优雅停机不丢状态。
- DR 演练 **RTO ≤ 30 分钟、RPO ≤ 5 分钟**；备份/恢复报告入库。
- 既有测试不回归；整体复评目标 **≥86**（E1+E2+E3+E4 完成）；E5 完成后向 **≥90**；
  真实 PG/K8s/10k 验证 + 气隙/供应链/WORM 全闭环后冲 **95**。

### 9.4 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| OPA 热路径单点 | 提交/工具调用延迟 | sidecar + 本地缓存 30s + 多副本；降级为“缓存决策 + 只读”；fail-closed 有明确错误码 |
| 组织树/HR 数据质量 | 权限错配、孤儿账号 | HR 为权威源；每日对账；孤儿隔离；不手工建账号 |
| namespace 池化弱化员工隔离 | 同部门互见 | 每任务 SA + 每任务 NetworkPolicy + gVisor；L4 独立 ns/节点池 |
| Cilium 语义误用 | 默认拒绝失效或 DNS 被封 | 生成器 golden test + `cilium policy validate`；显式放行 DNS/NTP/registry |
| 气隙更新滞后 | CVE 暴露 | 月度补丁窗 + 紧急通道 + 运行时检测；版本冻结策略 |
| 批量 PR 风暴 | review 崩溃 | draft 优先；按团队聚合；分批/限流；preview 预演 |
| runner 装配遗漏 | 生产 502 | production 模式拒绝 None；helm test 冒烟；启动依赖表 |
| lease 续租竞态 | 重复签发/吊销丢失 | PG 行锁 + 幂等 lease_id + `revoke_prefix` 事务；审计对账 |
| 备份/恢复未演练 | RTO/RPO 不可信 | 季度演练 + 报告入库 + 发布门禁 |
| 敏感属性隐私 | 合规反噬 | 法务确认最小字段；目的限定；仅受控项目采集；不进 prompt/日志 |

---

## 10. 未决问题（记录到 QUESTIONS.md）

- Q-201：组织层级最终几级？员工级 namespace 是否只保留给 L4/专属配额用户？
- Q-202：涉密 BU 独立集群（A 档）还是同集群独立节点池 + 独立 KMS？
- Q-203：数据分级由谁定级、谁复核、低标如何追责？是否引入第三方分类工具？
- Q-204：国籍/常驻等出口管制属性的采集范围与法律依据，需法务/HR 意见。
- Q-205：MCP adapter 自研 vs 采购的边界与总拥有成本。
- Q-206：180 天热 + 3 年冷的存储成本与分级保留策略，需财务/法务确认。
- Q-207：跨 BU 数据共享“双签”还是“数据 owner 单签 + 安全备案”？
- Q-208：气隙模型交付节奏（季度/月度）与紧急 CVE 通道审批人。
- Q-209：虚拟密钥的任务 key 注入用 projected token 还是 CSI？两者对 Windows/非 K8s 运行时的兼容性。
- Q-210：changeset 的“自动合并”是否允许？默认 draft + 人工合并，自动合并需单独策略。

---

> 本 Spec 是迭代 1 的实现蓝图，不是最终架构。任何实现偏离必须先在 `plans/QUESTIONS.md` 记录，
> 并在本文件更新契约表；评审以“负向测试是否通过、证据是否可复现”为准，不以文档自述为准。