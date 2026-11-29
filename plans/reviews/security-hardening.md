# 迭代 4 安全加固报告（iter4 A1）

> 目标：闭合 iter3 评审的安全/主权缺口（D4=92、D6=86 → 95+）。
> 范围：真实 KMS、S3 Object Lock WORM、gVisor 逃逸演练、出口网关真实转发 +
> 启动自检 + RPZ/DNS 策略。所有负向测试先行（RED → GREEN）。
> 日期：2026-11-22 ｜ 代码基线：iter4 工作树

---

## 1. 真实 KMS（D4）

### 实现

| 组件 | 内容 |
|---|---|
| `platform/tidal/adapters/kms.py` | `SigningKMS` 接口（`sign/verify/rotate/active_version`） |
| `LocalEnvelopeKMS` | 32B master key 以 **AES-GCM** 封装每个版本的 32B DEK；签名 = HMAC-SHA256(DEK, payload)，签名嵌入版本号 `local:vN:<hex>`；旧版本保留，轮换后旧签名仍可验证 |
| `VaultTransitKMS` | Vault transit（Ed25519）`sign/verify/rotate`，网络失败 fail-closed；key/mount 名经过白名单校验 |
| 状态持久化 | `TIDAL_KMS_STATE_PATH`（0600，原子写）；重启后轮换历史不丢；状态文件被篡改时 `KmsIntegrityError` 拒绝签名 |
| 生产配置 | `TIDAL_KMS_PROVIDER=local|vault`、`TIDAL_KMS_MASTER_KEY_B64`、`TIDAL_KMS_REQUIRE_EXTERNAL=true`（缺料拒启）、Vault addr/token/mount/key |
| 装配 | `services/wiring/enterprise.py::_signer` 默认返回 `KmsAnchorSigner`，替换原 HMAC 标签实现；`TIDAL_MERKLE_SIGNING_SECRET` 仅作确定性开发密钥材料 |

### 证据

- 单测 `platform/tests/unit/kms/`：**23 passed**
  - 篡改 payload / 签名 / 错误 key_ref / 错误 master key → `verify=False`
  - 篡改 wrapped DEK / 状态文件 → `KmsIntegrityError`（fail-closed）
  - 轮换：`v1` 签名在 `v2` 激活后仍可验证；新签名为 `local:v2:*`
  - 重启后状态与旧签名可验证；状态文件权限 0600
  - 工厂：`REQUIRE_EXTERNAL` 缺配置 → `KmsConfigError`；未知 provider 拒绝
- 真实 Vault dev 容器（`hashicorp/vault:1.18`）：
  `TIDAL_TEST_VAULT_ADDR=... TIDAL_TEST_VAULT_TOKEN=root pytest tests/e2e/test_sovereignty_kms_vault.py`
  → **1 passed**：transit 建 key、真实签名、篡改拒绝、轮换后新旧签名均可验证。

---

## 2. S3 Object Lock 真实 WORM（D4/D6）

### 实现

| 组件 | 内容 |
|---|---|
| `S3ObjectLockStore`（`tidal/adapters/s3.py`） | SigV4；建桶时 `x-amz-bucket-object-lock-enabled: true`；写入/读取 `?object-lock` 配置并强制 **COMPLIANCE** 默认保留；`ensure_bucket` 不通过 → `WormViolation` |
| 写入 | `x-amz-object-lock-mode: COMPLIANCE`、`x-amz-object-lock-retain-until-date`、`x-amz-meta-sha256`、`If-None-Match: *`；相同内容幂等，不同内容 → `WormViolation` |
| 读取 | 校验 `x-amz-meta-sha256`，对象被篡改 → `WormViolation` |
| 删除 | 先 HEAD 取 versionId，再 `DELETE ?versionId=...`；2xx 视为 Object Lock 失效并 **fail-closed**，403 → `WormViolation` |
| 双层 | `LayeredWormStore`：PG/Memory 主层 + Object Lock 镜像层；镜像写失败 → 上层失败（锚点不可见）；读取主/镜像不一致 → `WormViolation`；镜像可独立恢复锚点 |
| 装配 | `services/wiring/enterprise.py::_worm_store`；`TIDAL_AUDIT_WORM_S3_ENDPOINT` 开启，bucket/凭证/保留天数可配 |

### 证据

- 单测 `platform/tests/unit/egress/test_object_lock.py`：**17 passed**（COMPLIANCE 头、条件写、删改拒绝、篡改检测、双层、环境工厂）
- 真实 MinIO（`tidal/minio:RELEASE.2025-09-07T16-13-09Z`，端口 19000）+ 真实 PG：
  `TIDAL_TEST_MINIO_URL=http://127.0.0.1:19000 TIDAL_TEST_PG_DSN=... pytest tests/e2e/test_sovereignty_object_lock.py`
  → **3 passed**：
  - 真实桶 COMPLIANCE 配置校验通过
  - 相同写入幂等；不同内容覆盖被拒
  - `delete` 由 Object Lock 返回 `refused deletion`，删除后对象仍可读
  - 双层写入后，仅凭 Object Lock 镜像即可恢复锚点
  - 真实 `PgWormStore` + Object Lock 双层：两层均可读、镜像一致、任一层删除均被拒
- 注：宿主环境设置 `http_proxy` 时内部 S3/Vault 客户端默认 `trust_env=False`，避免内部流量被外部代理劫持。

---

## 3. gVisor 逃逸演练（D4）

### 实现

`scripts/dr/escape_drill.sh`：
- 在 kind 节点确保 runsc + containerd `io.containerd.runsc.v1` + RuntimeClass `gvisor`
- 同一 hardened PodSpec（nonroot 65534、drop ALL、只读根、seccomp RuntimeDefault）分别跑
  `runtimeClassName=gvisor` 与 runc 基线
- 9 个逃逸向量：`/dev/mem`、`/dev/kmsg`、`/proc/kcore`、`core_pattern`、
  `uevent_helper`、CVE-2022-0492 cgroup `release_agent`、debugfs mount、
  yama `ptrace_scope`、docker/containerd socket
- PASS 条件：gVisor Pod `Succeeded`、crictl `runtimeType=io.containerd.runsc.v1`、
  `/proc/version`/dmesg 为 gVisor 伪内核、所有向量 contained
- 报告：`reports/dr/escape-drill.{json,md}`（本次输出到 `/tmp/tidal-dr-evidence`）

### 实测（kind `tidal-load`）

```
gVisor Pod: Succeeded, runtimeType io.containerd.runsc.v1
proc_version: Linux version 4.4.0 ...   dmesg: Starting gVisor...
gVisor vectors: blocked 9, escaped 0
runc baseline: runtimeType io.containerd.runc.v2, escaped 1 (/proc/kcore readable)
Result: PASS
```

同一 PodSpec 下 runc 仍暴露 `/proc/kcore`，而 gVisor 全部阻断，构成运行时隔离差异证据。

---

## 4. 出口网关真实转发 + 启动自检 + RPZ（D6）

### 真实转发

`services/egressgateway/proxy.py`：
- `CONNECT host:port`：策略允许后按 **已解析 IP** 建立透明 TCP/TLS 隧道（避免二次 DNS TOCTOU），双向 relay
- 明文 HTTP：方法/端口/FQDN/SNI/路径/DLP/大小校验后转发，剥离 hop-by-hop 与身份头，响应流式回传
- 身份：`X-Tidal-Uid` / `X-Tidal-Tenant-Id`，或 CONNECT 的 `Proxy-Authorization: Basic uid:tenant:task`
  （runner 把任务身份写入 `HTTP(S)_PROXY` userinfo；控制面服务用 `httpx.Proxy(headers=...)`）；
  缺失 → `407` + 审计拒绝
- 请求走私防护：重复 `Content-Length`、`Transfer-Encoding`、obs-fold、超长头均 400/431
- 审计：`JsonlEgressAuditSink` 哈希链 + fsync，重启续链；尾部被篡改构造即失败
- 装配：FastAPI lifespan 内启动监听；`TIDAL_EGRESS_PROXY_ENABLED=true`（默认）、`TIDAL_EGRESS_PROXY_LISTEN=0.0.0.0:8443`

### 启动自检（默认 ON）

`services/egressgateway/selfcheck.py`，`TIDAL_EGRESS_STARTUP_CHECK=true` 默认在 lifespan 执行，
失败即进程拒绝启动（非 ready）：
- airgap A/B 白名单出现外部 FQDN/SNI → `external_fqdn_not_allowed`
- 外部 DNS 负向探测任一解析成功 → `negative_dns_resolved`
- A/B 开启 internet proxy、关闭任一 deny/audit 标志、非法网关地址/端口 → 拒绝
- airgap C 外部白名单必须只读（GET/HEAD/CONNECT）且开启代理

### RPZ / DNS 策略挂载

- 新模板 `deploy/helm/tidal-agent/templates/coredns-rpz.yaml`（`.Values.dnsRpz.deploy` 开启）：
  CoreDNS Deployment（非 root、只读根、仅 `NET_BIND_SERVICE`）消费
  `tidal-dns-rpz` RPZ ConfigMap（`rpz.db` 显式挂载）+ `blocked.hosts`；
  无公网 forwarder，仅 `/etc/resolv.conf`
- 新模板 `networkpolicy-dns.yaml`：`policyTypes: [Egress]`，仅允许 kube-dns /
  `tidal-dns-rpz` 的 53/UDP+TCP
- 租户 Cilium 生成器：`dns_rpz_namespace` 设置后 DNS 规则改指 RPZ resolver；
  DoT 853 TCP/UDP 显式 `egressDeny`
- runner Job 注入 `HTTP(S)_PROXY` / `NO_PROXY`（默认网关地址）；
  MCP gateway 与 distributor 的 httpx 客户端显式 `proxy=egress_proxy_url`、
  `trust_env=False`

### 证据

- `tests/unit/egress/`：**79 passed**（proxy 22、selfcheck 21、object lock 17、audit 4、
  dns policy 3、RPZ 模板 4、runner 4、service wiring 4）
- Helm `lint` 0 failed；`template --set egressGateway.enabled=true --set dnsRpz.deploy=true`
  渲染出 `tidal-dns-rpz` Deployment/Service、`tidal-agent-dns-only` NetworkPolicy、
  带 proxy 8443 与 startup check 的 egress gateway

---

## 5. 质量门禁

```
platform: 2627 passed, 32 skipped, 0 failed
coverage: TOTAL 92%（新增模块合计 92%；proxy 87%、selfcheck 92%、kms 86%、s3 89%）
ruff: All checks passed!
helm lint: 0 failed; helm template: exit 0
MinIO Object Lock e2e: 2 passed（真实容器）
Vault transit e2e: 1 passed（真实容器）
gVisor escape drill: PASS（9/9 contained）
```

---

## 6. 遗留与边界

1. **KMS 生产接入**：仓库提供 Vault transit 与 local envelope 两条路径；生产部署需注入
   `TIDAL_KMS_VAULT_ADDR/TOKEN` 或 `TIDAL_KMS_MASTER_KEY_B64` + 持久状态卷，并设
   `TIDAL_KMS_REQUIRE_EXTERNAL=true`（缺配置即拒启）。
2. **Helm 默认值**：按 A1 文件边界未改 `values.yaml`；`dnsRpz.deploy` 与
   `egressGateway.enabled` 由 A2/生产 overlay 打开，本迭代已验证开启后的完整渲染。
3. **出口 TLS**：CONNECT 保持端到端 TLS（网关不做 MITM）；如需按路径 DLP，需在
   客户端侧或 mTLS 终止层补齐。
4. **逃逸演练**：runsc 为 ptrace 平台（kind 无 KVM），性能不等价；向量集覆盖主机设备、
   sysctl/cgroup、debugfs 与 socket，不含内核 CVE PoC 编译。
5. **MinIO/Vault 证据**：本次通过本机容器复现；CI 中未默认启动（e2e 由环境变量门控）。