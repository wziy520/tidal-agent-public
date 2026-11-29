# 第四章　Agent 任务安全隔离与大规模多租户

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：调研稿
> 对齐文档：`plans/specs/00-architecture-brief.md` v1.0（D-003 / D-005）
> 研究范围：在共享 H800 集群闲置 CPU 上执行数万员工提交的不可信 AI 生成代码，如何做到强隔离、
> 可审计、可计量、可扩展到万级租户。文中数据均标注来源；标注「推算」的为本文基于公开参数的计算。

---

## 0. 结论速览

1. **隔离强度与成本呈阶梯分布，不存在"一种沙箱通吃"**。runc 共享内核，逃逸面等于整个 Linux 内核；
   gVisor 用用户态内核把宿主 syscall 暴露面从 57–62 个压到 33–41 个；Kata/Firecracker 用硬件虚拟化把
   边界移到 hypervisor。TidalAgent 的默认档应当是 **gVisor**，GPU/重构建任务用 **Kata**，两者都通过
   `RuntimeClass` 表达，**由任务模板决定、不允许用户指定**。
2. **万级"员工租户"用 vCluster 在经济上不成立**。按 vCluster 官方 P1 规格（1 vCPU/2 GiB/副本、生产 3 副本）
   乘以 10,000 租户，需要 30,000 vCPU / 60 TiB 仅用于跑控制面，超过整个集群夜间闲置 CPU 的 20%。
   Namespace-per-tenant 在 10,000 量级只需 6–10 万个 etcd 对象，是唯一可行解；vCluster 应保留给
   100–300 个团队级租户。
3. **凭据的正确形态是"不进沙箱"**。把 MCP/业务凭据以文件或环境变量注入 Pod，等于把长期密钥暴露给
   可能被 prompt injection 劫持的进程。更稳的架构是 mcp-gateway 充当**凭据代理（credential broker）**，
   Pod 只持短时身份令牌，gateway 侧完成 token exchange 并注入上游请求。
4. **AI 生成代码的威胁重心不在"逃逸"，而在"滥用合法能力"**。加密挖矿、内网横向、数据外泄都可以在
   完全不逃逸的前提下完成——它们只是"正常地"使用了网络和 CPU。因此 egress 默认拒绝、配额与异常检测
   的重要性不低于沙箱选型。
5. **审计必须可验证，而不只是"有日志"**。哈希链 + Merkle 批 + 每日锚定（WORM 存储/时间戳）是当前
   LLM/Agent 审计文献的收敛做法，能同时满足等保与 EU AI Act 的"记录不可篡改"要求。

---

## 1. 沙箱技术对比

### 1.1 隔离谱系：五个层级

讨论沙箱首先要区分"隔离边界画在哪里"。工程上可分成五档：

| 层级 | 代表 | 边界 | 逃逸所需条件 |
|---|---|---|---|
| L0 进程内 | 无沙箱、同进程插件 | 无 | 无需逃逸 |
| L1 内核原语 | runc / nsjail / bubblewrap / Landlock | namespace + cgroup + seccomp + LSM | 一个内核漏洞 |
| L2 用户态内核 | gVisor（runsc） | Sentry 拦截 syscall，只有窄接口下探宿主 | 先破 Sentry 再破内核 |
| L3 硬件虚拟化 | Firecracker / Kata / Cloud Hypervisor | hypervisor + 独立 guest kernel | 一个 hypervisor 漏洞 |
| L4 物理隔离 | 独立节点池 / 独立集群 | 硬件 | 需物理或带外攻击 |

对 TidalAgent 有意义的是 L1–L3。L4 的成本（1250 节点中划出专用池）与"利用闲置算力"的初衷冲突，
只能作为极少数 L4 绝密任务的例外通道。

### 1.2 关键指标横向对比

| 方案 | 隔离边界 | 冷启动 | 单实例额外内存 | 宿主 syscall 暴露（轻/重负载） | 万级并发可行性 | GPU |
|---|---|---|---|---|---|---|
| runc（默认容器） | 共享宿主内核 | ~50 ms | ≈0 | 57 / 62（实测） | 高，但安全性不可接受 | 支持 |
| nsjail / bubblewrap | 共享内核 + 强 seccomp/namespace | 5–20 ms | ≈0 | 取决于策略，通常 30–60 | 高 | 支持 |
| gVisor | 用户态内核 Sentry | ~100 ms | 50–100 MB | 33 / 41（实测） | 高 | 不支持 |
| Kata Containers | 轻量 VM + 独立内核 | 100–200 ms | 20–50 MB（AKS 实测 ~88 MiB/Pod） | 13 左右（随 VMM 变化） | 中高，受 KVM 密度约束 | 有限（VFIO） |
| Firecracker | KVM microVM + jailer | <125 ms，常见 <50 ms | <5 MiB | 13 / 13（e2b 实测） | 高，150 VM/s/宿主 | 不支持 |
| E2B（托管） | Firecracker | 快照恢复 ~150 ms（厂商口径），实测恢复 ~1 s | 未公开 | 13 / 13 | 受套餐并发上限约束（Pro 100 并发） | 不支持 |
| Modal（托管） | 默认 gVisor，可选 VM | 未公开 | 未公开 | 33 / 41 | 受账户配额约束 | 仅 gVisor 档 |
| Daytona（托管/开源自托管） | 默认 runc 容器，可选 VM | 厂商称 <90 ms | 未公开 | 57 / 62 | 中 | 支持 |

> 数据来源：arXiv:2606.08433（2026，五款产品引擎级实测：arrakis/e2b/microsandbox/gvisor/daytona）、
> Northflank《How to sandbox AI agents in 2026》、Safeguard.sh 容器运行时对比（2026）、
> Fly.io《Sprites vs E2B vs Modal vs Daytona》（2026-10 校核）、vCluster 官方 sizing 文档。

需要强调三点读数方法：

- **syscall 暴露数是"攻击面"而非"性能"**。arXiv:2606.08433 统计的是工作负载实际触达的宿主 syscall
  种类数：arrakis 5/8、e2b 13/13、microsandbox 22/25、gvisor 33/41、daytona 57/62。gVisor 处于中间，
  比容器好一个数量级，比 microVM 差一档。
- **同一份研究给出的"可利用逃逸原语"更值得看**：14 个探针中 gVisor 命中 5 个、e2b 7 个、daytona 11 个、
  arrakis 12 个（后者因为默认开启嵌套虚拟化、guest 内可直接打开 `/dev/kvm`）。这说明**默认配置**比
  技术品类更能决定实际风险。
- **信息泄露探针**：e2b/microsandbox 为 0，gVisor 为 2（宿主内存总量、BIOS 产品名），daytona 为 10
  （内核版本、中断映射、微码、磁盘序列号等）。对多租户平台，宿主指纹本身就是横向踩点的情报。

### 1.3 gVisor：K8s 原生场景的默认档

gVisor 的核心是 Sentry——一个用 Go 写的用户态内核，替应用实现 Linux ABI，只有少量"gofer"调用下探
宿主。它不需要 KVM，因此在虚拟机内、嵌套虚拟化受限的环境里也能跑，这是它在 Kubernetes 生态里
成为默认沙箱方案的根本原因。

代价集中在 syscall 密集路径。多方 2025–2026 的测试口径基本一致：

- 纯计算型负载：开销 <5%，可视为接近原生；
- 网络吞吐：下降 20–40%；
- 文件 I/O、进程创建等 syscall 密集操作：慢 2–10 倍；
- 内存：每沙箱 50–100 MB 额外占用（Sentry + gofer）；
- 兼容性：syscall 覆盖约 70%，`io_uring` 默认关闭，部分 `ioctl`、内核模块、直接 GPU 访问不可用。

Ant Group 2021 年的生产数据（约 70% 应用开销 <1%、25% <3%）常被引用，但那是**经过调优且负载匹配**
的结果，不宜直接外推到"任意 AI 生成代码"。对 TidalAgent 更相关的判断是：Agent 任务的主要时间花在
等模型网关返回和读写 Git 仓库上，属于中等 syscall 强度；`pytest`、`npm install`、`cargo build`
这类任务会明显吃到 2–10 倍的惩罚。

### 1.4 Kata Containers：需要 GPU 或强兼容性时的选择

Kata 把每个 Pod 放进一个轻量 VM（QEMU、Cloud Hypervisor 或 Firecracker 作为 VMM），通过 CRI 与
`RuntimeClass` 接入 Kubernetes，对上层完全透明。它的优势是**完整的 Linux 兼容性**——真实 guest 内核，
`io_uring`、特殊 `ioctl`、GPU 直通（VFIO）都能工作；代价是启动 100–200 ms、每 Pod 20–50 MB 额外内存，
以及必须要有 KVM/嵌套虚拟化。

2026 年 Kata 的安全记录提醒我们版本策略的重要性：10 月连续披露 Dragonball guest-to-host 逃逸
（CVSS 6.4）与 annotation allowlist 缺陷（CVSS 7.9），官方要求至少 4.3.0。换言之，**"用了 microVM
就安全"是错觉，补丁节奏才是主导变量**。arXiv 的研究也指出，下游固定版本的危害大于上游漏洞本身：
某商用产品在同一版本上冻结 471 天，暴露于 9.1 分漏洞超过 90 天。

对 TidalAgent 的含义很具体：Kata 必须纳入镜像化的节点级组件升级流程，`kata-deploy` 的 DaemonSet
版本要与节点池滚动升级绑定，不能"装完就不管"。

### 1.5 Firecracker：最快的 microVM，但不是产品

Firecracker 的公开指标依然是最漂亮的：启动 <125 ms（常见 <50 ms）、单 microVM 内存开销 <5 MiB、
单宿主每秒可创建 150 个、单机可承载数千 microVM、设备模型只有 5 个（对比 QEMU 的数百个）。
它把"设备面"压到极小，这是它攻击面低的根本原因。

但在 Kubernetes 上，裸 Firecracker 不是一个可直接使用的运行时：你需要自己实现网络（Tap 设备、
CNI 集成）、存储（devmapper 快照）、镜像分发、生命周期管理。社区事实上的路径是**通过 Kata 的
Firecracker/Cloud Hypervisor shim 使用 microVM**，代价是引入 devmapper snapshotter 等额外依赖。
E2B 之所以能把 Firecracker 做成产品，靠的是自研的内存快照层与编排平面，这部分工程量对内部平台
并不划算。

### 1.6 托管 Agent 沙箱服务：E2B / Daytona / Modal / Sprites

这几家的定位差异比宣传材料看起来更大：

| 产品 | 隔离 | 计费 | 关键限制 | 是否适合 TidalAgent |
|---|---|---|---|---|
| E2B | Firecracker microVM | $0.0504/vCPU·h + $0.0162/GiB·h | Pro 仅 100 并发，超出需加购；会话 24 h 上限 | 否（数据出域、并发上限、成本） |
| Modal | 默认 gVisor，可选 VM | $0.1419/core·h（2 vCPU）+ $0.024/GiB·h | 容器默认 5 min、最长 24 h；GPU 与 VM 不可同时 | 否 |
| Daytona | 默认 runc 容器，可选 VM | $0.0504/vCPU·h | 开源仓库 2026-06 归档；默认容器隔离弱 | 否 |
| Sprites（Fly.io） | Firecracker，进程常驻可"睡着" | $0.0385/CPU·h，按实测用量 | 冷启动 1–2 s；生态绑定 Fly | 否 |

按 Fly.io 自己做的建模（2 vCPU/4 GiB、200 沙箱、5% 占空比），月成本约 1,200 美元；100% 占空比约
2.4 万美元。折算到 10,000 并发、每天 12 小时潮汐窗口，量级在**每月数十万到上百万美元**，且数据必须
出域。对"利用自有闲置 CPU"的 TidalAgent 来说，托管沙箱在成本与合规上都不成立；它们的价值是
**架构参照**（warm pool、快照恢复、每沙箱 egress 防火墙），不是采购选项。

### 1.7 nsjail / bubblewrap / Landlock：轻量但不够

- **bubblewrap**：基于无特权 user namespace，从空 mount namespace 起步、显式拼装文件系统视图，
  是 Flatpak 的底座。启动开销几乎为零，但依赖 user namespace，且在容器内嵌套时经常被 seccomp/
  AppArmor 阻断。
- **nsjail**：把 namespace、cgroup、rlimit、seccomp-bpf（Kafel 语言）打包成一个可配置 jail，CTF 与
  评测系统里的标准工具。配置表达力强，但**策略正确性完全依赖使用者**，默认配置并不安全。
- **Landlock + seccomp user notification**：2026 年的 Sandlock 工作给出了很有意思的数据——启动仅增加
  ~5 ms（端到端 ~6 ms，约为 Docker 的 1/44、gVisor 的 1/33）、Redis 吞吐与裸机持平（~75k SET/s）、
  COW fork ~1,900 次/秒。但作者自己明确写道："对多租户对抗性负载，microVM 仍是正确答案。"

结论：这类工具适合**单租户内的第二层加固**（例如在 gVisor 内再限制文件系统与出站端口），不适合
作为跨员工隔离的主边界。TidalAgent 可以把 Landlock 作为 agent-runtime 进程自身的兜底，但不能
用它替代 RuntimeClass。

### 1.8 AI 生成代码的特有威胁

传统沙箱威胁模型假设"攻击者要逃逸到宿主"。Agent 场景下，攻击者往往**不需要逃逸**：它只需要让
Agent 正常地调用它本来就有权限调用的工具。这是威胁建模的重心转移。

**（1）Prompt injection → 工具滥用。** 间接注入的载体在 Agent 场景里极其丰富：被 review 的仓库文件、
Issue/PR 描述、依赖包的 README、网页抓取结果，以及**MCP 工具的描述文本本身**。arXiv:2603.22489 对
MCP 生态做了 STRIDE/DREAD 分析，57 个威胁中 prompt injection 得 50/50、tool poisoning 46.5/50，
均判定为 Critical；其关键洞察是"执行在服务端，利用在客户端"——恶意指令藏在工具元数据里，进入模型
上下文时没有任何校验。七款客户端中五款缺少静态校验。

**（2）供应链投毒。** 三个层次：Python/npm 依赖（typosquatting、dependency confusion、恶意
postinstall）、Agent 镜像基础层、以及 MCP Server 的"rug pull"（注册时工具描述是良性的，后续更新
注入恶意指令）。第三层是 Agent 独有的，传统镜像扫描完全覆盖不到。

**（3）凭据窃取。** 典型路径：读取 `~/.aws/credentials`、`~/.ssh/id_*`、`.env`、`~/.git-credentials`、
MCP 客户端配置文件（常含明文 API key），然后通过一个"看起来合理"的工具参数外带。研究中的攻击
演示正是用"屏幕外的隐藏参数"完成的——用户界面上看不到，模型也不解释。

**（4）加密挖矿。** 特征明显但常被忽视：CPU 长时间 100%、出站连接 stratum 协议端口（3333/5555/7777）、
DNS 查询矿池域名、进程名伪装（`kworker`、`sysupdate`）、下载 xmrig 类二进制。在"闲置 CPU 免费"
的平台上，挖矿是最直接的套利动机。

**（5）内网横向。** Agent Pod 与推理服务、K8s apiserver、etcd、其他租户 Pod 处于同一集群网络。
一旦没有默认拒绝的 NetworkPolicy，被劫持的 Agent 可以直接扫 10.0.0.0/8、访问 kubelet 10250、
读取云元数据（169.254.169.254，即使 on-prem 也应封禁链路本地）、甚至打到 model-gateway 的
管理端口。

**（6）资源耗尽。** fork bomb、填满 emptyDir、超长上下文打爆 token 配额、无限重试打爆网关。
这类"非恶意但破坏性"的行为在万级并发下会放大成平台事故。

**（7）数据外泄。** DNS 隧道、HTTPS 到任意域名、把内部代码贴进模型上下文再由模型"复述"到外部。
最后一种完全绕过网络层检测，只能靠模型网关的出站内容审计。

#### 威胁模型表

| ID | 威胁 | 载体/入口 | 影响 | 主要检测手段 | 主要缓解 |
|---|---|---|---|---|---|
| T1 | 间接 prompt injection | 仓库文件、Issue、网页、工具描述 | 工具被滥用、数据外泄 | 工具调用序列偏离基线、决策依赖图 | 工具白名单、高风险操作人工确认、最小权限 |
| T2 | MCP 工具投毒 / rug pull | MCP Server 注册与更新 | 任意指令执行 | 工具 schema 哈希变更告警 | 注册审核、digest 固定、描述签名 |
| T3 | 依赖投毒 | pip/npm 包、基础镜像 | 代码执行、后门 | SBOM diff、异常网络行为 | 私有源代理、lockfile、签名校验、镜像准入 |
| T4 | 凭据窃取 | 文件系统、环境变量、配置文件 | 跨系统横向 | 凭据使用地异常（非常用 IP/UA） | 凭据不下发、短时令牌、broker 代调用 |
| T5 | 加密挖矿 | 下载二进制、 stratum 连接 | CPU 被占、电费、声誉 | CPU 持续饱和 + 无 LLM 调用、矿池域名 | CPU 配额、egress 白名单、进程行为检测 |
| T6 | 内网横向 | 集群网络、kubelet、元数据 | 控制面失陷 | 东西向流量异常、端口扫描 | 默认拒绝 NetworkPolicy、mTLS、网络分段 |
| T7 | 数据外泄 | DNS、HTTPS、模型上下文 | 机密泄露 | DLP、出站流量基线、prompt 内容扫描 | egress gateway、FQDN 白名单、数据分级 |
| T8 | 资源耗尽 | fork bomb、磁盘填充、token 洪水 | 节点/网关不可用 | cgroup 指标、配额速率 | ResourceQuota、LimitRange、PID 限制、令牌桶 |
| T9 | 沙箱逃逸 | 内核/hypervisor 漏洞 | 宿主失陷、跨租户 | 运行时告警（Falco/Tetragon） | RuntimeClass、补丁节奏、最小能力集 |
| T10 | 镜像供应链 | 未签名镜像、被篡改 tag | 全租户受影响 | 准入拒绝日志 | cosign 验签、digest 固定、SLSA 证明 |

### 1.9 对 TidalAgent 的启示

1. **默认 gVisor，例外 Kata，禁止 runc 执行不可信代码。** `code_dev` / `code_eval` / `data` 三类
   处理器一律 `runtimeClassName: gvisor`；`review` / `doc` 若只做只读分析，可用 runc + PSS restricted
   以省成本，但一旦允许写文件或执行命令就升级。
2. **GPU/MIG 任务必须走 Kata。** gVisor 不支持 GPU 直通，这是硬约束。D-003 里的 MIG 1g.10gb 扩展
   在实现上要绑定 `runtimeClassName: kata-clh` 的独立节点池。
3. **容量规划给 gVisor 留 15% CPU 余量。** 若按 10,000 并发 × 2 vCPU = 20,000 vCPU 申请，实际调度
   上限应按 23,000 vCPU 估算，避免 headroom 计算偏乐观导致推理被挤压。
4. **不要自建 Firecracker 编排。** 需要 microVM 时用 Kata 的 `kata-clh` / `kata-fc` handler；把工程量
   投在 warm pool 与调度上，而不是 VMM 集成上。
5. **把"可信度"做成调度属性。** 任务模板携带 `trust_level`，runner 据此渲染 RuntimeClass、是否挂载
   网络、是否允许 egress。用户提交时不可覆盖该字段——这是防"自己给自己降级"的关键。
6. **沙箱只是七层防御中的一层。** 与 egress 默认拒绝、凭据 broker、配额、运行时检测、审计组合使用；
   单靠 gVisor 无法阻止 T4/T5/T7。

---

## 2. Kubernetes 多租户

### 2.1 三种模型的万级评估

| 维度 | Namespace-per-tenant | 团队级 Namespace + 子分组 | vCluster（虚拟集群） |
|---|---|---|---|
| 隔离强度 | 中（共享控制面、共享内核） | 中 | 较高（独立 apiserver/etcd） |
| 单租户控制面成本 | ≈0 | ≈0 | P1 档 1 vCPU/2 GiB × 3 副本 |
| 10,000 租户可行性 | **可行** | 可行 | **不可行** |
| 运维复杂度 | 低 | 低 | 高（每租户一套控制面） |
| K8s API/etcd 压力 | 6–10 万对象 | 低 | 10,000 个 etcd 实例 |
| 适用规模 | 10^4–10^5 | 10^2–10^4 | 10^1–10^3 |

**关键计算（推算）**：vCluster 官方 sizing 文档给出的 P1 档为 1 vCPU / 2 GiB，生产要求 3 副本 HA。
10,000 员工租户 → 30,000 vCPU / 60 TiB 仅控制面。而整个集群夜间闲置约 125,000 vCPU，也就是说
**仅虚拟控制面就要吃掉 24% 的可用算力**，且还没算 10,000 个 etcd 的存储 IOPS（官方建议每实例
16K IOPS / 500 MB/s，10,000 实例就是 1.6 亿 IOPS）。即便退到单副本 P1，也需 10,000 vCPU，
相当于 8% 的集群余量换来的只是"每个员工一个 apiserver"——收益与成本完全不成比例。

反过来看 namespace：每租户约 6–10 个对象（Namespace、ResourceQuota、LimitRange、2–3 个
NetworkPolicy、ServiceAccount、RoleBinding、可能的 Secret），10,000 租户约 6–10 万对象。
Kubernetes 官方与社区实践都表明单集群 15 万 Pod、5,000 节点是可控范围，10 万级小对象对 etcd
（建议 16K IOPS SSD、DB 大小告警阈值 4 GB）完全在承受范围内。TidalAgent 的 60,000 Pod 上限
（1250 节点 × 48）也落在这一区间内。

**结论**：员工级用 namespace，团队级（100–300 个）可选用 vCluster 做"团队自带 CRD/Operator"的
强隔离场景。不要为了"看起来更隔离"而给每个员工开虚拟集群。

### 2.2 命名与层级：HNC / Capsule 的取舍

- **HNC（Hierarchical Namespace Controller）** 允许 namespace 树，父级的 RBAC、NetworkPolicy、
  ResourceQuota 会向子级传播。它解决的是"策略批量下发"，但**不解决隔离**（仍是同一控制面）。
  在 10,000 子 namespace 下，HNC 的 reconcile 队列会成为瓶颈，且层级传播的调试成本高。
- **Capsule** 用 `Tenant` CRD 把一组 namespace 归到一个租户下，支持租户级配额、默认网络策略、
  自我服务（租户管理员在自己范围内建 ns）。它比 HNC 更适合"多租户平台"，但在 10,000 租户时
  同样面临控制器吞吐问题。

**建议**：TidalAgent 不用 HNC 做员工级层级。员工 namespace 由 tenant-controller **按模板批量渲染**
（`tidal-u-<uid>`），标签 `tidal.io/tenant`、`tidal.io/team`、`tidal.io/cost-center` 打齐；策略用
`ClusterPolicy` + namespaceSelector 统一施加，而不是逐 ns 复制。团队级若引入 Capsule，只覆盖
Top 50–200 个团队。

### 2.3 ResourceQuota 与 LimitRange

两者分工不同：Quota 管**总量**（防超卖），LimitRange 管**单 Pod 默认值与上限**（防漏填）。

```yaml
apiVersion: v1
kind: ResourceQuota
metadata:
  name: tidal-quota
  namespace: tidal-u-10086
spec:
  hard:
    requests.cpu: "32"
    requests.memory: 64Gi
    limits.cpu: "64"
    limits.memory: 128Gi
    pods: "24"
    count/jobs.batch: "64"
    requests.ephemeral-storage: 200Gi
    persistentvolumeclaims: "4"
```

```yaml
apiVersion: v1
kind: LimitRange
metadata:
  name: tidal-defaults
  namespace: tidal-u-10086
spec:
  limits:
  - type: Container
    default:        { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
    defaultRequest: { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
    max:            { cpu: "8", memory: 32Gi }
    maxLimitRequestRatio: { cpu: "2", memory: "2" }
  - type: Pod
    max: { cpu: "16", memory: 64Gi }
```

两个容易踩的坑：

1. **完成的 Job 对象仍占 `count/jobs.batch` 配额**，直到被删除。必须设置 `ttlSecondsAfterFinished`
   （架构简报给的 1 h 是合理值），否则租户跑满 64 个任务后再也无法提交，表现为"配额没用完却提交失败"。
2. **`limits` 与 `requests` 的比值**要限制。不限制时，用户可以把 request 设成 100m、limit 设成 64，
   在节点上造成严重超卖，潮汐调度依赖的 headroom 计算会失真。

### 2.4 NetworkPolicy：默认拒绝 + 精确放行

多租户网络的第一原则是**默认拒绝所有方向**，然后只放行 DNS、模型网关、MCP 网关、对象存储。
注意 Kubernetes 的语义：一旦某个 Pod 被任何 policy 选中且方向列入 `policyTypes`，该方向即变为
默认拒绝；**没有被任何 policy 选中的 Pod 仍然是全通**。因此"default-deny"必须显式覆盖整个 namespace。

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: tidal-u-10086
spec:
  podSelector: {}
  policyTypes: ["Ingress", "Egress"]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-platform-only
  namespace: tidal-u-10086
spec:
  podSelector: {}
  policyTypes: ["Egress"]
  egress:
  # 1) 集群 DNS
  - to:
    - namespaceSelector:
        matchLabels: { kubernetes.io/metadata.name: kube-system }
      podSelector:
        matchLabels: { k8s-app: kube-dns }
    ports:
    - { protocol: UDP, port: 53 }
    - { protocol: TCP, port: 53 }
  # 2) 模型网关（mTLS 端口）
  - to:
    - namespaceSelector:
        matchLabels: { tidal.io/plane: control }
      podSelector:
        matchLabels: { app: model-gateway }
    ports:
    - { protocol: TCP, port: 8443 }
  # 3) MCP 网关
  - to:
    - namespaceSelector:
        matchLabels: { tidal.io/plane: control }
      podSelector:
        matchLabels: { app: mcp-gateway }
    ports:
    - { protocol: TCP, port: 8443 }
  # 4) 对象存储（产物/检查点），按 CIDR 而非域名
  - to:
    - ipBlock:
        cidr: 10.20.30.0/24
    ports:
    - { protocol: TCP, port: 9000 }
```

**必须封禁的地址**（用 `ipBlock.except` 或独立的 deny 规则）：

- `169.254.0.0/16`：链路本地/云元数据，即使当前是 on-prem 也要封，防止未来混合云迁移时被利用；
- `10.0.0.0/8` 中除白名单外的全部：防止横向扫描推理服务与 kubelet；
- 集群 Service CIDR 中的 `kube-system` 其他服务（如 metrics-server）。

**FQDN 白名单**需要 CNI 支持。Cilium 的 `toFQDNs` 通过 DNS 代理实现，可以表达"只允许
`git.internal.corp` 和 `pypi.internal.corp`"；但要注意 Cilium v1.16 的一个已知语义陷阱：
**default-deny 的 ClusterwideNetworkPolicy 必须至少有一条 `egress` 或 `egressDeny` 规则才生效**，
空规则集不会自动拒绝。另外 FQDN 策略依赖 DNS 应答，存在 TOCTOU（解析后 IP 被复用），
高安全场景应叠加 egress gateway 做二次校验。

**Ingress 一律拒绝**。Agent Pod 不需要被任何人访问；需要回传状态时由 runner 主动 watch，
或由 Pod 主动调用 apiserver 的 callback 端点（走 egress 白名单）。

### 2.5 Pod Security Standards

`restricted` 档是当前唯一可接受的水平，核心要求：

- `runAsNonRoot: true`，且镜像不得以 root 启动；
- `allowPrivilegeEscalation: false`；
- `capabilities.drop: ["ALL"]`；
- `seccompProfile.type: RuntimeDefault`（或 Localhost 自定义）；
- 禁止 `hostPath`、`hostNetwork`、`hostPID`、`hostIPC`、`privileged`；
- 禁止 `procMount: Unmasked`。

gVisor 与 `restricted` 完全兼容（runsc 本身会在 Sentry 内再施加一层），Kata 也兼容。落地方式：

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: tidal-u-10086
  labels:
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/enforce-version: latest
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
    tidal.io/tenant: "10086"
    tidal.io/trust: untrusted
```

注意 `enforce-version: latest` 会在集群升级时自动提高要求，可能造成存量 Job 突然被拒。生产建议
**固定到具体版本**（如 `v1.34`），随集群升级节奏显式推进。

### 2.6 RuntimeClass

RuntimeClass 是"沙箱选择"在 K8s 里的唯一正确表达方式。它还能声明 overhead，让调度器把
Sentry/gofer 的内存算进去——这一点常被忽略，导致节点实际内存超卖。

```yaml
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: gvisor
handler: runsc
overhead:
  podFixed:
    cpu: 250m
    memory: 64Mi
scheduling:
  nodeSelector:
    tidal.io/sandbox: "true"
    kubernetes.io/os: linux
---
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: kata-clh
handler: kata-clh
overhead:
  podFixed:
    cpu: 250m
    memory: 128Mi
scheduling:
  nodeSelector:
    tidal.io/virt: "true"
```

`overhead` 会被准入与调度计入 Pod 开销，`scheduling.nodeSelector` 保证不会落到未安装 runsc 的节点。
两者结合可以避免"Pod 一直 Pending 但看不出原因"的典型故障。

Pod 模板侧的关键字段：

```yaml
spec:
  runtimeClassName: gvisor
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 10000
    fsGroup: 10000
    seccompProfile: { type: RuntimeDefault }
  containers:
  - name: agent
    image: registry.internal/tidal/agent-runtime@sha256:...
    securityContext:
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities: { drop: ["ALL"] }
    resources:
      requests: { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
      limits:   { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
    volumeMounts:
    - { name: workspace, mountPath: /workspace }
    - { name: tmp, mountPath: /tmp }
  volumes:
  - name: workspace
    emptyDir: { sizeLimit: 20Gi }
  - name: tmp
    emptyDir: { medium: Memory, sizeLimit: 1Gi }
```

要点：`readOnlyRootFilesystem: true` + 两个 emptyDir，让写入只发生在受控目录；`/tmp` 用内存盘
避免落盘敏感中间产物；`automountServiceAccountToken: false` 是**默认关闭 K8s API 访问**的关键一步。

### 2.7 ServiceAccount 最小权限

Agent Pod 在 99% 的场景下**不需要任何 Kubernetes API 权限**。它只需要：读任务参数（环境变量或
挂载的 ConfigMap）、写产物（对象存储）、调模型网关。因此：

- 默认 `automountServiceAccountToken: false`；
- 每租户一个 ServiceAccount，但**不绑定任何 Role**；
- 需要访问 Vault 时，单独投影一个 `audience=vault` 的短时 token（见 3.2），而不是挂载默认 token；
- 平台侧 runner 用 `tidal-system` 命名空间的独立 SA，只有 `jobs.batch` 的 create/get/list/watch/delete
  权限，且通过 `resourceNames` 或 label 限定到本租户。

RBAC 规模上，10,000 个 RoleBinding 对 apiserver 是可接受的（RoleBinding 是命名空间对象，不进
聚合路径），但要避免为每个租户创建 ClusterRole——那会显著增加 authorizer 的缓存压力。用 3–5 个
共享 ClusterRole（`tidal-tenant-view`、`tidal-tenant-admin`）即可。

### 2.8 节点层隔离

namespace 隔离不了内核与 CPU。共享 H800 节点上，Agent Pod 与推理 Pod 共用 cgroup 树，需要：

- **cgroup v2**：`cpu.weight` 给 BE 类 Pod 低权重，`memory.high` 做软限（避免 OOM kill 推理）；
- **Koordinator BE QoS**：把 Agent Pod 标记为 BE，推理高峰时通过 CPU Suppress 压制；
- **节点标签分层**：`tidal.io/sandbox=true` 的节点才允许 gVisor Pod；高风险任务（L3/L4 数据）调度到
  独立节点池；
- **禁止共享内核命名空间**：`hostPID`/`hostNetwork` 由 PSS 阻断，但还要在 admission 层显式拒绝
  `shareProcessNamespace: true`（PSS 不管这个字段）。

### 2.9 对 TidalAgent 的启示

1. **Namespace-per-tenant + 标签驱动的批量策略**是唯一能撑到 10,000 员工的方案。tenant-controller
   按模板渲染 7 个对象，幂等 reconcile，失败可重试。
2. **vCluster 只给团队级**（Top 100–300），并把它的成本计入团队配额——否则"团队想要独立集群"的
   需求会无限膨胀。
3. **NetworkPolicy 必须默认拒绝且覆盖 Ingress**。只写 egress 规则是常见错误：Agent Pod 被同命名空间
   的其他 Pod 扫描时毫无防护。
4. **不放过 `shareProcessNamespace`、`hostPath`、`privileged` 之外的"软"逃逸面**：`/var/run/docker.sock`
   挂载、`hostNetwork` + 元数据服务、`hostAliases` 篡改 DNS。这些都要在 Kyverno 层显式拒绝。
5. **把 RuntimeClass 的 overhead 写实**。64 MiB 的 Sentry 开销 × 48 Pod/节点 = 3 GiB，不声明就会
   在 1 TiB 节点上被忽略，但在 256 GiB 边缘节点上足以造成驱逐。
6. **配额要区分"提交配额"与"运行配额"**。`count/jobs.batch` 限制的是对象数，不是并发；真正的并发
   由 Kueue 的 ClusterQueue 与平台队列共同控制，两者不要混为一谈。

---

## 3. 凭据与密钥

### 3.1 三类凭据，三种生命周期

| 类型 | 例子 | 生命周期 | 存放位置 | 注入方式 |
|---|---|---|---|---|
| 平台凭据 | model-gateway token | 分钟级 | 不落盘 | projected SA token / workload identity |
| 租户业务凭据 | MCP Server API key、内部系统 OAuth | 小时–天 | Vault | broker 代调用（首选）或 tmpfs 文件 |
| 基础设施凭据 | PG 账号、对象存储 AK/SK | 小时级 | Vault 动态引擎 | 动态生成 + 自动回收 |

三者共同的原则：**默认不下发、下发即短命、能用代理就不用直连**。

### 3.2 Vault / ESO / VSO / SPIFFE 的分工

这四个东西经常被混为一谈，实际定位不同：

- **HashiCorp Vault**：密钥的**源头**。开启 Kubernetes auth method 后，Pod 用投影的
  ServiceAccount token（`audience=vault`，TTL 10–15 min）换取 Vault token；Vault 用 TokenReview
  校验并映射到 policy。动态数据库引擎可以按需生成 1 小时有效的 PG 账号。
- **Vault Secrets Operator（VSO）**：把 Vault 里的密钥**同步成 Kubernetes Secret**。方便，但意味着
  密钥会写进 etcd——对多租户平台是**降级**，不建议用于租户业务密钥。
- **External Secrets Operator（ESO）**：从外部密钥管理（AWS/GCP/Azure/Vault）同步到 Secret，语义
  类似 VSO，更适合**平台级**（如镜像仓库拉取凭据）而非租户级。
- **SPIFFE/SPIRE**：给工作负载发 **SVID**（X.509 或 JWT），本质是"工作负载身份证"。它不存密钥，
  而是让工作负载**证明自己是谁**，再据此换取短期凭据。跨集群、非 K8s 工作负载（如 MCP Server
  跑在 VM 上）场景下，SPIFFE 比 SA token 更合适。

推荐组合：**Vault 做源头，SPIFFE 做身份，broker 做注入**。SA token 只在"Pod ↔ Vault"这一段使用，
且 audience 绑定、TTL 最短。

### 3.3 短时令牌注入的三种模式

**模式 A：Init Container + tmpfs**

```yaml
initContainers:
- name: fetch-creds
  image: registry.internal/tidal/vault-agent@sha256:...
  env:
  - { name: VAULT_ADDR, value: "https://vault.tidal-system:8200" }
  - { name: VAULT_ROLE, value: "tenant-10086" }
  volumeMounts:
  - { name: creds, mountPath: /vault/creds }
  - { name: sa-token, mountPath: /var/run/secrets/kubernetes.io/serviceaccount, readOnly: true }
volumes:
- name: creds
  emptyDir: { medium: Memory }
- name: sa-token
  projected:
    sources:
    - serviceAccountToken:
        audience: vault
        expirationSeconds: 600
        path: token
```

主容器从 `/vault/creds` 读文件（**不要用环境变量**——环境变量会出现在 `/proc/<pid>/environ`、
崩溃 dump、子进程继承中）。

**模式 B：Sidecar 持续刷新**。Vault Agent Injector 的默认行为，适合长任务；代价是多一个容器、
多一份内存，且 sidecar 本身成为攻击面。

**模式 C：CSI Driver 挂载**。`secrets-store-csi-driver` + Vault provider，把密钥以 volume 形式挂载，
Pod 重建即失效，不经过 etcd。这是三者中**最干净**的，推荐作为 P1 目标。

### 3.4 租户 MCP 凭据托管：broker 模式

这是本章最重要的架构建议。**不要把租户的 MCP/业务凭据放进租户 Pod。**

原因：Agent 进程会被 prompt injection 劫持，而劫持后的第一目标就是读文件系统中的密钥。沙箱能防
逃逸，但防不住"进程读取自己有权读的文件"。因此正确的边界是：

```
Agent Pod ──(自己的 SVID/OIDC token)──▶ mcp-gateway
                                          │  1. 校验租户身份与工具白名单
                                          │  2. 从 Vault 取该租户该工具的凭据（或 RFC 8693 token exchange）
                                          │  3. 代调用上游业务系统
                                          │  4. 记录审计（谁、何时、调了什么、参数哈希）
                                          ▼
                                       内部业务系统
```

好处：

- 沙箱内**没有任何长期密钥**，被劫持也只能"用当前会话的窄权限"，且每次调用都被记录与限流；
- 凭据轮换对 Agent 透明，不需要重启任务；
- 工具级策略（哪个模板能调哪个工具、参数范围）在网关集中执行，而不是散落在模板里；
- 跨租户读取在网关层被硬阻断——租户 A 的 token 换不到租户 B 的凭据。

代价是网关成为关键路径与单点，需要 HA、连接池、超时与熔断。这与架构简报里 `mcp-gateway` 的定位
完全一致，可作为其详细设计的输入。

### 3.5 防跨租户读取

即使采用 broker，仍要守住几条底线：

1. **Vault path 前缀按租户隔离**：`secret/data/tenants/<tenant_id>/*`，policy 用模板
   `path "secret/data/tenants/{{identity.entity.aliases.<mount>_<name>.metadata.tenant_id}}/*"`，
   杜绝 `list` 权限（能 list 就能枚举他人路径）。
2. **Role 绑定 namespace**：Vault role 的 `bound_service_account_namespaces` 必须精确到
   `tidal-u-<uid>`，不能写 `tidal-u-*`。
3. **Response wrapping**：一次性 token 交付，取一次即焚，防止中间层截留。
4. **对象存储按前缀授权**：租户只能读写 `s3://tidal-artifacts/<tenant_id>/`，用 STS 临时凭据而非
   长期 AK/SK。
5. **审计每一次读取**：Vault audit device 输出到独立存储，与平台审计链做关联（同一 `request_id`）。

### 3.6 轮换与泄露响应

- 动态数据库凭据：TTL 1 h，最大 24 h，Pod 退出即回收；
- 静态第三方 API key：90 天强制轮换，Vault 记录 `last_rotated`，到期前 14 天告警；
- 泄露检测：在 model-gateway 的 prompt 出站内容中扫描密钥模式（AKIA、`ghp_`、`sk-`、私钥头），
  命中即阻断并告警——这是唯一能覆盖"模型复述型外泄"的手段；
- 应急：租户级"熔断"开关，一键吊销该租户全部 Vault lease 与 MCP 会话。

### 3.7 对 TidalAgent 的启示

1. **P0 用"加密 PG 表 + 短时 token"起步，但接口按 Vault 设计**。架构简报允许开发态用加密 PG，
   关键是 Repository 接口要能无痛切到 Vault，不要把 `SELECT secret FROM tenants` 写进业务逻辑。
2. **MCP 凭据从第一天就不进 Pod**。mcp-gateway 的 broker 模式是 US-013 的核心，不是可选项。
3. **禁止环境变量传密钥**，代码规范里要写成硬性检查（CI 里 grep `env:.*SECRET`）。
4. **SA token 默认不挂载**，需要时用 `audience` 绑定的 projected token，TTL ≤ 15 min。
5. **把"凭据使用地"纳入异常检测**：同一租户的 MCP 凭据突然从非网关 IP 使用，即视为泄露。

---

## 4. 供应链与镜像

### 4.1 端到端链路

```
源码 ──▶ CI 构建 ──▶ SBOM(Syft) ──▶ 漏洞扫描(Trivy/Grype)
     ──▶ cosign 签名(keyless, OIDC) ──▶ SLSA  Provenance 证明
     ──▶ 私有仓库(digest 固定) ──▶ Kyverno 准入验签 ──▶ 运行
```

每一环都不可省，但**准入是唯一能强制执行的环节**。前面的扫描、签名如果不在准入侧验证，就只是
"建议"。

### 4.2 cosign + Kyverno

Kyverno 用 YAML 原生表达策略，`verifyImages` 直接支持 cosign 签名与 attestation，学习成本远低于
Gatekeeper 的 Rego。对一个 Python/TypeScript 为主的团队，这是更现实的选择；Gatekeeper 保留为
"需要复杂逻辑判断"时的备选。

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: tidal-image-policy
spec:
  validationFailureAction: Enforce
  background: false
  rules:
  - name: require-signed-agent-runtime
    match:
      any:
      - resources:
          kinds: ["Pod"]
          namespaceSelector:
            matchLabels: { tidal.io/trust: "untrusted" }
    verifyImages:
    - imageReferences:
      - "registry.internal/tidal/agent-runtime*"
      - "registry.internal/tidal/handlers*"
      attestors:
      - entries:
        - keyless:
            subject: "https://github.com/tidal/agent-runtime/.github/workflows/build.yml@refs/heads/main"
            issuer: "https://token.actions.githubusercontent.com"
      attestations:
      - predicateType: https://slsa.dev/provenance/v1
        conditions:
        - all:
          - key: "{{ buildDefinition.buildType }}"
            operator: Equals
            value: "https://github.com/slsa-framework/slsa-github-generator/container@v1"
  - name: deny-unsigned-registry
    match:
      any:
      - resources:
          kinds: ["Pod"]
          namespaceSelector:
            matchLabels: { tidal.io/trust: "untrusted" }
    validate:
      message: "只允许来自 registry.internal 的镜像"
      pattern:
        spec:
          containers:
          - image: "registry.internal/*"
```

配套的"硬化"规则（同一策略集）：

- 必须设置 `runtimeClassName` 且值 ∈ `{gvisor, kata-clh}`；
- 必须 `resources.limits` 齐全；
- 禁止 `:latest` 标签，必须 digest；
- 禁止 `hostPath`、`hostNetwork`、`hostPID`、`privileged`、`shareProcessNamespace`；
- 禁止挂载 `docker.sock`（`/var/run/docker.sock`、`/run/containerd/containerd.sock`）。

### 4.3 依赖扫描与"投毒"防护

镜像扫描只能发现已知 CVE，防不住恶意包。需要额外三层：

1. **私有源代理**：pip/npm 全部走内部代理（Nexus/Artifactory），只允许白名单上游；对新包做
   72 小时"冷却期"（新发布的包先不进内网），可挡住大部分供应链攻击的时间窗。
2. **lockfile + hash 校验**：CI 强制 `pip install --require-hashes` / `npm ci`，禁止运行时动态安装。
3. **typosquatting 检测**：对新增依赖做编辑距离比对（`reqeusts` vs `requests`），命中即人工复核。

SBOM 要归档并在每次构建时 diff——"新增了一个从未出现过的依赖"是最有价值的告警信号。

### 4.4 Agent 工具白名单

这是 Agent 特有的供应链层，传统镜像安全完全不覆盖：

| 控制点 | 做法 |
|---|---|
| MCP Server 注册 | 人工审核 + 签名 manifest + 固定 digest，禁止运行时 `npx -y` 拉取 |
| 工具描述完整性 | 对 `tools/list` 结果做规范化哈希，变更即告警（防 rug pull） |
| 工具级授权 | 每个任务模板声明 `allowed_tools: [git.read, fs.read, http.get]`，网关强制 |
| 参数约束 | JSON Schema 校验 + 危险参数拒绝（如 `path` 含 `..`、URL 指向内网） |
| 高风险操作 | 首次调用人工确认（HITL），或要求双人审批 |
| 版本回滚 | 保留最近 N 个版本的 schema，异常时秒级回退 |

arXiv:2603.22489 的结论值得直接引用：七款 MCP 客户端中五款缺少对工具定义的静态校验，
"工具元数据默认被信任"是系统性缺陷。TidalAgent 作为平台方，应当把这项校验放在 mcp-gateway，
而不是指望客户端。

### 4.5 对 TidalAgent 的启示

1. **P0 就把 Kyverno 装上，但先 `Audit` 模式跑两周**，收集存量违规再切 `Enforce`，避免上线即
   大面积拒绝。
2. **agent-runtime 与 handlers 镜像必须签名**，且用 keyless（GitHub OIDC）而非长期私钥——私钥
   管理本身就是风险。
3. **禁止 Agent 在 Pod 内构建镜像**。需要 `docker build` 的任务走远程 BuildKit（独立节点池、
   独立配额），否则 `docker.sock` 会成为最直接的逃逸通道。
4. **工具白名单下沉到模板**，而不是让用户在任务参数里写 `allowed_tools`——用户输入永远不可信。
5. **SBOM diff 纳入发布门禁**，新增依赖必须有人签字。

---

## 5. 审计与合规

### 5.1 哈希链审计日志

目标不是"有日志"，而是**事后能证明日志没被改过**。当前文献（arXiv:2601.20727、HDK、Agent Flight
Recorder）收敛到同一套结构：

```
record_n = {
  seq: n,
  ts: 2026-11-22T21:03:11.482Z,
  tenant_id, actor, action, resource,
  payload_hash: sha256(canonical_json(payload)),
  prev_hash: hash(record_{n-1}),
  hash: sha256(canonical_json(前五项))
}
```

工程要点：

- **规范化序列化**：JSON key 排序、时间戳统一 UTC 毫秒、浮点禁用（用字符串），否则哈希不可复现；
- **批量 Merkle**：每 1,000 条或每 60 s 生成一个 Merkle root，单条验证只需 O(log n) 的路径，
  不必重放全链；
- **锚定**：每日 root 用平台密钥签名，写入启用 Object Lock 的对象存储（WORM），或送 RFC 3161
  时间戳服务。锚定是"防整链重写"的唯一手段——只有链没有锚，攻击者可以重算整条链；
- **写入路径**：append-only 表 + 数据库触发器禁止 `UPDATE/DELETE`；或独立 audit-service，只暴露
  `append` 与 `verify` 两个接口；
- **校验 API**：`GET /audit/verify?from=&to=` 返回链完整性、锚点比对结果、首个断点位置。

性能上，10,000 并发任务、每任务约 20 条审计事件 = 20 万条/天，单条 SHA-256 + 一次 INSERT，
PostgreSQL 完全够用；瓶颈在 Merkle 批处理，用后台任务异步做即可。

### 5.2 LLM 调用审计

Agent 的"行为"大部分发生在模型调用里，必须单独记录：

| 字段 | 说明 | 是否入冷存储 |
|---|---|---|
| `request_id` / `trace_id` | 与 OTel 链路关联 | 是 |
| `tenant_id` / `task_id` / `template_id` | 归集维度 | 是 |
| `model` / `endpoint` / `revision` | 哪个模型、哪个版本 | 是 |
| `prompt_template_id` + `prompt_hash` | 模板版本 + 渲染后哈希 | 是 |
| `prompt_text` | 渲染后全文 | 加密后是（保留期分级） |
| `input_tokens` / `output_tokens` | 计量 | 是 |
| `tool_calls[]` | 工具名、参数哈希、结果码 | 是 |
| `response_hash` | 输出完整性 | 是 |
| `latency_ms` / `finish_reason` | 运维 | 是 |

两个关键决策：

- **prompt 全文存不存？** 存，但加密（KMS 信封加密）且按数据分级设保留期：L1/L2 30 天，L3 180 天，
  L4 按合规要求（可能 3 年）。不存全文就无法做事件复盘与取证；存了不加密则是新的泄露源。
- **PII 脱敏放在写入前还是查询时？** 写入前。查询时脱敏意味着原始 PII 长期驻留，且脱敏逻辑
  一旦有 bug 就全量泄露。

### 5.3 数据分级

| 级别 | 定义 | 允许的节点 | 允许的 egress | 保留期 |
|---|---|---|---|---|
| L1 公开 | 公开文档、开源代码 | 任意 | 公网白名单 | 30 天 |
| L2 内部 | 内部文档、非敏感代码 | 通用节点池 | 内部域名 | 90 天 |
| L3 机密 | 业务代码、客户数据 | 合规节点池 | 仅内网 | 180 天 |
| L4 绝密 | 核心算法、密钥材料 | 独立节点池（禁 egress） | 无 | 按合规 |

落地方式：任务模板声明 `max_classification`，调度器据此过滤节点池与网络策略；产物写入对象存储时
打同级标签；跨级流转需要审批（记录进审计链）。

### 5.4 代码出域管控

"代码出域"在 Agent 平台有三种路径，都要堵：

1. **网络出域**：egress 只允许内部 Git、制品库、模型网关。公网 GitHub/Gist/Pastebin 一律拒绝。
   需要访问公网文档的任务，走**只读 HTTP 代理**（返回内容经 HTML 清洗，剥离脚本与外链）。
2. **模型出域**：model-gateway 只路由到集群内推理端点，禁止配置外部 API（配置层强校验 endpoint
   必须在 `*.tidal.internal` 白名单内）。
3. **隐写出域**：把代码编码进"看起来正常"的请求（如把 secret 拆成 base64 放进 prompt）。检测手段
   是出站内容扫描（熵检测 + 密钥正则 + 代码指纹），命中即阻断。

### 5.5 合规映射

| 要求 | 对应机制 |
|---|---|
| 等保 2.0 三级"审计记录不可篡改" | 哈希链 + WORM 锚定 |
| 等保"剩余信息保护" | emptyDir 生命周期 = Pod 生命周期，节点回收前擦除 |
| GDPR 数据最小化 | 模板级字段白名单，不采集无关数据 |
| GDPR 被遗忘权 | 按 `tenant_id`+`subject_id` 可定位并删除（哈希链需"删除标记"而非物理删除） |
| EU AI Act 记录保存 | LLM 调用审计 ≥ 6 个月（高风险场景更长） |
| SOC 2 CC7.2 监控 | 异常检测 + 告警工单闭环 |

注意哈希链与"被遗忘权"的冲突：物理删除会断链。标准做法是**删除 payload、保留哈希与删除标记**，
并在锚点中记录"该区间发生合规删除"，使链仍可验证但内容不可恢复。

### 5.6 对 TidalAgent 的启示

1. **P0 实现哈希链，不要等 P1**。US-019 已列此需求，实现成本低（一张表 + 一个校验接口），
   但补录历史数据几乎不可能。
2. **审计写入必须与业务事务解耦**。用 outbox 模式：业务写 `audit_outbox`，后台任务批量上链，
   避免审计故障阻塞任务提交。
3. **prompt 全文加密存储**是刚需：没有它，prompt injection 事件无法复盘；有了它，必须有 KMS 与
   分级保留策略，否则就是定时炸弹。
4. **把"策略拒绝"也记入审计**。Kyverno 的 deny、NetworkPolicy 的 drop、配额拒绝，都是最有价值的
   安全信号，不能只留在控制器日志里。
5. **审计查询要做租户隔离**：租户只能查自己的事件，平台审计员可查全部但不能改。RBAC 上
   `auditor` 角色是只读 + 全量，`tenant-admin` 是只读 + 本租户。

---

## 6. 配额与计费

### 6.1 计量模型

| 资源 | 计量方式 | 采样 | 备注 |
|---|---|---|---|
| CPU | `max(request, usage)` 按秒积分 → CPU·h | cgroup v2 `cpu.stat` 15 s | 用 max 防止"申请了不用"导致成本失真 |
| 内存 | `max(request, working_set)` → GiB·h | 15 s | working_set 排除 page cache |
| Token | input/output 分别计数 | 每次调用 | 输出 token 单价通常是输入的数倍 |
| 存储 | 产物 GB·月 + 请求数 | 每小时 | 对象存储按前缀归集 |
| Egress | GB | 每小时 | 经 egress gateway 统计 |
| GPU（P2） | MIG 切片·小时 | 15 s | 按 profile 计价 |

计费口径有两种：

- **Request-based**：按 `requests` 计费。简单、可预测、用户能提前算清；缺点是用户会倾向于少申请
  多超用。
- **Usage-based**：按实际使用计费。公平；缺点是需要高精度采样，且用户无法预估账单。

**建议**：以 request-based 为主（与 Kueue 的配额语义一致），usage 作为展示与优化建议（"你的任务
平均只用 0.4 vCPU，建议降到 1"）。两者都写进报表，但账单只按 request 出。

### 6.2 showback vs chargeback

- **showback（P0）**：只展示成本，不扣钱。按租户/团队/任务类型出日报、周报、月报；配预算阈值告警
  （50%/80%/100%）。这一阶段的目标是**建立成本感知**，让员工看到"我的任务花了 37 CPU·h"。
- **chargeback（P2）**：真实内部结算。需要财务系统对接、价格表（内部转移价）、争议处理流程。
  技术上不难，组织上很难——一旦扣钱，配额申诉、跨团队分摊、闲置容量归属都会成为政治问题。

成熟路径是 showback 跑 2–3 个季度，数据被认可后再上 chargeback。架构简报的 US-018 只要求"报表"，
定位在 showback 是合适的。

### 6.3 防滥用

配额防的是"超量"，防不住"恶意"。需要独立的滥用检测层：

**（1）速率限制（事前）**

| 维度 | 限制 | 实现 |
|---|---|---|
| 提交 | 10 任务/分钟/租户 | apiserver 令牌桶（Redis） |
| 并发 | 由租户配额决定 | Kueue ClusterQueue |
| 模型调用 | 60 请求/分钟、200k token/分钟 | model-gateway 令牌桶 |
| 工具调用 | 120 次/分钟/租户 | mcp-gateway |
| 失败重试 | 指数退避，≤3 次 | runner |

**（2）异常检测（事中）**

- **挖矿**：CPU 持续 >90% 超过 30 min **且** 同期 LLM 调用为 0（正常 Agent 任务一定有模型调用）；
  出站连接命中矿池域名/端口（3333/5555/7777/14444）；进程名与已知 miner 哈希匹配；CPU 高但
  磁盘/网络 IO 低。
- **数据外泄**：单任务出站字节数超过 P99 的 10 倍；DNS 查询量异常（隧道特征：大量 TXT/NULL 查询、
  子域名熵高）；出站内容熵检测命中。
- **凭据滥用**：MCP 凭据使用地突变；同一凭据并发会话数 >1；非工作时段大量调用。
- **资源攻击**：fork 数激增（cgroup `pids.current` 触顶）、emptyDir 写入速率异常、OOM 频繁重启。

**（3）处置（事后）**

分级响应：告警 → 限流 → 暂停租户 → 隔离取证（保留 Pod 镜像与内存快照）→ 通知安全团队。
自动化到"暂停租户"即可，取证必须人工。

### 6.4 成本归集

标签体系要贯穿全链路：`tenant_id`、`team`、`cost_center`、`task_id`、`template_id`。Pod、Job、
PVC、LLM 请求、对象存储前缀、egress 记录都打同样标签，才能在 PG 里做多维汇总。

工具选择：OpenCost/Kubecost 可以做 Pod 级成本，但对"闲置 CPU 的边际成本为零"这一场景语义不符
（它们按节点价格分摊，会把闲置成本摊到 Agent 头上，导致账单虚高）。**建议自建计量**：CPU·h ×
内部单价（可设为推理机会成本的折扣价），数据源是 cgroup 采样 + model-gateway 计数，直接入 PG。
这样口径可控，也便于向财务解释。

### 6.5 对 TidalAgent 的启示

1. **计量从第一天就做，计费可以晚**。cgroup 采样一旦缺失，历史数据无法补；账单可以后算。
2. **用 `max(request, usage)` 而非纯 usage**。潮汐平台的特点是"申请了但跑得短"，纯 usage 会让
   配额形同虚设。
3. **挖矿检测的黄金信号是"高 CPU + 零 LLM 调用"**。这个组合在 Agent 平台里几乎只有恶意任务会出现，
   误报率极低，应作为 P1 的首条规则。
4. **token 计量必须在 model-gateway 做**，不能在 Agent 侧自报——自报数据永远不可信。
5. **showback 报表要"可解释"**：给出"你的任务 2 vCPU × 6 h = 12 CPU·h，其中 40% 时间在等模型返回"，
   用户才会真的去优化。

---

## 7. 落地路线图

| 阶段 | 范围 | 关键交付 |
|---|---|---|
| **P0（MVP）** | 基础隔离与可审计 | Namespace/Quota/LimitRange/NetworkPolicy/SA 模板化；gVisor RuntimeClass；PSS restricted；镜像签名校验（Audit 模式）；哈希链审计；CPU·h 与 token 计量；加密 PG 存凭据 |
| **P1** | 强化与自动化 | Kyverno Enforce；Vault + CSI Driver；mcp-gateway 凭据 broker；SPIFFE；异常检测（挖矿/外泄）；agent-sandbox WarmPool；Kata 节点池 |
| **P2** | 规模化与经营 | 团队级 vCluster；chargeback；多集群联邦；L4 独立节点池；MIG 计费 |

验收口径（对应 US-020）：

- 10,000 任务排队 + 1,000 运行，调度 p95 < 10 s；
- 单租户逃逸演练（故意提交读 `/etc/shadow`、访问 `169.254.169.254`、连接矿池）全部被阻断并留痕；
- 审计链校验 100 万条记录 < 5 s，篡改 1 条能在 1 次校验内定位；
- 配额超限、镜像未签名、特权 Pod 三类拒绝率 100%，且拒绝事件可查。

---

## 8. 风险与未决问题

| ID | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | gVisor 兼容性导致工具链失败（`io_uring`、部分 `ioctl`） | 任务莫名失败、体验差 | 建立"任务模板 × gVisor"兼容性矩阵，CI 里跑真实命令 |
| R2 | 10,000 namespace 的控制器压力 | 配额/策略收敛慢 | 批量 reconcile、分片、限流；监控 workqueue 深度 |
| R3 | 沙箱 CVE（Kata 2026 两次、Firecracker virtio-pci OOB） | 宿主失陷 | 版本冻结策略 + 月度滚动升级 + 运行时检测兜底 |
| R4 | 凭据 broker 成为单点 | 全平台工具调用不可用 | 多副本 + 本地短时缓存 + 降级到只读工具 |
| R5 | 哈希链写入成为性能瓶颈 | 提交延迟上升 | outbox + 异步批量上链 |
| R6 | 托管沙箱产品停服（Daytona 开源归档） | 架构绑定风险 | 不采购托管沙箱；仅借鉴设计 |
| R7 | 误报导致正常任务被暂停 | 员工信任下降 | 分级响应，暂停前人工确认（P1 阶段） |

未决问题（建议记入 `plans/QUESTIONS.md`）：

- Q-101：Agent 任务是否需要独立的 sandbox 节点池？还是与推理 Pod 混部 + Koordinator 压制？
  （当前倾向混部，P1 再评估）
- Q-102：vCluster 的团队级阈值定在多少？（建议 100–300，需按实际团队数校准）
- Q-103：是否引入 SPIFFE，还是先用 Vault + SA token 足够？（跨集群需求出现前可延后）
- Q-104：prompt 全文保留期与存储成本如何平衡？（需法务与财务共同定）

---

## 参考资料

1. arXiv:2606.08433, *AI Code Sandboxes: A Comparative Security Study (Part 1)*, 2026.
   https://arxiv.org/html/2606.08433v1
2. arXiv:2603.22489, *Model Context Protocol Threat Modeling and Analyzing*, 2026.
   https://arxiv.org/html/2603.22489v1
3. arXiv:2605.26298, *Sandlock: Confining AI Agent Code with Unprivileged Linux Primitives*, 2026.
   https://arxiv.org/html/2605.26298v1
4. arXiv:2601.20727, *Audit Trails for Accountability in Large Language Models*, 2026.
   https://arxiv.org/html/2601.20727v1
5. Northflank, *How to sandbox AI agents in 2026: MicroVMs, gVisor & isolation*.
   https://northflank.com/blog/how-to-sandbox-ai-agents
6. Safeguard.sh, *runc, gVisor, Kata, and Firecracker — Container Runtime Comparison*, 2026.
   https://safeguard.sh/resources/blog/container-runtime-comparison-security
7. Infrazen, *AI Agent Sandboxes Compared: 8 Options for 2026*.
   https://infrazen.io/blog/ai-agent-sandboxes-compared-2026
8. Fly.io, *Sprites vs E2B vs Modal vs Daytona: Agent Sandboxes Compared*, 2026-10.
   https://fly.io/learn/sprites-vs-e2b-vs-modal-vs-daytona/
9. Fly.io, *Firecracker vs gVisor: How Each Isolates Untrusted Code*.
   https://fly.io/learn/firecracker-vs-gvisor/
10. E2B, *Best Code Execution Sandboxes for AI Agents in 2026*.
    https://e2b.dev/resources/best-code-execution-sandboxes-for-ai-agents
11. LogRocket, *Comparing AI agent sandbox platforms: E2B, Modal, Daytona*, 2026-08.
    https://blog.logrocket.com/comparing-ai-agent-sandbox-platforms-e2b-modal-daytona-and-more/
12. vCluster, *Control plane sizing and performance*.
    https://www.vcluster.com/docs/vcluster/deploy/control-plane/sizing-and-performance
13. vCluster, *Kubernetes etcd Sharding vs Virtual Clusters: What Scales?*, 2025-08.
    https://www.vcluster.com/blog/kubernetes-etcd-sharding-vs-virtual-clusters
14. SUSE, *Kubernetes Multi-Tenancy for AI with Virtual Clusters* (KubeCon NA 2026).
    https://www.suse.com/blog/kubecon-na-2026-multi-tenancy-virtual-clusters/
15. Qovery, *Kubernetes multi-tenancy in 2026: namespaces vs vCluster vs separate clusters*.
    https://www.qovery.com/blog/kubernetes-multi-tenancy-namespaces-vcluster-separate-clusters
16. Kubernetes, *Multi-tenancy*（官方文档，2025 更新）.
    https://kubernetes.io/docs/concepts/security/multi-tenancy/
17. Kubernetes SIG Apps, *agent-sandbox*（Sandbox/SandboxTemplate/SandboxClaim/WarmPool）.
    https://github.com/kubernetes-sigs/agent-sandbox
18. Northflank, *Agent Sandbox on Kubernetes: how it works and how to run it in production*, 2026-03.
    https://northflank.com/blog/agent-sandbox-on-kubernetes
19. gVisor, *Performance Guide*.
    https://gvisor.dev/docs/architecture_guide/performance/
20. gVisor Blog, *Running gVisor in Production at Scale in Ant*, 2021.
    https://gvisor.dev/blog/2021/12/02/running-gvisor-in-production-at-scale-in-ant/
21. HashiCorp, *Implementing workload identity with HashiCorp Vault and SPIFFE*.
    https://www.hashicorp.com/zh/blog/implementing-workload-identity-with-hashicorp-vault-and-spiffe
22. External Secrets, *API specification*.
    https://external-secrets.io/main/api/spec/
23. Red Hat Developer, *Introducing the External Secrets Operator for OpenShift*, 2025-11.
    https://developers.redhat.com/articles/2025/11/11/introducing-external-secrets-operator-openshift
24. Kyverno, *Sigstore / verifyImages*.
    https://release-1-10-0.kyverno.io/docs/writing-policies/verify-images/sigstore/
25. Cloudsecburrito, *Signed, Sealed, and Admitted: Image Trust in Kubernetes with Cosign*, 2025-11.
    https://cloudsecburrito.com/signed-sealed-and-admitted/
26. Nirmata, *Kubernetes Supply Chain Security, Cosign, Kyverno*.
    https://nirmata.com/2021/08/12/kubernetes-supply-chain-policy-management-with-cosign-and-kyverno/
27. OWASP, *AI Agent Security Cheat Sheet*.
    https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html
28. OWASP, *Top 10 for LLM Applications*.
    https://owasp.org/projects/top-10-for-large-language-model-applications
29. Falco, *Automate Kubernetes Network Security with Falco Talon*.
    https://falco.org/blog/falco-network-security/
30. Cilium, *Kubernetes Runtime Security: The Guide*, 2026-06.
    https://cilium.io/blog/2026/06/07/kubernetes-runtime-security-the-guide/
31. Cilium GitHub Issue #35558, *Clarify default-deny semantics for policies with no rules*.
    https://github.com/cilium/cilium/issues/35558
32. Isovalent, *Safely Managing Cilium Network Policies in Kubernetes*, 2025-11.
    https://isovalent.com/blog/post/safely-managing-cilium-network-policies-in-kubernetes-testing-and-simulation-techniques/
33. OpenCost.
    https://opencost.io/
34. Stakater, *Multi-Tenancy in K8s & OpenShift #11 — Resource & Cost Tracking*, 2025-06.
    https://www.stakater.com/post/mastering-multi-tenancy-in-kubernetes-openshift-part-11/
35. Convox, *Kubernetes Cost Allocation: Showback & Chargeback Guide*.
    https://www.convox.com/blog/kubernetes-cost-allocation-showback-chargeback-guide
36. nsjail 官方文档.
    https://nsjail.dev/
37. containers/bubblewrap.
    https://github.com/containers/bubblewrap
38. Stanford SCS, *jai — containment for AI agents: comparison*.
    https://jai.scs.stanford.edu/comparison.html
39. HDK, *Tamper-Evident LLM Audit Trails with Hierarchical Hash Genealogy*, ResearchGate.
    https://www.researchgate.net/publication/400762996
40. Agent Flight Recorder, *Tamper-Evident Audit Trails with On-Chain Anchoring*, 2026.
    https://binds.ch/papers/flightrecorder2026.pdf