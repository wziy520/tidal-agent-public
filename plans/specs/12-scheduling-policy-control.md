# E7 调度策略控制面 + 量级控制 + 分发隔离公平

> 用户三问：①调度优先级规则 ②调度量级控制 ③交付物隔离同步。
> 现状：多层优先级与静态量级控制已实现；分发隔离（owner 三重绑定）已实现。
> E7 增强：**管理员可动态配置的优先级规则 + 量级控制面 + 分发公平隔离与审计视图**。additive。

## 1. 可配置优先级规则（D2/D5）

```python
class PriorityBand(BaseModel):  # frozen
    name: str                  # P0/P1/P2/自定义
    weight: float              # 调度权重（越大越优先）
    match: dict                # 匹配条件：task_type?/bu?/priority_min?/clearance?
    preempt_lower: bool = False  # 是否可抢占低 band（tidal 内部，走 checkpoint）

class SchedulingPolicy(BaseModel):  # frozen，PG 存储，scheduler 热加载
    id: str = "default"
    priority_bands: list[PriorityBand]   # 默认 P0(w100)/P1(w50)/P2(w10)
    task_type_defaults: dict[str, int]   # code_dev→P1 等
    bu_weights: dict[str, float]         # BU 权重叠加
    volume: VolumeControl
    updated_by: str; updated_at: datetime; version: int
```
**出队排序**（scheduler 消费）：租户间 DRF(weight×bu_weight) → 租户内 band weight → EDF deadline → aging。
tidal 内部抢占：高 band preempt_lower 触发低 band checkpoint→requeue（复用 exit75，不耗重试预算）。
管理员可编辑 band/匹配/权重；变更审计 + 版本递增；shadow→enforce 灰度。

## 2. 动态量级控制（D2/D7）

```python
class VolumeControl(BaseModel):  # frozen
    global_concurrency_cap: int = 10000      # 全局同时运行上限（Q-011）
    admission_rate_per_cycle: int = 500      # 每周期准入上限
    cycle_interval_s: int = 5
    density_cap_per_node: int = 96
    batch_max: int = 500
    per_tenant_overrides: dict[str, TenantVolume]  # max_concurrent/rate 覆写
    global_paused: bool = False
    paused_tenants: list[str] = []
```
- scheduler 每周期从 PG 热加载 policy（version 变化即刷新），准入前应用：
  `slots = min(headroom×容量, global_cap - running, admission_rate, batch_max)`，
  跳过 paused/超 per_tenant cap 的租户；密度上限按节点计数。
- **暂停/恢复**：全局或按租户；暂停=停止准入+可选 drain（复用 HoldAndDrain）。
- 实时量级 API：`GET /api/v1/scheduling/live`→{running, admitted, queue_depth, headroom,
  available_slots, per_tenant_running, paused, policy_version}。

## 3. 分发隔离公平（D4/D10）

- **按 owner 分队列 + 加权轮转**：distributor 执行按 owner_uid 分桶，round-robin 出队，
  每 owner 速率限制（防批量分发饿死他人）；单 owner 失败不阻塞他人。
- **隔离审计视图**：`GET /api/v1/distributions/isolation-audit`（platform-admin/auditor）→
  每用户 {credential_id, host, scope, owner_bind_verified, result, ts}；owner 绑定校验失败高亮告警。
- 租户存储前缀隔离断言（file_sync 路径必含 owner 租户前缀，跨前缀拒绝）。
- 复用 vault.use 三重绑定 + ABAC PEP-3；分发公平不绕过安全校验。

## 4. API / 模型 / 边界

- 模型：tidal/scheduling_policy.py（新，上述 frozen 模型）；PG 表 scheduling_policies + alembic 迁移
- admin API（platform-admin）：`GET/PUT /api/v1/admin/scheduling-policy`（编辑+版本+审计）、
  `POST /api/v1/admin/scheduling/{pause|resume}`（body: global|tenant_id）、`GET /api/v1/scheduling/live`
- 分发公平：services/distributor（owner 分桶轮转+速率+隔离审计）
- **E7a 后端边界**：tidal/scheduling_policy.py、services/scheduler/**（policy 热加载+排序+量级）、
  services/apiserver/routers/{scheduling_admin,scheduling_live}.py（新）+app 挂载、services/distributor/**（公平）、
  alembic/**、tests/unit/{scheduling_policy,distributor_fairness}/**、tests/e2e/scheduling_policy*
- **E7b 控制台边界**：console/**（/admin/scheduling 页：优先级 band 编辑器+量级滑杆+暂停恢复+实时大盘；
  分发隔离审计 tab；TS 类型+MSW+vitest）
- 跨边界：复用 E1 policy/QuotaTree、vault、HoldAndDrain；不破坏现有单测

## 5. TDD 任务卡（验收）

1. band 匹配/权重排序（task_type/BU/priority_min 组合）；tidal 内部高 band 抢占低 band checkpoint
2. 量级上限生效（global_cap/admission_rate/density/per_tenant）；暂停全局/租户停止准入；热加载 version
3. 实时量级 API 数值正确（running/admitted/queue/slots）
4. 分发公平：owner 分桶轮转，批量 owner 不饿死他人；每 owner 速率；跨前缀拒绝
5. 隔离审计视图 owner_bind_verified；失败告警
6. admin RBAC（仅 platform-admin 编辑）；变更审计+版本
7. 控制台：band 编辑器/滑杆/暂停恢复/实时大盘/隔离审计渲染+守卫
覆盖率≥85%；安全负向（越权编辑/跨 owner 分发/超量级）必测。
