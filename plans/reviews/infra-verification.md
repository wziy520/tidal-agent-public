# 真实基础设施验证报告（PG / Redis / K8s）

> 执行角色：基础设施验证工程师（TidalAgent）
> 执行日期：2026-11-22 ｜ 环境：macOS x86_64、Docker 29.5.2、Python 3.13（`platform/.venv`）
> 镜像来源：Docker Hub 直连超时；统一经 `docker.m.daocloud.io` 拉取后本地重打 tag
> 目标：用真实 PG / Redis / Kubernetes 替代 fake-first 证据，审计 D3/D4/D7/D8 的“真实集群 80% 上限”

---

## 0. 结论速览

| 项 | 结果 | 证据 |
|---|---|---|
| 真实 PG 集成 | **10 passed**（3 个 service-local/队列表 + 7 个 PG 适配器契约） | `pytest tests/integration/test_pg_integration.py tests/unit/adapters/test_pg_unit.py -m integration` |
| 真实 PG 缺陷 | 发现并修复 **审计哈希时区不可逆** 缺陷 | `tidal/adapters/pg_aux.py` 的 `_as_utc()` |
| 真实 Redis 集成 | **4 passed**（锁互斥/所有权/TTL、fence 单调、令牌桶跨客户端状态） | 新增 `tests/integration/test_redis_integration.py` |
| 真实 Kubernetes e2e | **跑通（kind v1.31.0）**：渲染 → SSA apply → Job Complete → ConfigMap 校验 → SSA 幂等 → Running→删除 | 生产 renderer + 真实 API；k3d 因 ghcr helper 镜像不可达失败 |
| 全量回归 | **2418 passed, 14 skipped**（基线 1889；增量来自并行工作流） | `pytest tests -p no:warnings` |
| Ruff | **All checks passed!** | `platform/.venv/bin/ruff check .` |
| gVisor | **本机不可验证**（kind/k3d 仅 runc）；已验“渲染含 gvisor + 无 RuntimeClass 时 fail-closed” | `/tmp/tidal-e2e/run_e2e.py` 输出 |

---

## 1. 真实 PostgreSQL

### 1.1 环境

```bash
docker tag docker.m.daocloud.io/library/postgres:16-alpine postgres:16-alpine
docker run -d --name tidal-pg -e POSTGRES_PASSWORD=tidal -e POSTGRES_DB=tidal \
  -p 55432:5432 postgres:16-alpine
# pg_isready -U postgres -d tidal => accepting connections
TIDAL_TEST_PG_DSN=postgresql+asyncpg://postgres:tidal@localhost:55432/tidal
```

### 1.2 验证内容与结果

`cd platform && TIDAL_TEST_PG_DSN=... .venv/bin/python -m pytest tests -m integration`：

- `test_service_local_tables_are_writable`：`mcp_servers` / `run_metadata` 真实写入与读回。
- `test_skip_locked_never_hands_out_the_same_entry`：50 个任务、10 个并发消费者，真实
  `FOR UPDATE SKIP LOCKED` 不重复派发、恰好 50 个。
- `test_pg_registry_and_run_metadata_adapters_round_trip`：MCP 凭据/授权/工具版本、runner
  metadata 的真实列映射往返。
- `test_pg__task_repo_roundtrip_and_optimistic_lock`、`idempotency_unique_*`、
  `queue_two_phase_position_depth_requeue`、`skip_locked_concurrent_dequeue_no_duplicates`、
  `audit_chain_and_tamper_detection`、`usage_totals_and_event_sink`、`create_schema_idempotent`
  共 7 个适配器集成用例。

**结果：10 passed。** 首次运行 9 passed / 1 failed，定位到真实缺陷并修复后全绿。

### 1.3 修复的 PG 缺陷：审计链跨时区不可验证

`tidal/audit.py` 的规范内容包含 `entry.ts.isoformat()`。PG `timestamptz` 落库后统一按 UTC
返回，而调用方可能传入其它时区（测试为 `Asia/Shanghai +08:00`）。于是：

```
append 时:  2026-11-20T21:00:00+08:00  -> hash A
读回时:     2026-11-20T13:00:00+00:00  -> recompute hash B != A
verify_chain() == False   # 链在真实 PG 上不可验证
```

修复位于 `platform/tidal/adapters/pg_aux.py`：新增 `_as_utc(ts)`，在 `PgAuditRepo.append()`
计算哈希前把时刻归一化到 UTC（无 tzinfo 视为 UTC）。同一 instants 不同时区现在产生同一哈希；
篡改 payload 后 `verify_chain()` 仍返回 `False`（篡改检测未被削弱）。

### 1.4 Alembic 分支头

验证期间并行工作流新增了 `0003_sovereignty` 与 `0004_leases_keys`，二者都从 `0001_initial`
分支，导致 `alembic upgrade head` 报 *Multiple head revisions*。`tests/integration/
test_pg_integration.py` 的 bootstrap 已改为 `upgrade heads`（应用全部独立分支），并在干净
库上复验通过。**注意**：部署侧若仍执行 `upgrade head` 会失败，需同步为 `heads` 或增加
merge revision（属部署工作流，本报告不代改）。

---

## 2. 真实 Redis

### 2.1 环境

宿主机 6379 已被既有容器 `ai-video-platform-redis` 占用且启用认证，故本验证改用 56379：

```bash
docker run -d --name tidal-redis -p 56379:6379 redis:7-alpine   # 经 daocloud 拉取
TIDAL_TEST_REDIS_URL=redis://localhost:56379/0
```

### 2.2 验证内容与结果

新增 `platform/tests/integration/test_redis_integration.py`（无 URL 时自动 skip），针对
`tidal/adapters/redisx.py` 的 Lua 脚本做真机验证：

1. 双客户端竞争同一锁：仅一个持有；非持有者 renew/release 均失败；释放后可再获取。
2. TTL 过期后原锁自动失效，另一客户端可获取。
3. `RedisFence` 跨客户端严格单调（1,2,3）。
4. `TokenBucket` 状态在 Redis 共享：容量 3、请求 2+2/1、跨客户端耗尽，长空闲后按容量封顶回填。

**结果：4 passed。**

---

## 3. 真实 Kubernetes（尽力而为）

### 3.1 集群选型过程

| 方案 | 结果 | 原因 |
|---|---|---|
| k3d v5.8.3 | **失败** | 需 `ghcr.io/k3d-io/k3d-proxy:5.8.3`、`k3d-tools:5.8.3`；ghcr 直连超时，`docker.m.daocloud.io` 对应路径分别 403/超时；k3s 主镜像本身已成功拉取 |
| kind v0.25.0 | **成功** | `kindest/node:v1.31.0` 经 `docker.m.daocloud.io` 拉取并重打 tag；38s 就绪 |

```bash
kind create cluster --name tidal --image kindest/node:v1.31.0 --wait 180s
kubectl label node --all tidal.io/agent-allowed=true
kubectl create ns tidal-e2e && kubectl -n tidal-e2e create sa tidal-agent
kubectl create priorityclass tidal-agent --value=1000
kind load docker-image tidal-e2e-job:latest tidal-e2e-long:latest
```

### 3.2 e2e 路径与断言

验证脚本 `/tmp/tidal-e2e/run_e2e.py` 直接复用生产渲染器
`services.runner.renders.job.render_task_configmap/render_job`，再通过真实 K8s API 做
server-side apply 与生命周期观测：

| 断言 | 实测 |
|---|---|
| 生产 renderer 对 untrusted 任务注入 `runtimeClassName: gvisor` + sandbox nodeSelector | 通过 |
| `SandboxPreflight.require_capacity("untrusted")` 在无 RuntimeClass 时拒绝 | `gvisor_runtimeclass_missing` |
| trusted_readonly 渲染无 `runtimeClassName`（runc 路径） | 通过 |
| ConfigMap + Job SSA（`application/apply-patch+yaml`, fieldManager=tidal-runner） | 通过 |
| Job 完成（1/1，约 5s），Pod `Succeeded` | 通过 |
| Pod 日志读到挂载的 `task.json` 且输出 `JOB_DONE` | 通过 |
| ConfigMap 中 task id/attempt 正确（attempt=1） | 通过 |
| 重复 SSA 幂等 | 通过 |
| 第二个 Job `Running` 后删除，Job 消失 | 通过 |

**限制与降级说明（必须计入结论）**：

1. **gVisor 不可用**：kind 节点无 gVisor RuntimeClass，故只跑通 runc 路径；untrusted 只验证
   “渲染正确 + preflight fail-closed”，未验证 gVisor 实际隔离与逃逸防护。
2. **镜像摘要引用**：kind 本地导入的镜像只能按 tag 解析；渲染产物保留 `@sha256:` 并做了断言，
   但 apply 前把 Pod 的 `image` 字段改写为本地 tag（仅此一个字段），否则 kubelet 会尝试访问
   不可达的 registry。生产 registry + digest pull 路径未被真实验证。
3. 未安装 Kueue，故 `kueue_enabled` 关闭；Kueue HoldAndDrain/抢占恢复未验证。
4. 单节点 all-in-one 集群，无多节点调度、NetworkPolicy 逃逸、真实 GPU/污点验证。

### 3.3 真实 API 暴露的 runner gateway 缺陷（未修复，超出本次编辑边界）

用生产 `KubernetesGateway` 驱动时连续暴露三个确定性缺陷（`services/runner/gateway.py`，
属并行 E4/E5 工作流，本任务只记录不代改）：

1. **冷启动顺序错误**：`_call()` 的实参 `self._ensure_batch()/._ensure_core()` 在
   `_ensure_client()` 之前求值；首次调用 `get_job/count_nodes/runtimeclass_exists` 直接
   `UpstreamError("kubernetes client is not initialised")`。`launch()` 的第一步是
   `SandboxPreflight`，因此真实冷启动必然失败。
2. **`call_api` 参数失配**：`server_side_apply/get_object` 传 `response_type="object"`，
   而 `kubernetes-asyncio 36.1.0` 只接受 `response_types_map`（`TypeError`）。
3. **SSA 路径错误**：`object_path()` 返回集合路径（`.../configmaps`），K8s 对集合 PATCH
   返回 **405 MethodNotAllowed**；SSA 必须打具名资源 `.../configmaps/<name>`。
4. 环境相关：本机 `https_proxy` 会让 `ApiClient` 尝试代理访问 localhost；清理代理变量后
   才可直连。

以上意味着：**生产 runner 网关尚不能真实驱动集群**，K8s e2e 目前证明的是
“渲染产物 + K8s 语义 + 生命周期”正确，而非 runner 进程端到端可用。

---

## 4. 全量回归与静态检查

| 检查 | 结果 |
|---|---|
| `cd platform && .venv/bin/python -m pytest tests -p no:warnings` | **2418 passed, 14 skipped**（基线 1889，增量来自并行 E2–E5 工作流；无失败） |
| `platform/.venv/bin/ruff check .` | **All checks passed!** |
| 真实集成（`-m integration`，PG+Redis 环境变量齐全） | **14 passed**（10 PG + 4 Redis） |

说明：验证期间有多条并行工作流在同一工作树内写入（新增 E2/E3 迁移与测试）。首次全量运行
曾出现新文件的 2 个顺序相关失败与 1 个 ruff 告警，随后被其负责人修正；最终复跑为上述全绿结果。

---

## 5. 仍缺什么

1. **gVisor / RuntimeClass 真实验证**：需要 GKE Sandbox 或自建 containerd + runsc 节点；
   当前只证明 fail-closed 门禁。
2. **registry + digest 拉取**：需要可达镜像仓（Harbor 或本地 registry）验证 pinned digest。
3. **Kueue / 抢占 / 多节点**：HoldAndDrain、配额借用、恢复 ≥99% 未在真实集群跑。
4. **真实 10k 压测与 p95**：PG 队列语义已真实验证，但没有端到端负载报告。
5. **runner gateway 三处缺陷修复 + 生产装配 e2e**：否则 D7/D8 的“生产可运维”仍缺证据。
6. **NetworkPolicy 逃逸/出口演练、OTel/Loki/Tempo、PG 备份与恢复演练（DR）**。
7. 部署侧 `alembic upgrade head` 需适配多 head（`heads`/merge revision）。

---

## 6. 对 D3/D4/D7/D8 “真实集群 80% 上限”的影响论证

| 维度 | 之前的上限理由 | 本次新增证据 | 是否可解除上限 |
|---|---|---|---|
| **D3 规模与性能** | “PG 真实队列未验、无真实压测” | 真实 PG `SKIP LOCKED` 50 任务/10 并发零重复；真实 Redis Lua 令牌桶/锁/fence | **部分**：队列正确性证据补齐；仍无真实 10k 与 p95，故 **不解除**，但风险等级下降 |
| **D4 安全与隔离** | “gVisor 仅 fail-closed 单测、无真实集群” | 真实 PG 审计链篡改检测（并修复时区缺陷）；真实 K8s 上 untrusted 渲染注入 gvisor + 无 RuntimeClass 时拒绝 | **部分**：审计链由单测提升为真机；gVisor 实际隔离仍未验证，**不解除** |
| **D7 可观测与可运维** | “runner 无真实集群运行、无生命周期证据” | 真实 API 的 render→SSA→Job Complete→ConfigMap→幂等→Running→删除 | **部分**：K8s 生命周期语义已验；但生产 gateway 三缺陷使其无法端到端驱动，且 OTel/DR 缺失，**不解除** |
| **D8 工程质量** | “测试多但真实基础设施证据缺” | 10 PG + 4 Redis 集成、K8s e2e 记录、2418 全绿、ruff 全绿 | **可提升**：真实证据从 0 到 1；但 deploy lint/console 未在本轮复验，评分应保守 |

**总体裁定**：本轮把“真实 PG 队列 / 真实 Redis 原语 / 真实 K8s Job 生命周期”从“未验证”
推进到“可复现证据”，足以让 D3/D7 在证据维度脱离“纯 fake-first”状态，并让 D4 的审计链具备
真机证据。但 **80% 上限不应整体解除**：gVisor 隔离、真实 10k、多节点/Kueue、digest 拉取、
生产 runner 网关端到端均仍缺失。建议下一步优先级：

1. 修复 `services/runner/gateway.py` 的冷启动、`call_api` 签名、SSA 具名路径三缺陷；
2. 用可运行 gVisor 的集群重跑 untrusted 路径与逃逸演练；
3. 接入真实 registry + Kueue + 多节点，产出 10k 真实压测与抢占恢复报告。

完成后，D3/D4/D7 的 80% 上限才具备解除条件。