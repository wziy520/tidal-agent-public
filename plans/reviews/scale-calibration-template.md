# TidalAgent 容量校准报告 — 真实 10k（生产执行模板）

> 状态：**模板**（未填写 = 未执行）。仅在 `scripts/production_10k_loadtest.sh
> --execute --confirm-production` 于专用多节点集群完成后填写并归档。
> 禁止用本模板冒充本地执行证据：16 GB 开发机不能承载 10k Job/CNPG。

## 0. 执行摘要

| 项 | 值 |
|---|---|
| 判定 | ☐ PASS ☐ FAIL（任一硬门槛失败即 FAIL） |
| 集群 / context | |
| 集群拓扑（控制面/worker/etcd 磁盘） | |
| 执行时间（UTC） | |
| 执行人 / 复核人 | |
| Report 路径 | `reports/loadtest/loadgen-k8s-real-<run>.json|md` |
| Wrapper 路径 | `reports/loadtest/production-10k-<run>-wrapper.json` |
| 数据来源 | ☐ 真实 10k 集群执行（本模板唯一有效选项） |

**一句话结论**：

---

## 1. 规模与到达

| 指标 | 目标 | 实测 | 判定 |
|---|---|---|---|
| 提交 Job 总数 | 10,000 | | |
| 同时 QUEUED（Kueue suspended/pending 峰值） | ≥ 9,000 | | |
| 同时 RUNNING（配额准入峰值） | ≈ 1,000 | | |
| 丢失 Job | 0 | | |
| 重复执行 | 0 | | |
| 失败 Job（非注入） | 0 | | |
| 提交速率 | ≤ 100 Job/s | | |
| 提交 p50 / p95 / p99 | | | |
| 完成 p50 / p95 / p99 | | | |

## 2. 五问（research/02 §2.8.3，任一否决即 FAIL）

| # | 问题 | 目标 | 实测 | 判定 / 证据 |
|---|---|---|---|---|
| 1 | apiserver 100 Pod/s 的 p99？ | p99 < 1s（门槛按发布评审） | | `apiserver_request_duration_seconds` |
| 2 | Job 状态回写 p95？ | p95 < 5s | | controller-manager / apiserver |
| 3 | BE 压制后 TPOT 劣化？ | < 10% | | vLLM/推理大盘前后对比 |
| 4 | etcd fsync p99？ | < 25ms（NVMe） | | `etcd_disk_wal_fsync_duration_seconds` |
| 5 | Kueue 准入 p99？ | < 120s（含配额排队） | | Workload `Admitted` 时间差 |

## 3. 控制面

| 指标 | 实测 | 备注 |
|---|---|---|
| apiserver 5xx 比例 | | 门槛 < 1% |
| `apiserver_flowcontrol_rejected_requests_total` | | 应为 0 或可解释 |
| etcd DB size / quota | | 门槛 < 60% |
| etcd WAL fsync p99 | | |
| etcd 请求 p99 | | |
| scheduler PodScheduled p95 / p99 | | 门槛 < 10s / < 30s |
| controller-manager 队列积压（Job sync） | | |
| kubelet PLEG/CRI 超时 | | |
| 有效 apiserver flags | | 附 `*-apiserver-pods.json` |
| 有效 etcd flags | | 附 `*-etcd-pods.json` |

## 4. 波次与限速

| Wave | 起始 Job | 数量 | 计划开始偏移 | 实际开始 | 备注 |
|---|---:|---:|---:|---|---|
| 0 | 0 | 1,000 | | | |
| 1 | 1,000 | 1,000 | | | |
| ... | | | | | |

限速：`--submit-rate=100/s`、`--concurrency=100`、`--wave-cleanup never`
（保留 9k pending 队列）。若调整参数，必须重新执行并记录原因。

## 5. 结论与容量校准

- 本集群上限（可安全承载的并发 Job/运行 Pod）：
- 与 1000+600 真实 kind 证据的差异与原因：
- 与线性外推的偏差（写放大、etcd fsync、Kueue 准入）：
- 扩容建议（控制面/etcd/worker/配额/限速）：
- 是否需要调整 `ClusterQueue` 配额或 `--submit-rate`：

## 6. 硬门槛检查

- [ ] 丢失 Job = 0，重复执行 = 0
- [ ] 调度 p95 < 10s
- [ ] 控制面 5xx < 1%
- [ ] etcd DB size < 60% quota，fsync p99 达标
- [ ] Kueue 准入 p99 达标且 pending 峰值 ≥ 9k
- [ ] 五问全部有实测值（非 N/A）
- [ ] 报告 JSON/Markdown、Prometheus 快照、有效 flags 已归档

## 7. 复现命令

```bash
scripts/production_10k_loadtest.sh --execute --confirm-production \
  --kube-context <dedicated-loadtest-context> --allow-prod \
  --jobs 10000 --wave-size 1000 --submit-rate 100 --concurrency 100 \
  --job-duration-s 60 --job-timeout-s 7200 --report-dir reports/loadtest
```

## 8. 诚实边界

- 本报告只能由真实 10k 多节点集群执行生成；CI/本地仅验证计划、波次数学、
  清单渲染与安全护栏（见 `deploy/tests/test_production_10k.py`）。
- 不得把 1000+600 真实 Job 的外推填入“实测”列；外推只能出现在 §5。
- 失败同样归档并阻断发布，不得删除失败记录。