# 第八章　数据主权架构、超大型企业层级多租户与 MCP 全量集成

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：调研稿
> 对齐文档：`plans/specs/00-architecture-brief.md` v1.0（D-003/D-005/D-017）、
> `plans/specs/01a-domain-contract.md` §13（凭据与分发）、
> `plans/research/04-agent-isolation-multitenancy.md`（隔离、凭据、审计、供应链）。
> 适用对象：数十万员工的制造巨头（集团→BU→事业部→部门→科室→员工，多工厂、多产品线）
> 与数万研发人员的技术巨头。硬约束：**研发数据域内、不上公有云、不出自建机房、不调用外部模型 API**。
> 文中标注「推算」的为本文基于公开参数的计算；标注「设计」的为本文给出的工程建议，尚待 Spec 固化。

---

## 0. 结论速览

1. **数据主权 = 管辖 + 控制面 + 供应链 + 审计，四件事同时域内闭环。** 仅把数据放在自建机房不够：
   模型权重、依赖包、遥测、密钥、审计锚点、运维通道任何一条出域，主权即出现缺口。数据驻留（residency）
   是物理位置，本地化（localization）是监管强制，主权（sovereignty）是「哪国法律管辖」——三者不能互相替代[2]。
2. **egress 必须五层默认拒绝**：路由层无默认路由、K8s 层 Cilium 默认拒绝、网关层 FQDN/SNI 白名单、
   DNS 层内部根域、应用层端点白名单。任何一层单独存在都不够；FQDN 策略还有 TOCTOU 问题，必须由
   出口网关做二次校验（§1.2）。
3. **「禁外部模型 API」要写成启动期硬校验，而不是运维约定。** model-gateway 的 endpoint 必须匹配
   `*.corp.internal` 白名单，否则进程拒绝启动；推理框架设 `HF_HUB_OFFLINE=1`，权重只从域内 registry
   以 digest 拉取并验签；容量不足时排队，不允许溢出到外部 API（§1.3）。
4. **气隙分三档，按数据级别选档**：A 档物理气隙（涉密/出口管制）、B 档逻辑隔离（研发域基线）、
   C 档受限互联（仅公开资料只读代理）。导入走「签名清单 + 双向哈希 + 双人复核 + 单向二极管」流水线，
   模型与镜像蓝绿切换、可回滚（§1.4）。
5. **30 万员工不能建 30 万个 namespace。** 按每人 8 个对象估算，仅 etcd 就要承载 240 万对象，
   Capsule/HNC 的 namespace 创建 webhook 也会成为关键路径瓶颈。正确做法是**两层租户**：
   治理租户（BU/事业部，约 10²）用 Capsule/Tenant 管配额与策略；执行命名空间（部门/科室，控制在
   5,000 以内）用 namespace pool 管隔离；员工是身份与配额主体，不必然是 namespace（§2.1–2.3）。
6. **跨 BU 强隔离靠「七道边界」**：节点池、网络策略、出口网关、KMS 密钥、对象存储桶、模型网关配额、
   可选独立集群。仅靠 namespace 标签不构成强隔离（§2.4）。
7. **ABAC 要卡四个决策点**：提交准入、调度放置、工具/凭据使用、数据读取。只做 API 层鉴权会被
   「合法工具 + 过宽凭据」绕过；只做网关层会被下游数据层越权绕过。策略即代码、签名 bundle、
   决策日志入审计链、默认拒绝、硬拒绝不可被普通策略覆盖（§3）。
8. **MCP 全量集成按 60 个系统族估算**，约 105–120 个 adapter 实例（含多工厂/多事业部多实例），
   自研工作量约 2,800–3,600 人日；P0 9 个、P1 22 个、P2 15 个、P3 14 个，分五波 12–18 个月落地（§4）。
9. **审计留存 180 天是法律底线，不是目标。** 《网络安全法》要求网络日志留存不少于六个月[9]；
   等保 2.0 三级进一步要求审计记录不可删除/修改/覆盖[14]。设计上做「180 天热 + 1 年温 + 3 年冷」，
   哈希链 + 每日 Merkle 锚定 + WORM 对象锁，任何一条篡改可在一次校验内定位。
10. **最关键的三条增强**：① 租户模型从「员工级 namespace」重构为「组织层级治理租户 + 执行命名空间池」；
    ② 引入 OPA/ABAC 策略服务并覆盖四个 PEP，出口管制与密级作为不可覆盖的硬拒绝；
    ③ 气隙供应链 + 域内模型 + 本地遥测的完整闭环（Harbor 离线、内部 PyPI/npm、cosign 离线验签、KMS/HSM）。

---

## 1. 数据主权架构控制

### 1.1 概念澄清：驻留不等于主权

企业常把「服务器在本地」当成数据主权，这是不完整的。三组概念必须分开：

| 概念 | 回答的问题 | 典型手段 | 对 TidalAgent 的含义 |
|---|---|---|---|
| 数据驻留 Residency | 数据物理存在哪里 | 自建机房、区域选择 | 机房在境内只是起点 |
| 数据本地化 Localization | 法律是否强制数据留在境内 | 数据出境评估、标准合同 | 研发数据可能构成「重要数据」，出境需评估[11] |
| 数据主权 Sovereignty | 哪国法律对数据有管辖权 | 控制权、供应链、人员访问 | 外资云的区域机房仍可能受外国法律长臂管辖[2] |

对制造/研发巨头，主权缺口通常不在数据库，而在六条「侧信道」：模型 API、依赖包下载、遥测与崩溃上报、
License 联网校验、运维远程通道、跨境协作与人员访问。本节的每一项控制都对应其中一条。

「域内」在本文定义为：企业自建机房内的**研发域网络区（Z2）**，与办公网（Z1）、涉密域（Z3）、
生产 OT 网（Z4）、公网（Z0）之间由防火墙/网关显式隔离；域内可以访问内部服务，但**没有到公网的默认路由**。

### 1.2 egress 默认拒绝：五层防线

单靠 Kubernetes NetworkPolicy 不够，因为：CNI 未覆盖的 Pod 默认全通；FQDN 策略依赖 DNS 应答，
存在解析后 IP 复用的 TOCTOU；应用层仍可把数据编码进合法请求。因此要叠五层（设计）：

| 层 | 控制 | 失败模式 | 验收 |
|---|---|---|---|
| L1 路由/防火墙 | 研发域 VRF 无 0/0 默认路由；仅放行白名单 CIDR | 配置漂移、双网卡 | 每月路由表基线比对 |
| L2 K8s 网络 | CiliumClusterwideNetworkPolicy 默认拒绝 egress/ingress；deny 元数据 169.254.0.0/16；deny 跨 BU | 未被策略选中的 Pod 全通[18] | 逃逸演练 100% 阻断 |
| L3 出口网关 | 唯一出域路径；FQDN/SNI 白名单、方法/路径、速率、DLP、审计 | 直连 IP、DNS 隧道 | 网关外 egress 连接数为 0 |
| L4 DNS | 内部根域；RPZ 阻断外部解析；禁 DoH/DoT 外发；只允许内部 resolver | 应用内置 DoH | 外部域名解析成功率 0 |
| L5 应用 | model-gateway 端点白名单；MCP host 白名单；git remote 白名单；SSRF 防护 | 配置错误、开源库回连 | 启动自检 + 运行时探针 |

Cilium 的默认拒绝有两个容易踩的语义：**ClusterwideNetworkPolicy 必须至少有一条 `egress` 或
`egressDeny` 规则才会生效，空规则集不会自动拒绝**[18]；**deny 规则优先于 allow**，所以不能写
「egressDeny all + egress allow DNS」——那样会连 DNS 一起封掉。正确写法是只列 egress allowlist，
未列出的出站由策略隐含拒绝，再对元数据网段单独 deny：

```yaml
apiVersion: cilium.io/v2
kind: CiliumClusterwideNetworkPolicy
metadata:
  name: tidal-agent-egress
spec:
  endpointSelector:
    matchLabels:
      tidal.io/managed-by: tidal
  egress:
  - toEndpoints:
    - matchLabels:
        k8s:io.kubernetes.pod.namespace: kube-system
        k8s-app: kube-dns
    toPorts:
    - ports: [{port: "53", protocol: UDP}, {port: "53", protocol: TCP}]
  - toEndpoints:
    - matchLabels:
        k8s:io.kubernetes.pod.namespace: tidal-system
        app: model-gateway
    toPorts:
    - ports: [{port: "8443", protocol: TCP}]
  - toEndpoints:
    - matchLabels:
        k8s:io.kubernetes.pod.namespace: tidal-system
        app: mcp-gateway
    toPorts:
    - ports: [{port: "8443", protocol: TCP}]
  - toCIDRSet:
    - cidr: 10.20.30.0/24
      except:
      - 169.254.0.0/16
    toPorts:
    - ports: [{port: "9000", protocol: TCP}]
  egressDeny:
  - toCIDRSet:
    - cidr: 169.254.0.0/16         # 显式封禁元数据/链路本地
  ingressDeny:
  - fromEntities: ["all"]          # Agent Pod 不需要任何人访问
```

必须显式封禁的地址：`169.254.169.254`（云元数据/链路本地）、集群 Service CIDR 中除白名单外的全部、
kubelet 10250、etcd 2379、Docker/containerd socket 路径。FQDN 白名单只作为 L3 网关的输入，
不作为 K8s 层唯一依据。

出口网关应记录：源租户/任务、目标 FQDN、解析 IP、SNI、方法、请求字节、响应字节、DLP 命中、
决策（allow/deny）与策略版本。这些日志本身是审计证据，必须进本地 WORM 存储，不能只留在网关本地盘。

### 1.3 自托管模型：权重域内、禁外部 API

模型是研发数据主权中最容易被忽视的一环：一次 `from_pretrained("meta-llama/...")` 就可能触发
境外下载与遥测。控制要点（设计）：

1. **权重来源**：只允许内部 Harbor 的 OCI artifact 或内部模型 registry；每个权重有 `model_manifest`
   （SHA-256、参数量、量化方式、训练数据声明、许可证、eval 报告、签名）。运行时只认 digest，不认 tag。
2. **离线环境变量**：推理与 Agent 镜像统一注入 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、
   `DO_NOT_TRACK=1`、`ANONYMIZED_TELEMETRY=False`；启动脚本检查这些变量，缺失即失败。
3. **端点白名单**：model-gateway 的 `endpoints[].base_url` 必须是 `*.corp.internal`；Pydantic 校验器
   在启动时拒绝任何外部域名，配置中心写入时同样拒绝。这样即使有人改了 ConfigMap，进程也起不来。
4. **禁止 fallback 到外部**：容量不足时返回 429/排队，不路由到公有云；model-gateway 的出站
   NetworkPolicy 只允许内部推理 Pod。
5. **模型隔离**：L4 任务的推理端点独立部署，不与 L2/L3 共用；L4 的 prompt/response 不写入共享缓存。
6. **不训练、不微调租户数据**：除非有单独的数据使用授权与审计；默认关闭任何在线学习。

```python
class ModelEndpoint(BaseModel):
    name: str
    base_url: AnyHttpUrl
    models: list[str]
    weight: float = 1.0

    @field_validator("base_url")
    @classmethod
    def must_be_internal(cls, v: AnyHttpUrl) -> AnyHttpUrl:
        host = (v.host or "").lower()
        if not host.endswith(".corp.internal"):
            raise ValueError(f"external model endpoint forbidden: {host}")
        return v
```

启动自检还应做一次「负向测试」：尝试解析 `api.openai.com`、`huggingface.co`、`pypi.org`，
必须全部失败；任一成功即拒绝 ready。这把「禁外部 API」从制度变成了可验证的运行时不变量。

### 1.4 气隙部署：三种模式与导入流水线

气隙不是一个二元开关，而是按数据级别分档（设计）：

| 模式 | 网络形态 | 适用 | 允许的出站 | 代价 |
|---|---|---|---|---|
| A 物理气隙 | 无任何 WAN 连接；单向导入 | L4 涉密、出口管制项目、核心工艺 | 无 | 更新慢、运维重 |
| B 逻辑隔离 | 研发域内网；无公网默认路由；仅域内服务 | L3 机密（研发基线） | 域内 Git/制品/模型/对象存储 | 中 |
| C 受限互联 | 域内 + 只读公网代理（白名单、内容清洗） | L1 公开资料检索 | 只读 HTTP 代理 | 低，但必须 DLP |

TidalAgent 的默认部署是 **B 档**；涉密 BU 或出口管制项目用 **A 档独立集群**；C 档只对 L1 开放，
且代理返回内容要剥离脚本、外链、追踪像素。

导入流水线（A 档，设计）：
1. **DMZ 暂存区**接收供应商/上游的离线包（加密移动介质、一次性写入光盘或数据二极管）。
2. **恶意软件扫描**（ClamAV 多引擎）、**SBOM 生成与 diff**、**许可证扫描**。
3. **签名验证**：cosign 离线公钥验签；校验 `manifest.sha256` 中每个 tar 的哈希；任一不符即拒绝。
4. **双人复核（4-eyes）**：安全 + 平台各一人签字，记录工单号。
5. **单向二极管**传输到 clean zone；不允许反向连接、不允许携带可执行脚本的「自动安装」。
6. **入库**：内部 Harbor/Nexus/模型 registry 以 digest 固化；生成内部 SBOM 与准入证明。
7. **蓝绿部署**：新模型/镜像先在 Green 跑健康检查（推理精度、tokenizer 行为、延迟、OOM），
   通过后切内部代理；失败自动回退 Blue。
8. **留痕**：导入清单、签名、审批、扫描报告、切换记录全部进审计链。

气隙运营节奏（设计）：月度补丁窗口、季度模型更新、紧急 CVE 例外通道（双人 + 24h 内补审）。
气隙环境的时间源要用内部 NTP/GPS，否则审计时间戳不可信；离线 License 要预置到期日，
避免「证书过期导致整域停机」。

### 1.5 本地遥测、日志与审计

**遥测不出域**是主权的一部分，但常被忽略。控制要点：

- OpenTelemetry Collector 以 DaemonSet 部署，exporter 只指向域内 OTLP；**移除所有 SaaS exporter**。
- Prometheus/Thanos、Loki、Tempo、Grafana 全部自建；Grafana 不装会回连外部更新检查的插件。
- 推理框架、Agent 框架、License 组件的 phone-home 域名在 DNS RPZ 与防火墙双重阻断；
  上线前用抓包验证「零外部连接」。
- LLM 调用日志按数据级别加密：prompt 全文用 KMS 信封加密，L1/L2 保留 30 天、L3 180 天、
  L4 按合规（可达 3 年）；PII 在写入前脱敏，而不是查询时。
- 审计日志独立于业务日志：append-only 表 + 哈希链 + 每日 Merkle root + 内部时间戳服务；
  root 写入启用 Object Lock 的 WORM 桶。只上链不锚定，攻击者可以重算整条链。
- **审计审计者**：谁查询/导出了审计日志，本身也要记审计；审计员只读、不可删改。

留存设计（设计）：

| 层 | 介质 | 期限 | 用途 |
|---|---|---|---|
| 热 | PostgreSQL 分区 + 本地 SSD | 180 天 | 日常查询、等保测评 |
| 温 | 本地对象存储（加密） | 1 年 | 事件复盘 |
| 冷 | WORM/Object Lock 合规模式 | 3 年（涉密按法规） | 取证、监管 |

180 天来自《网络安全法》的六个月底线[9]；等保 2.0 三级还要求审计记录防止未授权删除、修改、覆盖[14]，
所以「有日志」不等于合规，必须能证明未被篡改。

### 1.6 域内供应链：镜像、依赖、构建

供应链是数据主权与代码主权的交汇点。目标：**运行时零公网拉取**。

| 环节 | 控制 | 工具/实现 | 验收 |
|---|---|---|---|
| 容器镜像 | 唯一入口 Harbor；按 BU 分 project；push 即扫描；digest 固定 | Harbor + Trivy/Grype | 非 Harbor 镜像 admission 拒绝 |
| 上游镜像 | DMZ 只读 proxy cache，或离线复制；不在运行时直连 Docker Hub | Harbor proxy cache[8] | 运行时外网 registry 连接为 0 |
| Python | 内部 PyPI（devpi/Nexus）；上游仅 DMZ 同步；72h 冷却；hash 锁定 | pip `--require-hashes` | 无 lockfile 的构建失败 |
| npm | 内部 Verdaccio；`npm ci`；气隙设 `ignore-scripts=true` | Verdaccio | 运行时 `npm install` 失败 |
| Maven/Go | 内部 Nexus/Athens；校验和 | Nexus/Athens | 校验和不符即拒绝 |
| 签名 | cosign **密钥模式**（气隙无法访问 Fulcio/Rekor）[7]；离线公钥预置 | cosign + Kyverno verifyImages | 未签名镜像 100% 拒绝 |
| 证明 | SLSA provenance、SBOM（Syft）归档；SBOM diff 门禁 | Syft/in-toto | 新增依赖需人工签字 |
| 构建 | 内部 BuildKit；禁 docker.sock；可复现构建 | BuildKit | Agent Pod 内 `docker build` 失败 |

注意两个细节：Harbor 截至 2026 年初仍不原生生成 SBOM（需外部 Syft 补位）[24]；keyless 签名在气隙
不可用，必须用企业密钥或镜像 Sigstore 信任根，否则准入验签会失败[7]。

### 1.7 密钥域内 KMS

- **源头**：Vault/OpenBao 集群部署在域内，HSM（PKCS#11）自动解封； Shamir 3/5 作为灾备。
- **信封加密**：每 BU 一个 KEK，每凭据/对象一个 DEK；DEK 用 KEK 包裹；明文只在 vault 进程内存中出现。
- **密钥驻留**：不使用任何云 KMS、外部 HSM、外部密钥托管；密钥备份加密后留在域内，双人双控。
- **轮换**：KEK 年度轮换、DEK 90 天、第三方 API key 90 天强制轮换；泄露即吊销全部 lease。
- **国密合规**：等保三级/密评场景使用 SM2/SM3/SM4 与国密 TLS；密评要求与等保测评同步开展[12]。
- **注入**：CSI Driver 挂载或 projected token，**禁止环境变量**（会出现在 `/proc/<pid>/environ`、
  崩溃 dump、子进程继承中）；Agent 沙箱内不落长期密钥。
- **审计**：每次 decrypt/lease 签发记录 requester、path、TTL、用途；异常地点/时间即告警。

### 1.8 数据分级与跨域流动管控

采用四级分类，并与国家标准的三级框架对齐（设计）：

| 级别 | 定义 | 示例 | 允许区域 | egress | 加密 | 保留 | 审批 |
|---|---|---|---|---|---|---|---|
| L1 公开 | 已公开或可公开 | 宣传材料、开源代码 | 任意 | 公网白名单 | 传输 TLS | 30 天 | 无 |
| L2 内部 | 内部一般数据 | 内部文档、非敏感代码 | Z1/Z2 | 仅域内 | 静态加密 | 90 天 | 无 |
| L3 机密 | 研发/业务机密 | 产品代码、BOM、工艺参数、客户数据 | Z2 | 仅域内服务 | 信封加密 | 180 天 | 数据 owner |
| L4 涉密/核心 | 核心算法、受控技术、密钥材料 | 核心工艺、出口管制技术 | Z3 独立池 | 无 | HSM + 国密 | 按法规（可达 3 年） | 双人 + 安全 |

与国家标准的映射：**核心数据 → L4；重要数据 → L3 及以上；一般数据 → L1/L2**；
个人信息中敏感类别至少 L3[10]。注意「重要数据」不是企业自封，要按行业目录与识别指南判定；
一旦认定，跨境传输必须走安全评估[11]。

跨域流动矩阵（设计，默认拒绝）：

| 源 → 汇 | Z0 公网 | Z1 办公 | Z2 研发 | Z3 涉密 | Z4 生产 OT |
|---|---|---|---|---|---|
| Z0 | — | 仅代理 | 禁止 | 禁止 | 禁止 |
| Z1 | 允许 | — | 上传经网关 + DLP；L3 需审批 | 禁止 | 禁止 |
| Z2 | 仅发布审批后的 L1 | 仅聚合报表，禁原始 L3/L4 | — | 审批 + 单向二极管 | 仅签名发布物 |
| Z3 | 禁止 | 禁止 | 禁止（仅脱敏降级） | — | 禁止 |
| Z4 | 禁止 | 禁止 | 仅聚合遥测 | 禁止 | — |

跨域复制/共享要走「数据共享协议」对象：申请方、数据 owner、用途、级别、期限、接收人、
审批链、水印/脱敏方式；到期自动失效并通知。所有跨域复制记录源/汇哈希，进审计链。
「降级」必须做内容清洗与人工复核，不能只改标签。

### 1.9 出口管制与实体清单合规

对制造与研发巨头，出口管制是数据主权之外的第二条硬约束：**受控技术的访问本身可能构成「视同出口」
（deemed export）**——把受控技术透露给无授权的非本国人员，等同于出口[15]。

控制设计：
- ABAC 增加属性：`subject.nationality`、`subject.residency`、`subject.export_license_ids`、
  `resource.export_controlled`、`resource.eccn`、`resource.itar`、`resource.destination_countries`。
- **硬拒绝**：受控项目 + 无有效许可证 + 人员国籍/常驻地在限制清单 → 拒绝，且不可被 BU 管理员覆盖；
  记录不可变审计，触发合规复核。
- **远程访问**：2026 年 BIS 的 AI Remote Access Rule / RASA 讨论把「远程访问受控技术」纳入管控[16]；
  平台应把「从境外 IP/设备访问受控项目」作为独立信号，默认拒绝或要求 step-up 审批。
- **技术控制计划（TCP）**：每个受控项目一份，列明授权人员、访问方式、物理/逻辑边界、培训、
  审计与事件响应；平台把 TCP 转成策略 bundle。
- **实体清单筛查**：供应商、模型来源、云/软件供应商、外部分发接收方都要筛查；命中即阻断采购/分发。
  中国侧还需关注《出口管制法》《技术进出口管理条例》与不可靠实体清单。
- **人员与法务边界**：国籍/常驻属性属于敏感个人信息，采集范围、法律依据、保留期必须由法务与 HR 确认；
  工程侧只做「按策略执行 + 最小化存储」，不做超范围画像。

### 1.10 合规映射与审计证据

| 要求 | 机制 | 证据 |
|---|---|---|
| 网络安全法：日志 ≥6 个月[9] | 180 天热存储 + WORM 冷备 | 留存策略、抽样校验 |
| 等保 2.0 三级：审计防篡改[14] | 哈希链 + Merkle 锚定 + append-only | 校验 API 报告、锚点签名 |
| 密评（等保三级以上）[12] | SM2/SM3/SM4、国密 TLS、HSM | 密评报告、密钥清单 |
| 数据安全法：分类分级[10] | L1–L4 标签、重要数据目录 | 分类清单、评审记录 |
| 数据出境[11] | 出境评估/标准合同/认证三路径 | 评估报告、合同备案 |
| PIPL：最小化/删除权 | 字段白名单、按 subject 删除、哈希链删除标记 | DPIA、删除工单 |
| 出口管制 | 属性策略、硬拒绝、TCP | 访问日志、许可证台账 |
| ISO 27001/SOC 2 | 策略即代码、变更审计、访问复核 | 策略版本、季度复核 |

哈希链与「被遗忘权」的冲突用「删除 payload、保留哈希与删除标记」解决；锚点记录该区间发生合规删除，
链仍可验证但内容不可恢复。这是审计设计里必须提前想清楚的点，事后补录几乎不可能。

---

## 2. 超大型企业层级多租户模型

### 2.1 规模悖论：员工数 ≠ namespace 数

架构简报的 D-005 假设「Namespace per tenant（员工级，`tidal-u-<uid>`）」在 10,000 员工规模成立。
但制造巨头的员工规模可能是 30 万–90 万，平台注册用户 5 万–15 万，夜间并发任务 1 万。若仍按员工建
namespace（推算）：

- 10 万用户 × 8 个对象（Namespace、Quota、LimitRange、2–3 个 NetworkPolicy、SA、RoleBinding）
  ≈ 80 万对象；etcd 数据库与 watch cache 压力显著，Capsule/HNC 的 namespace 创建 webhook 进入
  每次入职的关键路径。
- 每个 namespace 至少一条 NetworkPolicy + 一个 RoleBinding，策略收敛与排障成本随数量线性上升。
- 真正需要「强隔离」的是**执行中的不可信代码**，不是「每个员工的配置对象」。隔离应由 Pod 级
  RuntimeClass + 每任务 SA + 每任务网络策略承担，而不是靠 namespace 数量堆出来。

结论（设计）：**把「组织治理」与「执行隔离」拆成两层**。治理层按 BU/事业部建租户（10² 量级），
执行层按部门/科室建 namespace（控制在 5,000 以内），员工是身份、配额与计费主体，不必然是 namespace。
只有 L4 涉密人员或需要独立配额/独立节点池的少数用户，才分配 `tidal-u-<uid>` 专属 namespace。

### 2.2 两层租户模型

| 层 | 对象 | 数量级 | 承载 | 关键机制 |
|---|---|---|---|---|
| 治理租户 | BU / 事业部 | 30–200 | 配额上限、计费、策略、跨部门共享 | Capsule Tenant、Kueue ClusterQueue、ABAC 域 |
| 执行命名空间 | 部门 / 科室 / 团队 | 1,000–5,000 | Pod 隔离、网络策略、ResourceQuota | namespace pool、Cilium、gVisor |
| 身份与配额主体 | 员工 / 项目成员 | 10⁴–10⁵ | 提交权、用户配额、公平调度、凭据 | OIDC/SCIM、PG 配额树、DRF |
| 任务沙箱 | 单次 Agent 任务 | 10⁴ 并发 | 不可信代码执行 | Job + 每任务 SA + RuntimeClass |

组织层级建议不超过五级（集团→BU→事业部→部门→科室），再往下用「项目/产品线」横向标签表达。
层级过深会让策略继承、配额汇总、排障都变复杂；矩阵组织用 `project` 维度而不是再加一层 org。

### 2.3 命名、标签与配额继承

命名约定（设计）：

```
tidal-bu-<bu_code>            # 治理租户锚点 namespace（可选，放共享对象）
tidal-div-<div_code>          # 事业部级（仅需要独立配额时）
tidal-dept-<dept_code>        # 部门级执行 namespace（默认粒度）
tidal-team-<team_code>        # 科室/团队（活跃用户 ≥20 时独立）
tidal-u-<uid>                 # 仅 L4/专属配额用户
```

统一标签，供 Cilium/Kyverno/计费/审计选择：

```yaml
labels:
  tidal.io/managed-by: tidal
  tidal.io/org-path: group/bu-auto/div-power/dept-battery/sec-cell
  tidal.io/bu: bu-auto
  tidal.io/division: div-power
  tidal.io/department: dept-battery
  tidal.io/cost-center: cc-3102
  tidal.io/data-domain: battery-rd
  tidal.io/clearance: L3
  tidal.io/export-control: "false"
  pod-security.kubernetes.io/enforce: restricted
```

**配额继承**不要依赖 Kubernetes 原生 ResourceQuota（它不继承），而用三层：
1. **平台配额树（权威）**：PG 表 `org_unit(id, parent_id, quota_cpu_hours, quota_tokens, max_concurrent, weight)`，
   按组织路径汇总；用户配额挂在 `membership` 上。调度器在入队前做用户级 DRF，超限排队。
2. **Kueue（准入）**：每 BU 一个 `ClusterQueue`，同 `cohort` 允许借调；每团队 namespace 一个 `LocalQueue`。
   窗口开关仍用 `stopPolicy: HoldAndDrain`，与现有设计一致。
3. **Capsule（K8s 安全网）**：每 BU 一个 `Tenant`，`resourceQuotas.scope=Tenant` 把配额聚合到租户级，
   避免「每个 namespace 各有一份上限」导致总量翻倍；`namespaceOptions.quota` 限制租户可建 ns 数；
   `TenantResource` 用 `namespaceSelector` 向子 namespace 复制 LimitRange[5]。

```yaml
apiVersion: capsule.clastix.io/v1beta2
kind: Tenant
metadata:
  name: bu-auto
spec:
  owners:
  - kind: User
    name: bu-auto-admin
  namespaceOptions:
    quota: 40
  resourceQuotas:
    scope: Tenant          # 关键：跨 namespace 汇总，而非每 ns 独立
    items:
    - hard:
        requests.cpu: "8000"
        requests.memory: 16Ti
        pods: "4000"
```

注意 Capsule 文档已提示 `resourceQuotas` 未来会被 Rules Quota 取代，设计上应把「配额计算」放在平台侧，
Capsule 只做 K8s 层兜底，避免绑定某个 CRD 的生命周期[5]。

### 2.4 跨 BU 强隔离：七道边界

| 边界 | 做法 | 防的是什么 |
|---|---|---|
| 节点池 | L3/L4 任务调度到带 taint 的 BU 专属池；`nodeSelector` 由 runner 强制 | 内核侧信道、邻居干扰、GPU/CPU 混部越权 |
| 网络 | Cilium 按 `tidal.io/bu` 拒绝跨 BU 东西向；仅允许共享 gateway | 横向扫描、跨 BU 数据面读取 |
| 出口 | 每 BU 独立 egress gateway/策略；L4 无出口 | 数据外带、跨域回连 |
| 密钥 | 每 BU 独立 KEK；跨 BU 不共享 DEK | 密文互换、密钥泄露扩散 |
| 存储 | 每 BU 独立 bucket/prefix + STS 临时凭据 | 前缀穿越、桶级列举 |
| 模型 | model-gateway 按 BU 配额与端点；L4 独立推理池 | prompt 串租户、缓存污染 |
| 集群 | 涉密 BU 独立集群（A 档气隙） | 控制面/内核级逃逸、合规边界 |

「强隔离」的判定标准不是配置存在，而是**逃逸演练**：从 BU-A 的 Pod 尝试访问 BU-B 的 Service、
S3 前缀、模型端点、Vault path，必须全部失败并留痕。每季度演练一次。

### 2.5 按 BU 的配额、计费与结算

- **计量维度**：CPU·h（`max(request, usage)`）、token（input/output 分开）、存储 GB·月、egress GB、
  MCP 调用次数、模型 GPU·h（若未来启用）。计量在网关/runner 侧做，**不接受 Agent 自报**。
- **showback（P0/P1）**：按 BU/事业部/部门/项目/任务类型出日报、周报、月报；预算阈值 50%/80%/100% 告警。
- **chargeback（P2）**：内部转移价、月度结算单、争议复核；复用现有 `SettlementRecord` 状态机
  （pending→confirmed→settled/disputed）。跨 BU 共享资源的成本按「谁发起谁承担 + 固定分摊规则」，
  避免政治扯皮。
- **配额交易**：P2 可做「潮汐积分」——低谷执行/可延迟任务获积分，兑换优先级或配额；与架构简报的
  峰谷激励一致，但前提是计量可信。
- **预算硬闸**：BU 月度预算耗尽后，非紧急任务排队而非拒绝；紧急任务需 BU 管理员 break-glass，
  记录审计并计入下月。

### 2.6 产品线/项目 clearance 与矩阵组织

制造巨头的研发人员通常同时属于「行政组织」和多个「产品线/项目」。授权模型（设计）：

```
Membership(uid, home_org, title, employment_type, valid_from/to)
ProjectGrant(uid, project_id, role, data_levels, need_to_know, sponsor, expires_at)
Clearance(uid, level, scope, basis, reviewed_at, expires_at)
```

有效权限 = **组织角色（RBAC）∩ 项目授权（ABAC）∩ 密级 ≥ 数据级别 ∩ 需要知道**，且：
- 主页 BU 只授予本 BU 数据；访问其他 BU 的项目数据必须有对方 BU 的 `ProjectGrant`（双签）。
- 项目角色分 `viewer / contributor / reviewer / owner`；`owner` 可转授但不可转授高于自己的密级。
- `need_to_know=true` 的项目，即使密级够，也必须有显式 grant；默认不给。
- 授权有期限，季度复核；离职/调岗自动失效；长期未使用（90 天）降权提醒。
- 委派链（delegation chain）记录「谁把权限给了谁、范围、到期」，子 Agent 的权限不得超过父级。

这套模型直接映射到 ABAC 的 `subject.projects`、`subject.clearance`、`resource.project`、
`resource.data_level`，避免把项目授权硬编码进 RBAC 角色（那会导致角色爆炸）。

### 2.7 租户生命周期：入职/调岗/离职自动化

以 HR/IdP 为权威源，通过 SCIM 2.0 同步（RFC 7643/7644），平台侧做 saga（设计）：

| 事件 | 动作 | SLA | 关键控制 |
|---|---|---|---|
| 入职 | 建身份 → 同步组织/职级 → 建 membership → 分配基础配额 → 按角色给默认 project grant → 通知 | 1 个工作日 | 最小权限；默认无 L3/L4 |
| 调岗 | 更新 org-path → 重算配额 → 撤销不再需要的 project grant → 保留产物并标记归属 → 通知新旧主管 | 4 小时 | 旧权限即时失效；跨 BU 需双签 |
| 离职 | 禁用账号 → 撤销 session/JIT token/凭据 → 取消运行任务（checkpoint）→ PVC 快照保留 90 天 → 删除/匿名化 → 审计 | 1 小时内禁权；90 天清理 | owner 重分配；防「幽灵账号」 |
| 长期休假 | 暂停提交与凭据使用，保留数据 | 即时 | 可 break-glass 恢复 |
| 返聘 | 新身份，不自动恢复旧权限 | 1 个工作日 | 重新审批 |
| 孤儿账号 | 每日与 HR 对账；无有效雇佣关系 → 隔离区 | 24 小时 | 告警 + 人工复核 |

离职是最容易出事的环节：JIT token 的 TTL 要 ≤ 任务时长，离职事件要能**主动吊销未过期 token**
（token 版本号/黑名单），否则「已离职但 token 还有 20 分钟」就是窗口。PVC 快照保留是为了交接，
不是保留访问权；快照要重新授权才能挂载。

### 2.8 选型对比：HNC / Capsule / vCluster / 自研

| 维度 | HNC | Capsule | vCluster | 自研层级控制器 |
|---|---|---|---|---|
| 状态 | **2025-04-17 已归档**[13] | CNCF Sandbox，活跃 | 商业/开源活跃 | 自建 |
| 隔离强度 | 弱（共享控制面） | 弱–中（共享控制面） | 中–强（独立 API server/etcd） | 取决于实现 |
| 配额继承 | 层级传播（v1.1） | Tenant 级聚合 + Rules Quota | 每虚拟集群独立 | 完全可控 |
| 规模 | 10³–10⁴ ns 有压力 | 10²–10³ 租户合适 | 10¹–10³ 团队 | 10³–10⁵ 身份 |
| 成本 | 低 | 低 | 每租户控制面 1 vCPU/2GiB×3 副本[4] | 开发+运维 |
| 适用 | 不推荐新项目 | BU/事业部治理 | 需要 CRD/cluster-admin 的团队 | 组织/配额/生命周期 |

结论（设计）：**不采用 HNC**（已归档，且不解决隔离）；**Capsule 用于 BU/事业部治理租户**（配额聚合、
自服务、策略继承），但只覆盖 10² 量级；**vCluster 仅给需要安装 Operator/CRD 的 Top 50–200 团队**，
成本计入团队配额；**自研 tenant-service** 负责组织树、员工身份、配额树、生命周期与跨系统对账。
三者组合，而不是二选一。Kueue 负责资源准入，Capsule 负责 K8s 对象治理，tenant-service 负责业务语义。

---

## 3. ABAC 策略引擎

### 3.1 为什么 RBAC 不够

现有 RBAC 只有 `employee / tenant-admin / platform-admin / auditor` 四个角色。在超大型企业里，
「员工」这个角色无法回答：哪个 BU 的哪个项目、什么密级、是否受出口管制、能否使用某个 MCP 工具、
能否把产物分发到某个 Git host。把这些都塞进角色会导致角色爆炸（BU×项目×密级×工具），
且无法表达「同一人在 A 项目是 reviewer、在 B 项目只是 viewer」。

RBAC 保留为**粗粒度门禁**（能不能进平台、能不能管理租户），ABAC 负责**细粒度、属性化、可解释**的
决策。二者是交集关系，不是替代关系。

### 3.2 属性字典

| 类别 | 属性 | 示例 | 来源 | 敏感性 |
|---|---|---|---|---|
| 主体 | `uid` | u10086 | IdP | 中 |
| 主体 | `org_path` | group/bu-auto/div-power/dept-battery | HR/SCIM | 中 |
| 主体 | `bu` / `division` / `department` | bu-auto / div-power / dept-battery | HR | 中 |
| 主体 | `roles` | employee, reviewer, tenant-admin | 平台 | 低 |
| 主体 | `clearance` | L1–L4 | 安全部门审批 | 高 |
| 主体 | `projects[]` | p-battery-2027, p-ctb | PMO/项目系统 | 中 |
| 主体 | `need_to_know[]` | 项目级布尔 | 项目 owner | 高 |
| 主体 | `nationality` / `residency` | CN / CN-SH | HR（法务确认） | 高 |
| 主体 | `export_license_ids[]` | ECCN 许可 | 合规系统 | 高 |
| 主体 | `employment_type` | 正式/外包/实习 | HR | 中 |
| 资源 | `data_level` | L1–L4 | 数据目录/标签 | 高 |
| 资源 | `owner_bu` | bu-auto | 资源注册 | 中 |
| 资源 | `project` | p-battery-2027 | 资源注册 | 中 |
| 资源 | `export_controlled` / `eccn` | true / 3A001 | 合规 | 高 |
| 资源 | `zone` | Z1–Z4 | 基础设施 | 中 |
| 资源 | `residency` | CN | 数据目录 | 中 |
| 动作 | `operation` | task.submit / tool.call / data.read / credential.use | 网关 | 低 |
| 动作 | `task_type` | code_dev / code_eval / review / doc / data | 平台 | 低 |
| 动作 | `tool` | gitlab.mr.read / plm.bom.read | MCP registry | 低 |
| 动作 | `write` | true/false | 工具 schema | 低 |
| 上下文 | `window_open` / `headroom` | true / 0.42 | watchdog | 低 |
| 上下文 | `risk_score` | 0–100 | 行为分析 | 中 |
| 上下文 | `ip_zone` / `device_posture` | Z2 / managed | 网络/EDR | 中 |
| 上下文 | `template_id` / `trust_level` | tpl-code-dev / untrusted | 平台 | 低 |

属性要**最小化采集**：国籍/常驻等敏感属性只在受控项目授权时采集，明确法律依据与保留期；
不在控制台展示给无关人员；不进入 LLM prompt。

### 3.3 决策模型与不变量

策略默认拒绝，允许需要同时满足：

```
allow = rbac_allow
      ∧ abac_allow
      ∧ (subject.clearance >= resource.data_level)
      ∧ (resource.project ∈ subject.projects ∨ resource.owner_bu == subject.bu)
      ∧ purpose_allowed(subject, resource, action)
      ∧ (¬resource.export_controlled ∨ export_license_valid)
      ∧ (¬resource.need_to_know ∨ need_to_know_granted)
      ∧ (¬resource.zone_restricted ∨ subject.zone == resource.zone)
```

不变量（测试必须覆盖）：
1. **硬拒绝不可覆盖**：出口管制、L4 跨域、离职账号、制裁名单命中，任何 BU 管理员/平台管理员
   都不能用普通策略放行；只能走 break-glass（双人 + 时限 + 全量审计）。
2. **子权限不超过父权限**：Agent/委派链的有效权限 = 各跳的交集；子 Agent 不能放大父级 scope。
3. **密级不可降**：资源标签只能由数据 owner + 安全部门提升/降低；降低需重新评审与审计。
4. **拒绝也要审计**：deny 事件记录策略 ID、输入哈希、原因；拒绝日志是最有价值的安全信号。
5. **策略版本可追溯**：每次决策记录 bundle 版本/commit；可按版本回放。
6. **持续鉴权**：长任务每 N 分钟（默认 15）重新评估；权限撤销要在下一个决策点生效，
   不能等任务结束。

### 3.4 四个策略执行点（PEP）

| PEP | 位置 | 决策 | 失败行为 |
|---|---|---|---|
| PEP-1 提交准入 | apiserver `POST /tasks` | 能否提交该 task_type、data_level、分发目标 | 403 + 原因；不创建任务 |
| PEP-2 调度放置 | scheduler/runner | 节点池、RuntimeClass、egress profile、模型端点 | 不满足则排队/拒绝，不降级到低安全池 |
| PEP-3 工具与凭据 | mcp-gateway | 能否调用该 tool、用哪个凭据、参数约束 | 拒绝调用；凭据不注入 |
| PEP-4 数据读取 | 数据网关/对象存储/SQL 代理 | 行过滤、列掩码、前缀、导出 | 返回空/掩码；记录拒绝 |

只在 PEP-1 做鉴权是常见错误：任务提交时合规，运行时通过 MCP 工具读到不该读的数据。
只在 PEP-3 做也不够：工具本身可能返回过量数据，PEP-4 必须做结果级裁剪。

### 3.5 OPA 架构与策略即代码

选型：**OPA 作为 PDP**，K8s 准入用 Gatekeeper 或 Kyverno（现有 04 报告倾向 Kyverno 做镜像验签），
应用层用 OPA Go SDK/侧车。理由：Rego 表达力强、CNCF 毕业、可嵌入、决策日志成熟；Gatekeeper 只覆盖
K8s admission，不能覆盖 MCP/数据层。

部署（设计）：
- `tidal-policy` Git 仓库：`policy/*.rego`、`data/org.json`（组织树）、`data/projects.json`、
  `data/tools.json`；CI 跑 `opa fmt`、`opa test`、覆盖率、决策表快照。
- **Bundle 签名**：CI 用 cosign 签 bundle；OPA 启动时验签；bundle 版本固定，按 BU 灰度。
- **数据分发**：OPAL 把组织/项目/工具授权变更实时推送到各 PDP；仅靠 30s 轮询会让撤销变成「最终一致」，
  对受控项目太慢[6]。
- **决策日志**：批量写入本地 Kafka/文件，再入审计链；字段含 `decision_id`、`policy_version`、
  `input_hash`（不存原始敏感属性）、`result`、`obligations`。
- **影子模式**：新策略先 `audit` 两周，统计 would-deny，再 `enforce`；按 BU 灰度、可一键回滚。
- **性能**：侧车 OPA 热路径 p99 < 5ms；决策缓存 30s，但撤销事件主动失效；批量评估（一个任务多个工具）
  用 `data` 预取，避免 N 次 round-trip。

Rego 示意（OPA 1.x 语法）：

```rego
package tidal.authz

default allow := false

allow if {
  input.action.operation == "task.submit"
  input.subject.clearance >= input.resource.data_level
  project_ok
  not export_blocked
  not zone_blocked
  not subject_disabled
}

project_ok if {
  input.resource.project in input.subject.projects
}

project_ok if {
  input.resource.owner_bu == input.subject.bu
  not input.resource.need_to_know
}

export_blocked if {
  input.resource.export_controlled
  not input.subject.export_license_valid
}

zone_blocked if {
  input.resource.zone == "Z3"
  input.subject.zone != "Z3"
}

subject_disabled if {
  input.subject.status != "active"
}

obligations := {"mask_columns": input.resource.mask_columns} if {
  input.resource.data_level == "L3"
  input.action.operation == "data.read"
}
```

### 3.6 与现有 RBAC 叠加

- RBAC 角色继续存在，但只回答「平台能力」：`employee` 可提交、`tenant-admin` 可管理本 BU 配额、
  `platform-admin` 可运维、`auditor` 只读全量。
- ABAC 回答「数据/工具/项目」：即使 `tenant-admin`，也不能读别的 BU 的 L4 数据；即使 `platform-admin`，
  也不能绕过出口管制硬拒绝（除非 break-glass）。
- 有效决策 = `rbac_allow AND abac_allow`；任一方 deny 即 deny。不要把 ABAC 写成「RBAC 的补充允许」，
  否则会出现「RBAC 拒绝但 ABAC 放行」的越权。
- 控制台提供「为什么我能/不能」的解释：返回命中的策略 ID、属性、缺失的 grant；不暴露他人敏感属性。

### 3.7 策略治理与审计

- **双签发布**：安全团队 + 业务 BU 管理员 review；涉及出口管制/密级的策略需法务会签。
- **策略测试**：每个策略有正/反用例；CI 跑决策表；合并前必须全绿。
- **漂移检测**：每日对比「实际决策分布」与「策略预期」；异常 allow（如非工作时间大量 L4 读取）告警。
- **季度复核**：项目 grant、clearance、例外（exception）逐条复核；过期自动失效。
- **例外管理**：例外必须有 owner、理由、到期日、补偿控制；到期自动收回；例外本身进审计。
- **break-glass**：双人审批、时限 ≤4 小时、只开必要 scope、全程录屏/审计、事后 24h 内复核。

---

## 4. MCP 全量集成分析

### 4.1 为什么全部要自建 adapter

在「不上云、不出机房」的前提下，MCP 集成与公有云生态是两套逻辑：

1. **官方/云 MCP Server 不可达**：Atlassian Cloud、Salesforce、GitHub 等官方 MCP 依赖 SaaS 端点；
   气隙/逻辑隔离环境没有出站，无法直连。
2. **本地版 API 碎片化**：PLM/ERP/MES 的本地部署版本差异大（Teamcenter 多版本、SAP EHP、
   MES 厂商私有 API），没有统一 MCP；同一系统在不同 BU 可能是不同版本/实例。
3. **认证异构**：OAuth2/OIDC 之外，还有 SAML、Kerberos、X.509、SAP 证书、OPC-UA、数据库账号、
   静态 PAT；统一到 MCP 需要 adapter 做协议与身份转换。
4. **数据敏感级高**：PLM/ERP/MES 的结果必须在 adapter 侧做字段级脱敏、行数限制、结果裁剪，
   不能把原始数据丢给模型再指望模型「不说出去」。
5. **工具投毒与 rug pull**：MCP 生态的工具描述本身是攻击面[23]；必须私有 registry + `tool_uid`
   哈希钉住 + 签名 + 人工审核，不能信任公开 registry。
6. **审计与限流**：每次工具调用要记录谁、何时、用什么凭据、参数哈希、结果码；公开网关不满足
   等保/审计留存要求。

因此定位是：**协议参考公开 MCP，运行时只信企业私有目录与自建 adapter**。

### 4.2 系统全景与总量估算

在既有 41 连接器目录（`specs/08-mcp-connector-catalog.md`）基础上，制造/研发场景扩展到 **60 个系统族**，
新增 PLM、CAD/CAE、试验数据、IP、MES、QMS、SPC、SCM、WMS、APS、EAM、追溯/IIoT、CAPP、财务、
采购、法务、合规等。估算（推算）：

| 项 | 数量 | 说明 |
|---|---|---|
| 系统族 | 60 | 按「能力契约」计，不按厂商实例 |
| adapter 代码库 | 60 | 每族一个，配置化多实例 |
| adapter 部署实例 | 105–120 | Git 20+、PLM 4、MES 10、ERP 3、QMS 4、SCM 3、HR 2、OA 3、数据平台 3、监控 3、IM 3 等 |
| 简单只读 adapter | 5–8 人日/个 | REST + token + 分页/裁剪 |
| 中等 adapter | 10–20 人日/个 | OAuth2/RFC8693、字段脱敏、多实例 |
| 复杂 adapter（PLM/ERP/MES） | 30–60 人日/个 | SOAP/OData/RFC、版本差异、license、强一致 |
| 总工作量 | 2,800–3,600 人日 | 8–10 人团队 12–18 个月 |

### 4.3 研发与工程系统（A 类，22 个）

角色代码：BE 后端、FE 前端、ML 算法、QA 测试、SEC 安全、ARCH 架构、MOB 移动、TL 技术负责人、
DE 数据工程、SRE、DBA、UIUX、PM 产品、PMO、HR、FIN 财务、LEGAL 法务、SALE 销售、MKT 市场、
CS 客服、PROC 采购、ADMIN 行政、IA 内审、EXEC 高管、DA 数据分析、MFG 制造、QE 质量、SCM 供应链、
PE 工艺、EE 设备。

| ID | 系统 | 协议 | 认证 | 级别 | 自建 adapter 要点 | 角色 | 优先级 |
|---|---|---|---|---|---|---|---|
| A01 | PLM 主系统（Teamcenter/Windchill） | REST/SOAP/OData + 文件库 | OAuth2/SAML + 服务账号 | L3/L4 | 只读 BOM/ECO/文档元数据；禁下载原生 CAD；项目级授权；分页 ≤200；缓存 5min | PE/QE/MFG/ARCH/TL | P1 |
| A02 | PLM 事业部实例（3DEXPERIENCE/自研） | REST/SOAP | OAuth2 + mTLS | L4 | 多实例注册；版本适配层；字段掩码；禁跨 BU 查询 | PE/ARCH | P2 |
| A03 | CAD/PDM（NX/CATIA/SolidWorks） | 私有 API/COM | License + mTLS | L4 | 仅元数据/缩略图；不导出几何；不直连 license server | PE/UIUX | P3 |
| A04 | CAE 仿真（Ansys/Abaqus/COMSOL） | REST/CLI | mTLS + 作业账号 | L4 | 只读作业状态/日志尾部；结果文件不出域；禁改求解器配置 | PE/ML | P3 |
| A05 | 需求/ALM（DOORS NG/Polarion） | OSLC/REST | OAuth2 | L3 | 只读需求/追溯矩阵；项目白名单；导出限 500 条 | PM/ARCH/QA/TL | P1 |
| A06 | 测试管理（Polarion/TestRail/自研） | REST | OAuth2/PAT | L3 | 只读用例/执行结果；缺陷链接；测试数据脱敏 | QA/QAL/TL | P1 |
| A07 | 试验/台架数据（LIMS/HDF5） | REST/SQL/文件 | mTLS | L3/L4 | 只读元数据与统计；原始波形不下发；按试验 ID 授权 | PE/QE/ML | P3 |
| A08 | 知识产权/专利 | REST | OAuth2 | L3 | 只读专利/组合/法律状态；禁批量导出；水印 | LEGAL/ARCH/PM | P1 |
| A09 | 标准/规范库 | REST/文件 | SSO | L2 | 只读检索；版本固定；下载审计；禁外链 | PE/QE/ARCH | P3 |
| A10 | 统一 GitLab | REST/GraphQL | OAuth2 | L3 | 只读默认；建 MR 需 L2；项目/目标分支白名单；禁 push 主干 | BE/FE/ML/QA/SEC/ARCH/MOB/TL/DE | P0 |
| A11 | 部门 Git（Gitea/GitLab/裸 Git） | REST | OAuth2/PAT | L3 | 多 host 注册表；按 `(uid,host)` 独立凭据；仅 clone + MR | BE/FE/MOB/ARCH | P0 |
| A12 | 代码搜索（Sourcegraph/Zoekt） | GraphQL/REST | Token | L3 | 索引范围按仓库白名单；查询限时限量；结果去密钥/私有分支 | BE/FE/ARCH/SEC | P1 |
| A13 | Jenkins | REST + CSRF crumb | PAT | L3 | 只读 job/build/日志；日志尾部 ≤500 行；禁 trigger/改配置；凭据掩码 | BE/FE/QA/TL/SRE | P0 |
| A14 | GitLab CI / Argo Workflows | REST | OAuth2/服务令牌 | L3 | 只读 pipeline/job/artifact 元数据；重跑/取消 L2；禁读 secret | BE/FE/QA/TL/SRE | P0 |
| A15 | Harbor | REST/OCI | Robot 账号 | L2 | 只读 project/repo/scan；禁 delete/改 tag；robot 按项目隔离 | BE/ML/SEC/MOB/SRE | P1 |
| A16 | Nexus/Artifactory | REST | Token | L2 | 只读元数据/可用版本；上传仅沙箱临时仓；防 SSRF | BE/ML/SEC | P1 |
| A17 | SAST/SCA/密钥扫描 | REST | Token/服务令牌 | L3 | 只读结果；密钥只留指纹与位置；按项目授权 | SEC/BE | P1 |
| A18 | APM/崩溃（Sentry/Bugly） | REST | Token | L3 | 只读 issue/堆栈；符号表按版本；PII 脱敏 | MOB/BE | P1 |
| A19 | 模型注册（MLflow） | REST | Token | L3 | 只读模型版本/指标/签名；禁下载大权重；按项目 | ML/DE | P1 |
| A20 | 实验跟踪（MLflow/W&B 自建） | REST | Token | L3 | 只读 run/指标/参数；禁导出原始数据；分页 | ML/DE | P2 |
| A21 | 标注平台 | REST | Token | L3 | 只读任务/进度；原始样本不下发；按项目 | ML/DE | P2 |
| A22 | 数据集目录/向量库 | REST | Token/mTLS | L3 | 只读元数据/血缘；查询限 top-k；禁全量导出 | ML/DE/DA | P1 |

### 4.4 制造、质量与供应链（B 类，10 个）

| ID | 系统 | 协议 | 认证 | 级别 | 自建 adapter 要点 | 角色 | 优先级 |
|---|---|---|---|---|---|---|---|
| B01 | ERP（SAP/用友/金蝶） | OData/RFC/BAPI | OAuth2/SAML + 证书 | L4 | 只读 CDS view；禁 RFC 写；金额/成本掩码；公司代码白名单 | FIN/PROC/SCM/EXEC/IA | P1 |
| B02 | MES | REST/OPC-UA/MQ | mTLS | L3/L4 | 只读工单/在制/设备状态；按工厂授权；禁下发工艺参数 | MFG/PE/QE | P2 |
| B03 | QMS | REST/SOAP | OAuth2 | L3 | 只读 NCR/CAPA/审核；客户 PII 脱敏；按产品线 | QE/QAL | P2 |
| B04 | SPC/质量分析 | SQL/REST | Token | L3 | 只读控制图/CPK；按工序授权；不下发原始测量 | QE/PE | P3 |
| B05 | SCM/SRM | REST/EDI | mTLS | L3 | 只读 PO/交付/供应商绩效；价格掩码；按品类 | SCM/PROC | P2 |
| B06 | WMS | REST | mTLS | L3 | 只读库存/库位；按仓库；禁改库存 | SCM/MFG | P3 |
| B07 | APS | REST/DB | Token | L3 | 只读排产/产能；按工厂；禁改计划 | SCM/MFG | P3 |
| B08 | EAM | REST | OAuth2 | L3 | 只读设备/工单/备件；按工厂；禁改工单 | EE/MFG | P3 |
| B09 | 追溯/IIoT | MQTT/Kafka/OPC-UA | mTLS | L4 | 只读时序聚合；按设备/产线；降采样；禁原始报文导出 | MFG/QE/EE | P2 |
| B10 | 工艺/CAPP | REST/SOAP | mTLS | L4 | 只读工艺路线/参数；按项目；关键参数掩码；禁导出 | PE/MFG/QE | P3 |

### 4.5 企业职能与协同（C 类，12 个）

| ID | 系统 | 协议 | 认证 | 级别 | 自建 adapter 要点 | 角色 | 优先级 |
|---|---|---|---|---|---|---|---|
| C01 | HR（SAP SF/Workday/北森） | SCIM/REST | OAuth2 | L4 | 只读组织/岗位/司龄；薪酬字段硬屏蔽；工号化；禁全量导出 | HR/EXEC/IA | P1 |
| C02 | OA 审批 | REST | OAuth2 | L3 | 只读审批日志；金额/合同字段脱敏；写审批 L3 双人 | ADMIN/FIN/HR/LEGAL | P2 |
| C03 | 财务 ERP | OData/REST | 证书 | L4 | 只读报表/凭证快照；禁付款写；金额水印；IP 白名单 | FIN/IA/EXEC | P2 |
| C04 | 采购 | REST | OAuth2 | L3 | 只读 PO/比价；供应商报价机密；不跨品类 | PROC/FIN | P3 |
| C05 | 法务/CLM | REST | OAuth2 | L4 | 只回结构化字段；原文不出租户；水印；双人 | LEGAL/FIN/SALE | P2 |
| C06 | CRM | REST | OAuth2 | L3 | 字段级脱敏；只读为主；回写需审批；禁跨区域遍历 | SALE/MKT/CS/EXEC | P2 |
| C07 | 客服工单 | REST | OAuth2 | L3 | 客户 PII 预处理脱敏；回复草稿不自动发送；附件扫描 | CS | P3 |
| C08 | 项目管理/PMO | REST | OAuth2 | L2 | 项目级授权；只读里程碑/风险；写状态 L2 | PMO/TL/EXEC | P1 |
| C09 | 身份/组织目录 | SCIM/LDAP | mTLS | L3 | 只读组织/用户/组；字段最小化；禁导出全量；与 IdP 对账 | 全员/HR/PMO | P0 |
| C10 | IAM/审计 | REST | mTLS | L4 | 只读策略/审计；禁改权限；PII 脱敏；双人 | SEC/IA | P2 |
| C11 | 企业搜索 | REST | Token | L3 | 只读；按权限过滤；结果裁剪；禁跨域 | 全员 | P3 |
| C12 | 合规/风控 | REST | mTLS | L4 | 只读名单/风险等级；命中详情最小化；强审计 | LEGAL/IA/SEC | P3 |

### 4.6 平台、数据与观测（D 类，16 个）

| ID | 系统 | 协议 | 认证 | 级别 | 自建 adapter 要点 | 角色 | 优先级 |
|---|---|---|---|---|---|---|---|
| D01 | Confluence/Wiki | REST | OAuth2 | L2 | 空间级 scope；只读页面/搜索；写页面 L2；附件 DLP | PM/DOC/ARCH/HR/SRE | P1 |
| D02 | Jira/ITSM | REST | OAuth2 | L2 | 项目 key 白名单；JQL 模板化；状态流转 L2；禁删除 | QA/SRE/TL/PMO | P1 |
| D03 | 企业微信 | REST | 应用 token | L2 | 只发 owner uid；禁读群聊；webhook 白名单；模板化 | 全员 | P0 |
| D04 | 飞书 | REST | 租户/用户 token | L2 | 同上；云文档必须 user token；权限随人 | 全员 | P0 |
| D05 | 钉钉 | REST | Token | L2 | 仅通知与组织读取；不开放审批写 | 全员 | P1 |
| D06 | 邮件 | SMTP/IMAP/Graph | OAuth2 | L3 | 发件人固定平台地址；收件域白名单；附件扫描；禁批量导出 | 全员 | P1 |
| D07 | 日历 | CalDAV/Graph | OAuth2 | L2 | 只读忙闲；写日程 L2；不读他人详情 | PMO/HR/EXEC/TL | P3 |
| D08 | 对象存储（S3/MinIO） | S3 | STS | L3 | bucket 非公开；前缀强制 tenant/task；预签名 ≤15min；禁 list 全桶 | 全员 | P0 |
| D09 | 文件空间/网盘 | REST | OAuth2 | L3 | 用户前缀隔离；配额；共享链接默认关闭；下载审计 | 全员 | P0 |
| D10 | 文档转换（Office/PDF/OCR） | gRPC | mTLS | L3 | 无外网；禁宏；大小/页数上限；病毒扫描；不持久化原文 | 全员 | P1 |
| D11 | 数据平台 SQL 网关（Trino/StarRocks） | JDBC/HTTP | OAuth2 | L3 | 只读副本；只读 SQL；`statement_timeout`；行数上限；列级脱敏 | DE/DBA/DA | P1 |
| D12 | BI/指标平台 | REST | OAuth2 | L3 | 指标口径版本化；行级权限透传；只读 | DA/EXEC/SALE/MKT/CS | P2 |
| D13 | 数据目录/血缘（DataHub） | GraphQL | Token | L2 | 只读元数据；禁采样数据行；字段级权限 | DE/DBA/ARCH/DA | P1 |
| D14 | 监控/日志（Prometheus/Grafana/Loki） | HTTP | Token | L2 | 只读 PromQL/LogQL；强制 tenant label；时间窗/step 限制；高基数保护 | SRE/BE/DBA | P1 |
| D15 | CMDB/服务注册 | REST | Token | L2 | 只读拓扑；敏感字段按需；禁变更 | SRE/ARCH | P2 |
| D16 | Vault/KMS | REST | mTLS | L4 | 只暴露元数据/lease 状态，**不返回 secret 值**；禁 list 全路径；强审计 | SEC/SRE | P2 |

### 4.7 认证与敏感级分布

按 60 个系统统计（推算）：

| 认证模式 | 数量 | 典型系统 | 设计含义 |
|---|---|---|---|
| OAuth2/OIDC 用户委托 | 26 | Git、Wiki、Jira、CRM、HR | RFC 8693 换短时上游 token；TTL 5–15min |
| 服务令牌/静态 PAT | 18 | Jenkins、Harbor、Nexus、扫描、监控 | Vault 信封加密；90 天轮换；只读优先 |
| mTLS/SPIFFE | 11 | PLM、ERP、MES、IIoT、KMS | 网关↔adapter↔上游双向证书；24h 轮换 |
| Kerberos/SAP 证书 | 3 | SAP ERP、部分 PLM | adapter 做 Kerberos/SAP 证书转换 |
| 数据库账号 | 2 | SQL 网关、SPC | 动态凭据；只读副本；`statement_timeout` |

敏感级分布：L1 约 2 个、L2 约 14 个、L3 约 30 个、L4 约 14 个。**L4 系统（ERP、HR、PLM、财务、
法务、IIoT、KMS、IAM）一律独立 adapter 实例 + 独立凭据 + 独立网络策略**，不与 L2 共享进程。

### 4.8 自建 adapter 规范

1. **传输**：MCP streamable HTTP + JSON-RPC 2.0；gateway→adapter 用 mTLS/SPIFFE；adapter→上游用
   系统原生协议；所有 adapter 部署在域内，不出机房。
2. **工具命名**：`<system>.<resource>.<verb>`，如 `plm.bom.read`、`erp.cost.read`；工具 schema 用
   JSON Schema 固化，参数校验在 adapter 侧再做一次（不信任模型输出）。
3. **结果约束**：单次响应 ≤256 KiB；分页 cursor；最大页 200；超时 30s；截断返回 `truncated=true`
   与 continuation；禁止返回二进制大对象。
4. **脱敏**：字段 allowlist 优先（不是 denylist）；正则兜底（密钥、身份证、手机号、邮箱）；
   按 `data_level` 选择掩码策略；脱敏在 adapter 内完成，模型只看到脱敏结果。
5. **身份**：gateway 持有用户委托令牌；adapter 用 RFC 8693 换上游 token；**不落地、不写日志、
   不放进 prompt**；服务身份仅用于全员同权的只读系统。
6. **审计 fail-closed**：每次调用记录 `tool_uid`、参数哈希、结果哈希、耗时、决策 ID；审计写入失败
   则拒绝调用（不能「先调用后补审计」）。
7. **工具钉住**：首次注册记录工具 schema 的规范化哈希；变更需管理员批准 + 重新审核；防 rug pull[23]。
8. **限流/熔断**：每租户/每工具令牌桶；上游 5xx 熔断；降级到快照或只读缓存；健康检查 `/healthz`。
9. **供应链**：adapter 镜像签名、SBOM、最小基础镜像、非 root、只读根文件系统；依赖走内部源。
10. **一致性测试**：每个 adapter 有 fixture/contract test；版本升级跑回归；工具 schema 变更走
    canary + 回滚。

### 4.9 落地波次

| 波次 | 时间 | 范围 | 数量 | 退出标准 |
|---|---|---|---|---|
| W0 平台地基 | 0–3 月 | D08、D09、D03、D04、A10、A11、A13、A14、C09 | 9 | P0 故事闭环；快照降级可用 |
| W1 研发只读 | 3–6 月 | A01、A05、A06、A08、A12、A15、A16、A17、A19、A22 | 10 | 研发角色可自动读上下文 |
| W2 数据协同 | 6–9 月 | D01、D02、D06、D10、D11、D13、D14、B01、C01、C08 | 10 | 数据/质量/HR 只读闭环 |
| W3 制造质量 | 9–12 月 | B02、B03、B05、B09、C02、C03、C05、C06 | 8 | 工厂/质量/财务只读 |
| W4 长尾写回 | 12–18 月 | 其余 23 个 | 23 | 写回双人审批；L4 独立实例 |

每波必须满足：adapter 可用性 ≥99.5%（连续 5 个工作日）、P95 延迟 <2s（只读）、审计完整率 100%、
逃逸/越权演练通过。未达标不进入下一波。

### 4.10 运营与降级

- **目录运营**：每个连接器有 owner（业务系统方 + 平台方）、SLO、变更记录、季度复核；
  无人认领的连接器自动下线。
- **降级策略**：连接器不可用时，任务应能退回「快照/对象存储输入」模式，而不是整体失败；
  P0 故事必须验证「全连接器挂掉仍可跑通」。
- **容量**：10k 并发 × 50 次工具调用/任务 = 50 万次/日，峰值 ~50 QPS；gateway 水平扩展，
  adapter 按系统分池；连接池与上游限流要匹配，避免打挂 ERP/MES。
- **成本**：MCP 调用计入租户用量；高频只读工具做缓存（ETag/5min），但 L3/L4 不缓存敏感结果。

---

## 5. 对 TidalAgent 的增强建议

### 5.1 增强清单（20 项）

优先级沿用架构简报的 P0/P1/P2；工作量为人日估算（推算），含测试但不含跨团队协调。

| # | 增强 | 对应模块/Spec | 优先级 | 工作量 | 验收标准 |
|---|---|---|---|---|---|
| E01 | 新增《数据主权与合规控制面》Spec 10：区域/分级/流向/出口管制/留存 | `plans/specs/10-sovereignty.md`（新建） | P0 | 15 | 控制项有 owner、证据、演练 |
| E02 | 域模型新增 `DataClass`、`Zone`、`ExportControl`、`SovereigntyProfile` | `platform/tidal/classification.py` | P0 | 5 | 100% 单测；非法组合拒绝 |
| E03 | model-gateway 端点白名单 + 启动自检 + 负向解析测试 | `services/modelgateway`、Spec 03 §2 | P0 | 5 | 外部端点启动失败；DNS 负测全失败 |
| E04 | 气隙部署 profile（A/B/C）+ 离线安装包 + 导入流水线 | `deploy/helm`、`scripts/airgap` | P0 | 10 | A 档无出站；导入可复现 |
| E05 | egress gateway + Cilium 默认拒绝 + DNS RPZ + 元数据封禁 | `deploy`、`services/apiserver` | P0 | 8 | 逃逸演练 100% 阻断 |
| E06 | 审计 WORM：180 天热 + 3 年冷 + Merkle 锚定 + 校验 API | `services/apiserver/audit` | P0 | 8 | 100 万条校验 <5s；篡改可定位 |
| E07 | OPA/ABAC 策略服务 + 四个 PEP + bundle 签名 + 决策日志 | 新 `services/policy`、Spec 04/03 | P0/P1 | 20 | 越权用例 100% 拒绝；p99 <5ms |
| E08 | 租户域模型重构：`OrgUnit`、`Membership`、`ProjectGrant`、`Clearance` | `platform/tidal/models.py`、Spec 01a | P0 | 10 | 层级/矩阵/有效期单测 |
| E09 | 执行命名空间池 + Capsule Tenant per BU + 配额聚合 | `services/runner/tenant`、deploy | P0/P1 | 12 | 5,000 ns 内稳定；配额不翻倍 |
| E10 | Kueue ClusterQueue per BU + cohort 借调 + 用户级 DRF | `services/scheduler`、`tidal/fairshare` | P1 | 8 | BU 间公平；借调可回滚 |
| E11 | SCIM 生命周期：入职/调岗/离职 saga + 孤儿对账 | 新 `services/identity-sync` | P1 | 10 | 离职 1h 内禁权；token 吊销 |
| E12 | MCP adapter SDK + 私有 registry + 工具哈希钉住 + 契约测试 | `services/mcpgateway`、Spec 08 | P0 | 15 | 新 adapter 3 天接入；rug pull 拒绝 |
| E13 | 60 系统目录与五波落地（含制造/研发增量） | `specs/08-mcp-connector-catalog.md` | P0–P3 | 持续 | 每波可用性/审计达标 |
| E14 | 供应链：Harbor 离线 + 内部 PyPI/npm + cosign 密钥验签 + SBOM 门禁 | `deploy`、CI | P0 | 12 | 运行时零公网拉取；未签名拒绝 |
| E15 | KMS/HSM：每 BU KEK、信封加密、国密 SM2/3/4、CSI 注入 | `tidal/adapters/vault.py`、deploy | P1 | 15 | 明文不入 env/日志；密评通过 |
| E16 | 出口管制属性 + 硬拒绝 + TCP + 实体清单筛查 | `services/policy`、合规系统 | P1 | 8 | 受控项目无证访问 100% 拒绝 |
| E17 | 跨域数据共享协议 + 单向导入 + 水印/降级审批 | `services/apiserver`、deploy | P2 | 10 | 跨域复制全量审计；到期失效 |
| E18 | BU showback/chargeback + 预算闸 + 结算单 | `services/apiserver/billing` | P2 | 10 | 账单可解释；争议可复核 |
| E19 | 离线可观测栈：OTel 本地 exporter、无 SaaS、无 phone-home | `deploy/observability` | P0 | 8 | 抓包零外部连接 |
| E20 | 控制台：分级标签、策略解释、BU 大盘、合规证据导出 | `console`、Spec 05 | P2 | 12 | 用户能看懂「为什么拒绝」 |

### 5.2 三条主线

**主线一：租户模型重构（E08–E11）。** 这是所有其他能力的地基。当前 `Tenant` 只有
`employee/team` 两种 kind，无法表达 BU/事业部/部门/科室、矩阵项目、密级、出口管制。建议在
`01a-domain-contract.md` 增加（additive）：

```python
class OrgUnit(BaseModel):          # frozen
    id: str; parent_id: str | None; kind: Literal["group","bu","division","dept","section"]
    name: str; cost_center: str | None; path: str   # group/bu/div/dept/sec

class Membership(BaseModel):       # frozen
    uid: str; org_unit_id: str; title: str
    employment_type: Literal["full_time","contractor","intern"]
    valid_from: datetime; valid_to: datetime | None

class ProjectGrant(BaseModel):     # frozen
    uid: str; project_id: str; role: Literal["viewer","contributor","reviewer","owner"]
    data_levels: frozenset[str]; need_to_know: bool
    sponsor: str; expires_at: datetime

class Clearance(BaseModel):        # frozen
    uid: str; level: Literal["L1","L2","L3","L4"]
    scope: str; basis: str; reviewed_at: datetime; expires_at: datetime
```

`Tenant` 增加 `org_unit_id`、`bu`、`data_domain`、`sovereignty_profile`；`TenantQuota` 增加
`storage_gb`、`mcp_calls_per_day`、`egress_gb`。这些是 additive，不破坏现有 API。

**主线二：ABAC 四决策点（E07、E16）。** 先做 PEP-1/PEP-3（提交与工具），再做 PEP-2/PEP-4
（调度与数据）。策略仓库独立、双签、影子模式；出口管制与 L4 作为硬拒绝先上线，因为它们的
误放行代价最高。OPA 侧车部署在 apiserver/mcp-gateway，数据层用部分求值下推行过滤/列掩码。

**主线三：气隙闭环（E03–E06、E14、E15、E19）。** 这是「不上云」承诺的技术证明。顺序：
网络默认拒绝 → 模型端点白名单 → 供应链离线 → 审计 WORM → KMS/HSM → 遥测本地化。
每一环都要有「负向测试」（外部解析失败、未签名镜像拒绝、未授权 egress 阻断），否则只是配置存在。

### 5.3 市场工具借鉴

| 能力 | 工具 | 借鉴点 | 注意 |
|---|---|---|---|
| 密钥/HSM | HashiCorp Vault、OpenBao、Thales/三未信安 HSM | 信封加密、动态凭据、PKCS#11 自动解封 | Vault 许可证为 BSL，需法务评估；OpenBao 为开源替代 |
| 策略 | OPA + OPAL、Gatekeeper、Kyverno | 策略即代码、bundle 签名、实时数据分发[6] | Gatekeeper 只管 K8s；应用层仍需 OPA |
| 层级租户 | Capsule、vCluster、Kueue | Tenant 配额聚合、虚拟集群、队列准入[4][5] | HNC 已归档，勿新用[13] |
| 网络 | Cilium、Tetragon、Falco | 默认拒绝、FQDN、运行时检测 | Cilium 空规则不生效的语义陷阱[18] |
| 供应链 | Harbor、cosign、Syft/Grype、in-toto | 离线 registry、密钥验签、SBOM diff[7][8] | Harbor 无原生 SBOM[24] |
| 身份 | Keycloak、midPoint/Syncope、SPIFFE/SPIRE | OIDC、SCIM、工作负载身份 | 与现有自研 IdP 对接，不重复造 |
| 开发者门户 | Backstage | 服务/连接器目录、owner、文档 | 仅做目录与展示，不做运行时 |
| 数据 | Trino、DataHub/OpenMetadata、MinIO/Ceph | 只读 SQL 网关、血缘、对象存储 | 行/列权限要下推，不能只靠 BI |
| 可观测 | Prometheus/Thanos、Loki、Tempo、Grafana | 全本地、长期存储 | 禁装回连外部的插件 |
| 审计 | 本地 SIEM + WORM 对象存储 | 哈希链、Merkle、时间戳 | 锚点密钥与审计管理员分离 |

### 5.4 路线图（与架构简报 P0/P1/P2 对齐）

| 阶段 | 时间 | 交付 | 对应增强 |
|---|---|---|---|
| P0 主权基线 | 0–3 月 | egress 默认拒绝、模型端点白名单、气隙 B 档、审计 WORM、供应链离线、OTel 本地 | E03–E06、E14、E19 |
| P0 租户与策略 | 3–6 月 | OrgUnit/Membership/Clearance、Capsule/Kueue、OPA PEP-1/3、P0 连接器 | E07–E09、E12、E13(W0) |
| P1 规模化 | 6–12 月 | SCIM 生命周期、PEP-2/4、KMS/HSM、出口管制、W1–W3 连接器 | E10、E11、E15、E16、E13(W1–W3) |
| P2 经营与长尾 | 12–18 月 | chargeback、跨域共享、控制台合规视图、W4 连接器 | E17、E18、E20、E13(W4) |

验收总口径：
- 从任意 Agent Pod 访问公网/外部模型/元数据/跨 BU 服务，**100% 阻断并留痕**；
- 未签名镜像、未授权工具、无证受控数据访问，**100% 拒绝**；
- 离职 1 小时内全量 token/凭据/会话失效；
- 审计 100 万条校验 <5s，篡改 1 条可定位；
- 10,000 并发任务下，策略决策 p99 <5ms、调度 p95 <10s；
- 断网（A 档）环境下，P0 故事仍可完整跑通。

---

## 6. 风险与未决问题

| ID | 风险/问题 | 影响 | 缓解/建议 |
|---|---|---|---|
| R1 | 30 万员工的组织树与 HR 数据质量不一致 | 权限错配、孤儿账号 | 以 HR 为权威源；每日对账；孤儿隔离；不手工建账号 |
| R2 | namespace 池化后「员工级隔离」弱化 | 同部门用户互相可见 | 每任务 SA + 每任务 NetworkPolicy + gVisor；敏感用户独立 ns |
| R3 | OPA 成为热路径单点 | 全平台提交/工具调用延迟 | 侧车 + 本地缓存 + 多副本；降级到「缓存决策 + 只读」 |
| R4 | 气隙更新滞后导致 CVE 暴露 | 宿主/模型漏洞 | 月度补丁窗 + 紧急通道 + 运行时检测；版本冻结策略 |
| R5 | 出口管制属性采集触碰隐私/劳动法 | 合规反噬 | 法务确认最小字段、目的限定、保留期；仅受控项目采集 |
| R6 | MCP adapter 数量爆炸、长尾无人维护 | 不可用、审计缺口 | 目录 owner 制；季度复核；无 owner 下线；SDK 降低接入成本 |
| R7 | 分级标签由业务自填、普遍低标 | 数据外泄 | 数据 owner + 安全双签；抽样复核；DLP 兜底；低标追责 |
| R8 | 审计存储成本（180 天热 + 3 年冷） | 预算超支 | 分级保留；冷存压缩/纠删码；按 BU 分摊 |
| R9 | 跨 BU 协作审批过重，业务绕开平台 | 影子 IT | 自助「数据共享协议」+ SLA；高频场景模板化；审计而非一律禁止 |
| R10 | 模型/工具供应商锁定 | 迁移困难 | 权重/工具 schema 可导出；适配层隔离；不用厂商私有协议 |

建议记入 `plans/QUESTIONS.md` 的未决问题：

- Q-201：组织层级深度与 namespace 粒度最终定几级？员工级 namespace 是否只保留给 L4？
- Q-202：涉密 BU 是否独立集群（A 档），还是同集群独立节点池 + 独立 KMS？
- Q-203：数据分级由谁定级、谁复核、低标如何追责？是否引入第三方分类工具？
- Q-204：国籍/常驻等出口管制属性的采集范围与法律依据，需法务/HR 出具意见。
- Q-205：MCP adapter 自研 vs 采购（如 PLM/ERP 厂商自带连接器）的边界与总拥有成本。
- Q-206：180 天热 + 3 年冷的存储成本与分级保留策略，需财务与法务共同确认。
- Q-207：跨 BU 数据共享是「双签」还是「数据 owner 单签 + 安全备案」？
- Q-208：模型供应商的气隙交付节奏（季度/月度）与紧急 CVE 通道的审批人。

---

## 7. 参考资料

1. DiscreteStack, *The Definitive Guide to Air-Gapped AI Deployment with No Internet in 2026*, 2026-06.
   https://discretestack.com/blog/air-gapped-ai-deployment-no-internet-guide
2. NeuralTrust, *Data Sovereignty for Enterprise AI: Complete Guide 2026*, 2026-07.
   https://neuraltrust.ai/blog/data-sovereignty-complete-guide
3. NVIDIA, *Air-Gap Deployment — NVIDIA NIM for LLM and VLM*（官方文档）.
   https://docs.nvidia.com/nim/large-language-models/latest/deploy-air-gap.html
4. Qovery, *Kubernetes multi-tenancy in 2026: namespaces vs vCluster vs separate clusters*, 2026-10.
   https://www.qovery.com/blog/kubernetes-multi-tenancy-namespaces-vcluster-separate-clusters
5. Clastix, *Capsule — Tenant Quotas*（官方文档，v1beta2）.
   https://projectcapsule.dev/docs/tenants/quotas/
6. Permit.io, *OPA for Protecting AI Agents and Agentic Stacks*, 2026-05.
   https://www.permit.io/blog/opa-for-protecting-ai-agents-and-agentic-stacks
7. Chainguard, *Verifying signatures in air-gapped environments*, 2026-09.
   https://www.chainguard.dev/docs/open-source/sigstore/cosign/verifying-in-air-gapped-environments
8. Harbor, *Configure Proxy Cache*（官方文档 v2.14）.
   https://goharbor.io/docs/2.14.0/administration/configure-proxy-cache/
9. 《中华人民共和国网络安全法》（2026 年修改版），网络日志留存不少于六个月.
   https://www.chinalawtranslate.com/22075-2/
10. GB/T 43697-2024《数据安全技术 数据分类分级规则》，2024-03-15 发布、2024-10-01 实施.
    https://openstd.samr.gov.cn/bzgk/std/newGbInfo?hcno=F0C385EDC38CBF277AEC021F23126ADE
11. 数据出境安全评估 2026 全解：路径选择、流程与材料准备，2026-10.
    https://toporange.cloud/blog/shuju-chujing-anquan-pinggu-2026/
12. 国家密码管理局，《商用密码应用安全性评估管理办法》（国家密码管理局令第 3 号），2023-10.
    https://www.oscca.gov.cn/sca/xxgk/2023-10/07/content_1061109.shtml
13. Kubernetes SIG, *Hierarchical Namespaces*（仓库已于 2025-04-17 归档）.
    https://github.com/kubernetes-sigs/hierarchical-namespaces
14. 腾讯云, *等保 2.0 合规必备：如何满足六个月日志留存要求*, 2026-07.
    https://developer.cloud.tencent.com/article/2716834
15. Corporate Compliance Insights, *Navigating export control compliance in the age of innovation*（deemed export 与研发人员访问）, 2026-04.
    https://www.corporatecompliance.org/news-and-insights/cep-magazine/navigating-export-control-compliance-age-innovation
16. Kharon, *AI Remote Access Rule & RASA: Export Compliance Guide*, 2026.
    https://www.kharon.com/resources/guide/export-controls/understanding-remote-access-controls-the-ai-remote-access-rule-and-the-remote-access-security-act
17. Kubernetes, *Multi-tenancy*（官方文档）.
    https://kubernetes.io/docs/concepts/security/multi-tenancy/
18. Cilium Issue #35558, *Clarify default-deny semantics for policies with no rules*.
    https://github.com/cilium/cilium/issues/35558
19. Kubernetes SIG Apps, *agent-sandbox*（Sandbox/SandboxTemplate/WarmPool）.
    https://github.com/kubernetes-sigs/agent-sandbox
20. Backstage, *Software Catalog*（官方文档）.
    https://backstage.io/docs/features/software-catalog/
21. Open Policy Agent, *OPA 官方文档*.
    https://openpolicyagent.org/
22. Kueue, *ClusterQueue / LocalQueue / Cohort*（官方文档）.
    https://kueue.sigs.k8s.io/docs/concepts/
23. arXiv:2603.22489, *Model Context Protocol Threat Modeling and Analyzing*, 2026.
    https://arxiv.org/html/2603.22489v1
24. Harbor GitHub Issue #22761, *Add SBOM Generation to Harbor Release Artifacts and Container Images*, 2026-01.
    https://github.com/goharbor/harbor/issues/22761
25. vCluster, *Control plane sizing and performance*（官方文档）.
    https://www.vcluster.com/docs/vcluster/deploy/control-plane/sizing-and-performance
26. NIST, *SP 800-207 Zero Trust Architecture*.
    https://csrc.nist.gov/pubs/sp/800/207/final
27. NIST, *AI Risk Management Framework (AI RMF 1.0)*.
    https://www.nist.gov/itl/ai-risk-management-framework
28. 国家网信办, *数据出境安全管理政策法规问答*, 2026-09.
    https://fec.mofcom.gov.cn/article/ggfw/crjfw/crjfwxx/202609/8055.html
29. 通力律师事务所, *重要数据的认定与合规义务*, 2026-09.
    https://www.llinkslaw.com/Public/Uploads/uploadfile3/files/20260901/661787042612.pdf
30. 君合, *《网络数据安全风险评估办法》出台：企业如何应对*, 2026-07.
    https://junhe.com/law-reviews/3068

---

> 本文与 `research/04` 的分工：04 回答「如何把不可信代码关住」，本文回答「关住之后数据仍不出域、
> 组织仍能分层治理、工具仍能全量接入」。两者共享同一套审计链、凭据 broker 与 egress 控制，
> 实施时应作为一个控制面设计，而不是两个项目。