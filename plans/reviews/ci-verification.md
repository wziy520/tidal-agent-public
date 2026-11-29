# 迭代 5 X2：CI 质量门禁验证报告（ci-verification）

> 日期：2026-11-22 ｜ 范围：D8 工程缺口（ruff 版本、gateway 覆盖、console 门禁、CI 实跑）
> 方式：在本机逐步执行 `.github/workflows/ci.yml` 各 job 的等价命令。GitHub Actions
> 云端未在本环境运行（无 `act`），Docker 镜像构建与本报告另行说明。

## 1. 结论

- **ruff 门禁转绿**：CI 由固定 `ruff==0.6.9`（31 errors，含 `UP038`×30 + `E402`×1）升级为
  与本地 venv 一致的 `ruff==0.17.6`；同时清掉根目录 8 个 lint 错误（deploy 3 个文件）并移除
  历史 `--exclude`。X2 收口时点仓库根 `ruff check .` → **All checks passed**（此后 X1
  并行编辑引入 2 个 I001，见 §5.6）。
- **gateway 覆盖达标**：`services/modelgateway` 91%→**96%**、`services/mcpgateway` 89%→**95%**
  （合计 90%→**96%**，门槛 ≥85%）；评审所指 53% 的 `services/runner/gateway.py` 同步由
  **53%→97%**。新增 115 个覆盖测试，未暴露需要改服务代码的真实 bug。
- **console 入门禁**：`build-console` job 增加 `npm ci → npm test → npm run build →
  tsc --noEmit`，失败即阻断（并保留镜像构建）。本机实跑：**33 个文件 / 172 用例全过**
  （398s），build 与 typecheck 均 exit 0。
- **CI 各 step 本地实跑**：ruff / shellcheck / 全量 pytest（**2871 passed, 5 skipped,
  0 failed**）/ gateway 覆盖门禁 / alembic upgrade / helm lint+template / kustomize /
  compose / promtool / loadgen smoke+20k soak / console 全部通过。
- **2 个 deploy 用例失败为并行工作流（D4/D6）未提交改动所致，非 X2 引入**：
  `test_deployment_runtime_contract` 因新 values 注入 `HF_HUB_OFFLINE`（不满足测试的
  `TIDAL_` 前缀契约）；`test_disabled_components_render_nothing` 因 `dnsRpz.deploy`
  默认 true 且 `networkpolicy-dns.yaml` 未看 `networkPolicy.enabled`。证据见 §3.2。

## 2. 变更清单

| 文件 | 变更 |
|---|---|
| `.github/workflows/ci.yml` | ruff 0.6.9→0.17.6；删除 `--exclude`；新增 gateway 覆盖门禁（modelgateway + mcpgateway + `services.runner.gateway`）；build-console 增加 Node 22 + npm ci/test/build/typecheck |
| `platform/pyproject.toml` | dev 依赖 `ruff>=0.6` → `ruff>=0.17.6,<0.18` |
| `deploy/compose/observability/webhook_receiver.py` | 移除未启用规则的 `noqa`（RUF100） |
| `deploy/tests/test_alert_delivery.py` | I001 导入排序；RUF100；`__enter__ -> Self`（PYI034/UP037）；`fromisoformat` 直接接受 `Z`（FURB162） |
| `deploy/tests/test_observability_stack.py` | I001 导入排序 |
| `platform/tests/unit/modelgateway/*`（4 新文件） | 主权启动自检、failover/SSE/退避/超时、JWT claim 边界、audit fail-open 与 virtual-key rpm |
| `platform/tests/unit/mcpgateway/*`（5 新文件） | 审计 fail-closed、PG 仓储适配器、pipeline 限流/SSRF/故障映射、SSRF resolver、限流边界 |
| `platform/tests/unit/runner/test_gateway_ops.py`（新） | K8s gateway CRUD/watch/错误翻译（53%→97%） |

## 3. 逐 step 验证结果

环境：macOS Darwin 24.6.0（x86_64）；Python 3.13.12；ruff 0.17.6；Node v24.13.0 / npm
11.10.0；Helm v3.16.4；kubectl；promtool 2.53.2（复用已拉取的 prometheus 镜像）；
ShellCheck 0.11.0（复用已有镜像）；Docker Compose v5.1.4；PostgreSQL/Redis
使用本机容器（55432/56379，等价 CI service containers）。

### 3.1 lint job

| Step | 命令 | 结果 |
|---|---|---|
| Install ruff | `pip install ruff==0.17.6` | 通过（与 `platform/.venv` 一致） |
| Ruff | `ruff check .` | **All checks passed（0 错）**；旧 0.6.9 下为 31 错 |
| Shell syntax | `bash -n scripts/dr/{lib/common,pg_failover_drill,pg_pitr_drill}.sh` | 3/3 通过 |
| Shellcheck | `shellcheck -S warning ...` | 通过（ShellCheck 0.11.0，复用已有镜像） |

### 3.2 test job

| Step | 命令 | 结果 |
|---|---|---|
| Platform tests | `cd platform && pytest tests -p no:warnings`（真实 PG `55432`/Redis `56379`） | **2871 passed, 5 skipped, 0 failed**（78.41s） |
| Gateway coverage | `coverage run --source=services/modelgateway,services/mcpgateway,services.runner.gateway ... && coverage report --fail-under=85` | **96%**（modelgateway 96% / mcpgateway 95% / runner.gateway 97%），通过 |
| Alembic | `alembic heads` / `alembic upgrade heads`（fresh DB `tidal_x2_ci`） | 单一 head `0010_scheduling_policy`；0001→0010 全部 upgrade 成功 |
| Deploy tests | `pytest deploy/tests -p no:warnings`（`PROMTOOL_BIN` 走 docker shim） | **188 passed, 4 skipped, 2 failed**（25.22s）；2 个失败均来自并行 D4/D6 未提交改动，见下 |

Deploy 失败证据（与 X2 文件无交集）：

1. `test_deployment_runtime_contract` → `AssertionError: HF_HUB_OFFLINE`：并行 D4 在
   `deploy/helm/tidal-agent/values.yaml:377` 给容器注入非 `TIDAL_` 前缀 env。
2. `test_disabled_components_render_nothing` → 仍渲染 `NetworkPolicy`：`dnsRpz.deploy`
   默认 true，`templates/networkpolicy-dns.yaml` 只判断 `dnsRpz`，不判断
   `networkPolicy.enabled`（并行 D6 模板改动）。

### 3.3 helm job

| Step | 结果 |
|---|---|
| `helm lint deploy/helm/tidal-agent` | 0 chart(s) failed |
| `helm template` default | exit 0，89 个文档（D4/D6 新增资源） |
| `helm template -f values-airgap-a.yaml` | exit 0，95 个文档 |
| `kubectl kustomize base + overlays/{dev,staging,prod}` | 5/5 通过 |
| `docker compose config --format json` | 通过 |
| `promtool check rules deploy/prometheus/rules/*.yaml` | 全部通过 |
| `promtool test rules deploy/prometheus/tests/*.yaml` | 2/2 SUCCESS |

### 3.4 build / build-agent-runtime / publish

- 未在本机执行 10 个服务镜像与 agent-runtime/console 镜像的 `docker build`（耗时且 CI 专属）。
- `PYTHONPATH=platform python -c "import services; import services.modelgateway.main;
  import services.mcpgateway.main; import services.runner.gateway"` → **import smoke OK**
  （CI 使用 `pip install -e platform` 达到等价效果）。
- `publish` job 仅 `push main && HARBOR_ENABLED=true` 触发，本地不适用。

### 3.5 build-console（新门禁）

| Step | 命令 | 结果 |
|---|---|---|
| Install | `npm ci` | lockfile 与 package.json 一致（`npm ci --dry-run` → `up to date in 1s`） |
| Tests | `npm test`（vitest run） | **33 files / 172 tests 全过**（398.04s，exit 0） |
| Build | `npm run build`（tsc -b + vite build） | exit 0，`✓ built in 29.10s` |
| Typecheck | `npm run typecheck`（tsc --noEmit） | exit 0 |

### 3.6 loadgen-smoke

| Step | 命令 | 结果 |
|---|---|---|
| Fake-mode 1% | `PYTHONPATH=scripts:platform python -m loadgen.cli --mode fake --scenario 10k-steady --scale 0.01 --seed 11` | 报告 `"result": "PASS"`（exit 0） |
| 20k soak | `pytest deploy/tests/test_loadgen_sim.py -m slow` | **1 passed, 7 deselected**（1.24s） |

### 3.7 security job

`continue-on-error: true` 的 advisory job（pip-audit / Trivy）未在本机执行，不构成阻断门禁。

## 4. 覆盖率前后

| 范围 | 修改前 | 修改后 | 门槛 |
|---|---:|---:|---:|
| `services/modelgateway` | 91%（173 missed） | **96%**（74 missed） | ≥85% |
| `services/mcpgateway` | 89%（236 missed） | **95%**（111 missed） | ≥85% |
| 两者合计 | 90%（409 missed） | **96%**（185 missed） | ≥85% |
| `services/runner/gateway.py` | 53%（87 missed） | **97%**（6 missed） | ≥85%（评审 D8 指标） |
| 三者合计（CI 门禁口径） | — | **96%**（191 missed / 4368 stmts） | ≥85% |

新增覆盖集中在：错误分支与终态映射（408/429/5xx/timeout/exhausted）、SSE 首字节前后
失败与中断、退避/截止时间边界、路由故障转移、订阅 claim 解析失败关闭、审计 fail-closed
与降级、SSRF resolver/URL 解析变体、限流 token bucket 边界、PG 仓储行映射、K8s gateway
CRUD/watch 与 API 错误翻译。

## 5. 限制与遗留

1. **GitHub Actions 云端未运行**：本环境无 `act` 且无法连接 GitHub runner；以上为本地
   等价命令结果。
2. **Docker 镜像构建未本地复跑**（10 服务 + agent-runtime + console 镜像）；CI 的
   build/publish 仍是唯一未本地取证项。
3. **deploy 2 个失败待并行工作流收口**（D4/D6 未提交改动，非 X2 文件）：
   `HF_HUB_OFFLINE` 违反 `TIDAL_` env 契约；`dnsRpz.deploy=true` 时
   `networkpolicy-dns.yaml` 忽略 `networkPolicy.enabled=false`。二者修复前 CI test job
   仍会红。
4. **security advisory job 未跑**；其 `continue-on-error` 不阻断发布。
5. console vitest 耗时 398s（受宿主负载影响但本次全绿）；CI 预算充足。
6. **并行工作区会改变全局 ruff 结果**：X2 验证完成时 `ruff check .` 为 0；随后 X1 的
   未提交编辑在 `platform/services/apiserver/app.py:41-49`（`scim` 排序）与
   `platform/tests/integration/test_git_local_adapter.py:8` 引入 2 个 I001
   （`ruff --fix` 可解）。这些文件属于 X1 边界（本任务明确不动 apiserver），故未代改；
   X1 收口时需重跑 `ruff check .`。X2 自身改动单文件 lint 为 **All checks passed**。

## 6. 复现命令

```bash
# lint（ruff 0.17.6）
platform/.venv/bin/ruff check .
for s in scripts/dr/lib/common.sh scripts/dr/pg_failover_drill.sh scripts/dr/pg_pitr_drill.sh; do bash -n "$s"; done
docker run --rm -v "$PWD:/mnt:ro" -w /mnt docker.1panel.live/koalaman/shellcheck:stable \
  -S warning scripts/dr/lib/common.sh scripts/dr/pg_failover_drill.sh scripts/dr/pg_pitr_drill.sh

# test（fresh DB tidal_x2_ci；alembic upgrade heads 后执行）
cd platform && TIDAL_TEST_PG_DSN=postgresql+asyncpg://postgres:tidal@localhost:55432/tidal_x2_ci \
  TIDAL_TEST_REDIS_URL=redis://localhost:56379/1 NO_PROXY=localhost,127.0.0.1 \
  .venv/bin/python -m pytest tests -p no:warnings -o addopts=""
.venv/bin/python -m coverage run --data-file=/tmp/cov-all-gw \
  --source=services/modelgateway,services/mcpgateway,services.runner.gateway \
  -m pytest tests/unit/modelgateway tests/unit/mcpgateway \
    tests/unit/runner/test_gateway_ops.py tests/unit/runner/test_gateway_config.py -q -p no:warnings
.venv/bin/python -m coverage report --data-file=/tmp/cov-all-gw --fail-under=85

# deploy（promtool 通过已拉取的镜像执行，避免新增容器/下载）
PROMTOOL_BIN=/tmp/x2-promtool.sh python -m pytest deploy/tests -p no:warnings -o addopts=""
helm lint deploy/helm/tidal-agent
helm template tidal-agent deploy/helm/tidal-agent --namespace tidal-system --kube-version 1.30.0 > /dev/null
for o in base overlays/dev overlays/staging overlays/prod; do kubectl kustomize "deploy/kustomize/$o" > /dev/null; done
docker compose -f deploy/compose/docker-compose.yml config --format json > /dev/null

# console
cd console && npm ci --dry-run && npm test && npm run build && npm run typecheck

# loadgen
PYTHONPATH=scripts:platform python -m loadgen.cli --mode fake --scenario 10k-steady --scale 0.01 --seed 11 --report-dir artifacts/loadgen
PYTHONPATH=scripts:platform python -m pytest deploy/tests/test_loadgen_sim.py -m slow -p no:warnings
```