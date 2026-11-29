# P2 远期项完成报告（独立执行）

> 日期：2026-11-24 ｜ 执行：TidalAgent SRE/平台工程师（单 agent 独立完成）
> 依据：`plans/reviews/iteration6-review.md` 剩余远期项、`plans/MATURITY.md`、
> `plans/specs/06-deployment-observability.md`、`07-runbook.md`、`02-runtime-isolation.md`、
> `plans/reviews/scale-verification.md`（1000 Job 真实外推基础）。
>
> **诚实边界（先读）**：本机 16 GB，曾因多 kind 集群 + 10k 尝试过载（load 634）。
> 因此本轮**没有**启动 CNPG operator 重型集群、**没有**运行真实 10k Pod/Job。
> 下表严格区分「本地已验证」与「生产集群待执行」，不把计划/脚本执行冒充为真实集群证据。

## 0. 状态总览

| P2 项 | 本地已验证（本轮真实执行） | 生产集群待执行（脚本/清单已就绪） | 结论 |
|---|---|---|---|
| 1. Harbor 扫描 + cosign 准入 webhook | 服务代码、60 个单测（fake AdmissionReview/Harbor MockTransport/fake cosign）、Helm/Kustomize 渲染、schema 拒绝非法值 | 安装 cert-manager issuer + Harbor robot secret + cosign 公钥；真实 Harbor/镜像验签；在线 deny/allow 冒烟；回滚演练 | **代码/清单完成**；生产门禁待执行 |
| 2. CNPG operator 级 failover/PITR | Cluster/Pooler/Backup 清单渲染、3 副本同步复制参数、`--plan`/`--dry-run`、PITR recovery manifest 生成、8 个清单/脚本测试 | 安装 operator 0.23.2、`--execute --confirm-production` 真 failover + PITR + Pooler 写回；预算 RTO≤30m/RPO≤5m | **脚本/清单完成**；operator 演练待生产执行 |
| 3. 真实 10k 压测 | 波次/限速/护栏纯逻辑单测、10k 生产脚本 `--plan`/`--self-test`、kubeadm 控制面调优清单、Kueue 队列清单、容量模板 | 专用 ≥50 节点集群执行 10k（9k pending + ~1k running）、五问采集、容量校准报告归档 | **脚本/配置完成**；真实 10k 待生产执行 |

## 1. 镜像扫描准入 webhook

### 1.1 交付物

| 文件 | 说明 |
|---|---|
| `platform/services/admissionwebhook/{models,policy,scan,signature,config,service,app,metrics,main}.py` | 独立 AdmissionReview 服务；fail-closed；TLS 8443 |
| `platform/tests/unit/admissionwebhook/test_{models,policy,scan,signature,config,service_app}.py` | 60 个单测 |
| `deploy/helm/tidal-agent/templates/admission-webhook.yaml` | Deployment/Service/PDB/ServiceMonitor/NetworkPolicy/Certificate/ValidatingWebhookConfiguration |
| `deploy/helm/tidal-agent/values.yaml` + `values.schema.json` | `admissionWebhook.*`（默认关闭，显式开启） |
| `deploy/kustomize/addons/admissionwebhook/` | 等价 kustomize addon（cert-manager 注入 caBundle，cosign 默认必填） |
| `deploy/docker/Dockerfile` | 新增 `admission-webhook` target |
| `plans/specs/07-runbook.md` §12.1 | 安装、验证、回滚 |

### 1.2 行为契约（本地已验证）

- 覆盖 Pod/Deployment/ReplicaSet/ReplicationController/StatefulSet/DaemonSet/Job/CronJob，
  检查 `containers`、`initContainers`、`ephemeralContainers`。
- 默认要求：registry 白名单（支持 `*.corp.internal`）、digest 固定、Harbor scan
  `Success` 且 critical/high=0；可选 cosign key-mode（`--insecure-ignore-tlog`）验签。
- 任一 Harbor 超时/404/畸形 JSON、cosign 非零退出、镜像引用不可解析 → `allowed=false`
  （HTTP 200 AdmissionReview，永不 500）；`failurePolicy=Fail`。
- 豁免命名空间（kube-system/kube-public/kube-node-lease/cnpg-system/cert-manager）
  与 DELETE 等非 CREATE/UPDATE 操作不检查。
- 阈值与 MCP Harbor 连接器共用 `ScanAdmissionPolicy`，两个入口不会漂移。

### 1.3 本地执行证据

```bash
cd platform && .venv/bin/python -m pytest tests/unit/admissionwebhook -p no:warnings
# 60 passed（fake AdmissionReview、httpx MockTransport、fake cosign binary）

HELM_BIN=/tmp/helm-dl/darwin-amd64/helm \
PYTHONPATH=platform:scripts platform/.venv/bin/python -m pytest \
  deploy/tests/test_admission_webhook_manifests.py -p no:warnings
# 8 passed：默认不渲染；开启后 Deployment/TLS/Certificate/PDB/Webhook 规则；
# 渲染 env 回灌 AdmissionWebhookSettings.from_env；existingSecret 缺 caBundle 失败
kubectl kustomize deploy/kustomize/addons/admissionwebhook >/dev/null
```

### 1.4 生产待执行清单

- [ ] 创建 `tidal-harbor-robot`（`authorization`）与 `tidal-cosign-pub`（`cosign.pub`）Secret。
- [ ] 确认 cert-manager `tidal-ca` Issuer 可用；`helm --set admissionWebhook.enabled=true`。
- [ ] 用真实 Harbor 扫描报告验证：tag-only、未扫描、critical>0、未签名镜像 100% 拒绝。
- [ ] 验证签名镜像/干净镜像可正常创建 Pod；观察 `tidal_admission_reviews_total`。
- [ ] 演练 failurePolicy=Ignore 回滚与恢复。

## 2. CNPG operator 级 failover / PITR

### 2.1 交付物

| 文件 | 说明 |
|---|---|
| `deploy/helm/tidal-agent/templates/pg-cluster.yaml` | 3 实例、`remote_apply`、min/maxSyncReplicas=1、failoverDelay/switchoverDelay、anti-affinity、initdb checksums、WAL 参数 |
| `deploy/kustomize/addons/cnpg/{cluster,pooler,scheduled-backup}.yaml` | 等价生产清单（3 副本 + pgBouncer Pooler 2 实例 + 日/月备份） |
| `deploy/kustomize/addons/cnpg/operator-values.yaml` | operator 独立 Helm release 值（2 副本、PodMonitor、反亲和） |
| `deploy/kustomize/addons/cnpg/examples/pitr-recovery-cluster.yaml` | PITR 恢复示例 |
| `scripts/dr/cnpg_operator_drill.sh` | `--plan/--dry-run` 本地；`--execute --confirm-production` 生产 failover+PITR |
| `deploy/tests/test_cnpg_operator.py` | 8 个渲染/计划/护栏测试 |
| `plans/specs/07-runbook.md` §12.2 | operator 安装、演练、判定、清理 |

### 2.2 本地已验证

```bash
HELM_BIN=... PYTHONPATH=platform:scripts platform/.venv/bin/python -m pytest \
  deploy/tests/test_cnpg_operator.py -p no:warnings     # 8 passed
kubectl kustomize deploy/kustomize/addons/cnpg >/dev/null  # OK
scripts/dr/cnpg_operator_drill.sh --plan --report-dir /tmp/cnpg-plan
# plan JSON: 8 phases（preflight/writer/kill/operator-failover/pooler/rpo/pitr-backup/pitr-recovery）
# 生成 PITR recovery Cluster manifest；plan 模式用 fake kubectl 证明零集群调用
```

**未在本地做**：3 实例 CNPG、operator fencing、真实 kill primary、真实 PITR。
本机不满足资源/持久化条件，且 operator 集群会与其余测试争抢内存。

### 2.3 生产待执行清单

- [ ] `helm upgrade --install cnpg cnpg/cloudnative-pg -n cnpg-system --version 0.23.2 -f ...`
- [ ] `kubectl apply -k deploy/kustomize/addons/cnpg`；等待 `Cluster/tidal-pg` Ready。
- [ ] 校验 `pg_stat_replication.sync_state=sync`、Pooler `instancesStatus`、ScheduledBackup。
- [ ] `cnpg_operator_drill.sh --execute --confirm-production --allow-prod --mode all`：
      RTO≤1800s、RPO≤300s、旧 Pod UID 重建、Pooler 写回、PITR 前哨行 1/0。
- [ ] 归档 `reports/dr/cnpg-operator-drill-*.json|md`；失败开缺陷并阻断发布。

## 3. 真实 10k 生产压测

### 3.1 交付物

| 文件 | 说明 |
|---|---|
| `scripts/loadgen/production.py` | 波次规划、token-bucket 限速、本地/生产安全护栏、报告元数据 |
| `scripts/loadgen/cli.py` / `k8s_real.py` | `--production/--confirm-production/--min-nodes/--force/--submit-rate/--wave-pause-s/--wave-cleanup`；Kueue 模式保留 9k pending |
| `scripts/loadgen/scenarios/10k-prod-real.yaml` | 10k 队列 + ~1k 运行的生产场景 |
| `scripts/production_10k_loadtest.sh` | `--plan/--dry-run/--self-test/--execute`，预检 nodes/Kueue/残留 Job、有效 flags 快照、wrapper 证据 |
| `deploy/kustomize/loadtest/kubeadm-config-10k.yaml` | 3 控制面 + ≥50 worker 的 etcd/apiserver/controller-manager/scheduler/kubelet 调优 |
| `deploy/kustomize/loadtest/loadtest-queues.yaml` | 专用 ResourceFlavor/CQ/LQ：50 CPU/48Gi/1200 pods ≈1k running |
| `plans/reviews/scale-calibration-template.md` | 容量校准报告模板（五问 + 硬门槛 + 诚实边界） |
| `deploy/tests/test_production_10k.py` | 22 个波次/护栏/计划/配置/模板/CLI 测试 |
| `plans/specs/07-runbook.md` §12.3 | 生产执行步骤与证据归档 |

### 3.2 本地已验证

```bash
# 10k 波次：10 × 1000，100/s → 偏移 0,10,...,90；预计提交 100s
# 护栏：≥5000 Job 无 --production → 在读取 kubeconfig 前退出 2；
#       production 无 --confirm-production / prod context 无 --allow-prod → 退出 2
HELM_BIN=... PYTHONPATH=platform:scripts platform/.venv/bin/python -m pytest \
  deploy/tests/test_production_10k.py -p no:warnings     # 20 passed
scripts/production_10k_loadtest.sh --self-test            # SELFTEST OK waves=10
scripts/production_10k_loadtest.sh --plan --report-dir /tmp/10k-plan
# plan 模式使用 fake kubectl（exit 99）仍成功，证明零集群访问
```

### 3.3 生产待执行清单

- [ ] 准备 3 控制面（NVMe etcd）+ ≥50 专用 worker，按 `kubeadm-config-10k.yaml` 调优。
- [ ] 安装 Kueue，apply `loadtest-queues.yaml`，节点打 `tidal.io/loadtest=true` 标签。
- [ ] `production_10k_loadtest.sh --execute --confirm-production --allow-prod --apply-queues`。
- [ ] 确认 10k 提交、pending 峰值 ≥9k、running ≈1k、0 丢失/重复、控制面 5xx<1%。
- [ ] 采集五问与 Prometheus 快照，填写 `plans/reviews/scale-calibration-template.md`。
- [ ] 归档 `reports/loadtest/`；外推只写 §5，不得填入实测列。

## 4. 测试与渲染结果

| 套件 | 结果 |
|---|---|
| 全量 platform | **3314 passed, 41 skipped**（基线 3254 + 60 新单测，0 failed）。最终复跑为 **3313 passed, 42 skipped**：额外 1 项是 `test_merkle` 的负载敏感墙钟基准（host load 10.4 > 阈值）自动 skip，非代码回归，仍 0 failed |
| deploy 全量 | **227 passed, 8 skipped**（基线 189 + 38 新增） |
| 新增 P2 定向 | admission 60 + manifests 8 + CNPG 8 + 10k 22 = 98 |
| ruff | `platform/services tests`、`scripts`、新增 deploy 测试全绿 |
| Helm | `helm lint` 通过；默认渲染不含 webhook；开启后渲染 Certificate/ValidatingWebhookConfiguration |
| Kustomize | `base/overlays/prod`、`addons/cnpg`、`addons/admissionwebhook` 均可渲染 |
| bash | 两个新脚本 `bash -n` 通过；plan/self-test 本地执行通过 |

## 5. 未完成 / 风险

1. **CNPG operator failover/PITR 未真实演练**（资源约束）；脚本 execute 路径为生产设计，
   本地只验证了计划、清单与护栏。首次生产执行前建议先在预发小集群跑 `--mode failover`。
2. **真实 10k 未执行**；D3 分数不因此上调。容量结论仍以 1000+600 真实 Job 为下界。
3. webhook 未接真实 Harbor/cosign；单元测试覆盖失败路径，但生产需验证网络/凭证/TLS
   与 apiserver 超时（`timeoutSeconds=10`）。
4. 10k 集群的 etcd/apiserver 调优是参数清单，需按实际供应商（kubeadm/EKS 等）落地；
   EKS 等托管控制面可能不允许修改部分 flags，需在报告中标注。