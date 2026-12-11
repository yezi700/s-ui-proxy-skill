# s-ui-proxy-skill

在全新 Linux VPS 上一键部署 **S-UI（sing-box 内核）** 面板与抗封锁代理节点。

默认两个协议，另三个按需开启（`deploy.env` 里填端口才部署）：

```
AnyTLS        8443/tcp  TLS-in-TLS 指纹打散 + 连接复用 —— 207ms，每个请求只付 1 个 RTT
Hysteria2     2083/udp  激进拥塞控制，高丢包链路吞吐最好；58888-60888 端口跳跃默认开
```

```
（按需）VLESS+Reality 2053/tcp  借用外部 SNI，抗主动探测 —— 但 3 个 RTT，只作应急
（按需）Shadowsocks22 2087/tcp  客户端兼容面最广；无握手但仍要建 TCP
（按需）TUIC          8443/udp  实测被限速到 0.2~0.4 Mbps，基本不要开
```

产出：面板凭据、节点、3 种格式的订阅地址、完整的交付文档。

> **为什么默认只留两个**：丢包 20% 的线路上实测，AnyTLS / SS / Reality 三个 TCP 协议
> 吞吐 8.1 / 8.3 / 9.8 Mbps —— 实现完全不同却几乎同值，撞的是跨境路径的天花板。
> 多留两个只是让订阅里多两个慢节点。详见 `references/pitfalls.md` §6.12。

> TUIC 改成**可选**（`TUIC_PORT` 留空即不部署）：实测在部分线路上被限速到
> 0.2~0.4 Mbps，换端口、换客户端都一样。详见下方「TUIC 为什么不默认开」。

## 端口跳跃：UDP 掉速时的逃生门

UDP 限速通常按**单端口**做，TUIC 就是这么死的。所以默认把
`58888-60888/udp` 全部 REDIRECT 到 Hysteria2 的 2083，真掉速时换个端口就绕开。

服务端一条 iptables（`setup_base.sh` 已含）。客户端分两条路：

**v2rayN / v2rayNG —— 订阅里已经带好了，不用管**

`deploy_nodes.py` 重建分享链接时会把 `mport` 写进 Hysteria2 的 URI
（v2rayN 的 `Hysteria2Fmt.cs` 只认这个参数，UI 里也看不到它）：

```
hysteria2://<pw>@<域名>:2083?security=tls&sni=<域名>&fastopen=0&mport=58888-60888#...
```

跳跃间隔是全局参数，不在节点里：退出 v2rayN → 改 `guiConfigs/guiNConfig.json`
的 `HysteriaItem.HopInterval`（秒，默认 30）。

**Clash 系 / sing-box —— 要手动补一次**，订阅不带：

```yaml
- name: JP-Hysteria2-2083
  type: hysteria2
  ports: 58888-60888      # 注意是 ports（复数）
  hop-interval: 30
```

实测代价为零：固定端口 198ms / 78.4 Mbps，跳端口 207ms / 77.4 Mbps；
把 `hop-interval` 压到 5 秒跑完 100MB（跨 2 次换端口）也没断流。
另测过「直接把端口指到范围里的 60000」也能通（204），确认 REDIRECT 覆盖整段。

> 不是必须开。只有运营商对单端口 UDP 限速时才需要；跳端口会让连接周期性重建，
> 延迟偶尔抖一下，平时用固定 2083 更稳。

## 协议实测（2026-11，同一台机器，三次独立测速）

| 节点 | 延迟（3 轮） | 中位 | 持续吞吐（3 次 100MB） |
|---|---:|---:|---|
| AnyTLS 8443 | 210/204/207 | **207 ms** | 72 / 87 / 108 Mbps |
| Hysteria2 2083 | 174/176/176 | 176 ms | 76 / 77 / 78 Mbps |
| Shadowsocks 2087 | 348/347/360 | 348 ms | 79 / 78 / 67 Mbps |
| Reality 2053 | 624/616/549 | 616 ms | 75 / 53 / 80 Mbps |

三条反直觉的结论：

1. **延迟排序可复现，吞吐不可复现。** 三轮延迟顺序完全一致；吞吐同一节点三次
   能差一倍（AnyTLS 72→108、Reality 53→80），波动大于节点之间的差异 ——
   **选节点看延迟，别看吞吐**。
2. **延迟差异来自连接复用，不是协议快慢。** AnyTLS / Hy2 有连接池，一个请求
   只付 1 个 RTT；SS 每次新建 TCP（2 RTT）；Reality 还要再做一次 TLS 握手（3 RTT）。
   616 ÷ 205 ≈ 3、348 ÷ 205 ≈ 1.7，和 RTT 数完全对得上。所以「SS 没握手所以最快」是错的。
3. **6 秒窗口会把带宽低估 3~4 倍**（TCP 慢启动还没爬满）。上一版用 6 秒窗口量到
   20~26 Mbps，才得出「三轮第一名各不相同」的错误结论。

复现方式：`scripts/bench_nodes.py --sub "<clash 订阅>" --mihomo <mihomo 路径>`。

**2026-11-28 又量到一组极端值**（另一台美国机器，ColoCrossing，RTT ~200ms）：
AnyTLS **4.1 Mbps** / Hysteria2 **51.8 Mbps**，延迟都是 195ms 左右。
把 AnyTLS 换到 2053 端口做对照，只有 127 KB/s —— **不是端口被封，是这条线路的
TCP 面在丢包下塌了（QUIC 反而满速）**。所以「TCP 稳、QUIC 会被限速」不能当默认结论，
`pitfalls.md` §6.8 那一节讲的正是这个方向的误判。

## 为什么全部避开 443

这不是个人偏好，是实测结论。2026-11 的对照实验：

| 节点 | 结果 |
|---|---|
| VLESS-Reality @ **443**/TCP | `REALITY authentication failed` |
| Hysteria2 @ **443**/UDP | 全部 `context deadline exceeded` |
| Shadowsocks @ 2087/TCP | 3/3 通过（无 TLS 握手，受影响最小） |

在同一台 VPS 上对 443 做未认证 TLS 握手，**能正常拿到上游真证书** ——
说明服务端没问题，是 443 端口在链路中间被针对性干扰。

把 Reality 换到 2053、Hysteria2 换到 2083，**其他参数一字不改，立刻 3/3 全通**。

所以：**遇到"节点突然不能用了"，先换端口做对照实验，不要急着重装或换协议。**

## TUIC 为什么不默认开

同一台机器、同一时段，TUIC 能连上、能认证、延迟也正常，但吞吐只有 **0.2~0.4 Mbps**。

排除过程：

| 检查 | 结果 |
|---|---|
| 换端口 8443 → 2084 | 一样慢 |
| 换客户端 mihomo → sing-box 1.14.4 官方 | 一样慢 |
| 服务端日志时间戳 | 连接在同一秒内转发，没卡 |
| `UdpRcvbufErrors` 增量 | 0，不是缓冲区问题 |
| 同机 Hysteria2 | 78 Mbps，正常 |

结论：这条路径对 TUIC 做了限速。**注意别归因成「明文 QUIC 都被限速」** ——
同一台机器的 Hysteria2 根本没配 `obfs`，照样 78 Mbps，所以不是混淆的功劳。
替代方案选了 Shadowsocks 2022：客户端兼容面最广，Xray / Surge / QuantumultX
这些不支持 AnyTLS 的客户端也认它（但它 402ms，价值在兼容不在速度）。

## 特性

- **非交互安装**：不走官方交互式 install.sh，直接下 release + 改 DB，每步可回读校验
- **多机环境隔离**：所有运维脚本支持 `--env envs/<name>.env`（或 `SUI_ENV`），可同时管理多台 VPS
- **SQLite JSONB 自愈**：自动安装 `sui-fix-inbounds.sh` + systemd `ExecStartPre`，修复 Debian 13 (SQLite ≥3.45) 面板编辑用户后重启炸核的问题（`references/pitfalls.md` §2.10）
- **多入站保存兜底**：s-ui 1.6.7 的内嵌 SQLite 把 `clients.inbounds` 的数组 BLOB 误判成 JSONB，
  绑 ≥2 个入站的用户通过面板 API **必然保存失败**（`malformed JSON`）。`deploy_nodes.py`
  会自动退化成「先用 1 个入站落库 + `sqlite3` 直写完整数组」，并按入站重建
  `clients.links`（base64 订阅只认这个字段，否则 v2rayN 里只剩一个节点）。见 §3.12
- **幂等部署**：重复执行不会重复创建对象，增量添加协议时自动合并客户端凭据
- **三格式订阅**：通用 base64 / Clash YAML / sing-box JSON，一条身份出全部节点
- **脱敏交付报告**：`render_report.py --redact` 可生成隐藏密码、路径与凭据的 `.redacted` 副本，附带 Clash 全局端口跳跃覆写脚本
- **三层验证**：服务端状态 → 外部可达 → 真实客户端拨号，明确标注每层能证明什么
- **离线测试**：单元测试覆盖密钥格式、端口规划、配置解析、API 参数、脱敏与端口轮换，
  并校验文档与代码一致（章节引用不悬空、兼容性表与 `CLIENT_SUPPORT` 逐格相等）；
  另有一组**性质测试 + 跨模块不变量测试**（端口组合全覆盖、诊断矩阵穷举、链接往返、
  六处节点集一致性），把历史单点修复提炼成对整类输入成立的性质，见 `tests/test_invariants.py`
- **可配节点集**：`TUIC_PORT` / `SS_PORT` 留空就不部署，防火墙规则同步跟着走
- **实战坑位**：`references/pitfalls.md` 记录了 50+ 个实际踩过的问题与根因，顶部是
  「症状速查」表 —— 拿着报错原文反查章节，不用从头读

## 快速开始

```bash
git clone <this-repo> && cd s-ui-proxy-skill
cp examples/deploy.env.example deploy.env
$EDITOR deploy.env

python scripts/check_dns.py --domain <域名> --ipv4 <IP>
python scripts/ssh_run.py -c "cat /etc/os-release | head -3; uname -m"
python scripts/ssh_run.py -f scripts/setup_base.sh
python scripts/ssh_run.py -f scripts/install_sui.sh
python scripts/deploy_nodes.py
python scripts/ssh_run.py -f scripts/verify_nodes.sh
python scripts/check_ports.py          # 从本机确认端口可达
python scripts/render_report.py -o .
# 多机维护时可通过 --env 指定配置文件（如 envs/us.env），--redact 输出脱敏报告
python scripts/render_report.py --env envs/us.env --redact -o .
```

依赖：Python 3.8+、`paramiko`、`openssl`。

## 目录结构

```
├── SKILL.md                          # 完整工作流（给 agent 读的）
├── scripts/
│   ├── check_dns.py                  # DNS 只读预检
│   ├── check_ports.py                # 端口体检（从本机探测）
│   ├── ssh_run.py                    # 通用 SSH 执行器
│   ├── sui_api.py                    # 面板 API 客户端
│   ├── setup_base.sh                 # 系统基线 + iptables + BBR
│   ├── install_sui.sh                # 安装 + ACME 证书 + DB 备份与 JSONB 自愈钩子
│   ├── deploy_nodes.py               # 创建入站 + 订阅用户
│   ├── rotate_port.py                # 一键换端口（含 Hy2 NAT 与 SS UDP 同步）
│   ├── verify_nodes.sh               # 端到端验证（15+ 项，含端口跳跃）
│   ├── bench_nodes.py                # 本机拨测：延迟 + 100MB 持续吞吐
│   └── render_report.py              # 交付文档生成（支持 --redact 脱敏）
├── references/
│   ├── pitfalls.md                   # 踩坑记录（每次部署都该看）
│   ├── sui-api.md                    # 面板 API 参考
│   ├── protocols-and-clients.md      # 协议选型与客户端兼容性
│   ├── install-env.md                # 安装参数、目录、升级
│   └── domain-and-dns.md             # 域名与 DNS 引导
├── tests/
│   ├── test_sui.py                   # 离线回归测试
│   ├── test_invariants.py            # 性质测试 + 跨模块不变量
│   └── test_dns.py
└── examples/deploy.env.example
```

## 端口会失效，要定期体检

端口不是配好就永久有效。同一台机器间隔 11 天：

| 端口 | 11-07 | 11-18 |
|---|---|---|
| 8443/tcp (AnyTLS) | 3/3 | 3/3 |
| 2083/udp (Hysteria2) | 3/3 | 3/3 |
| 2053/tcp (Reality) | 3/3 | **0/3，TCP 握手全超时** |

2053 失效时服务端仍在监听、iptables 也放行、日志里一条连接记录都没有 ——
纯粹是链路中间被阻断。这时候改协议、改证书、重装面板全是白费。

```bash
python scripts/check_ports.py                    # 体检
python scripts/rotate_port.py --node reality     # 换端口
python scripts/rotate_port.py --list             # 看候选池
```

体检会**同时查外部和服务端**，直接给结论。因为「端口被封」和「防火墙没放行」
从外部看都是超时，但前者要换端口、后者补一条 iptables 就好：

| 诊断 | 含义 | 动作 |
|---|---|---|
| 端口被封锁 | 服务端在听、防火墙也放行，但外部连不上 | 换端口 |
| 防火墙未放行 | 服务端在听，但 iptables 缺规则 | 补规则，几秒钟 |
| 服务未监听 | 没有进程在听 | `journalctl -u s-ui` |
| 需客户端验证 | UDP 端口，TCP 探测无意义 | `bench_nodes.py` |

失效端口记进 `deploy.env` 的 `DEAD_PORTS`，轮换时会自动跳过。

## 客户端兼容性

**这张表必须整张看** —— 只按一半选，会在两种"连不上"之间来回折腾。

| 客户端 / 内核 | AnyTLS | Hysteria2 | VLESS-Reality | Shadowsocks |
|---|:--:|:--:|:--:|:--:|
| sing-box ≥1.12（Hiddify / Karing / NekoBox） | 是 | 是 | 是 | 是 |
| mihomo / Clash Meta ≥1.19（Verge Rev / FlClash） | 是 | 是 | 是 | 是 |
| Xray 系（v2rayN / v2rayNG 默认内核） | 否 | 否 | 是 | 是 |
| Shadowrocket（≥2.2.65） | 是 | 是 | 是 | 是 |
| Surge | 否 | 是 | 否 | 是 |
| QuantumultX | 否 | 否 | 否 | 是 |

> 用 Xray 内核（v2rayN / v2rayNG 默认）的人只有 Reality 和 Shadowsocks 能用 ——
> 这不是节点坏了。

## 订阅地址

```
https://<域名>:2096/<subPath>/<subId>                 通用（base64）
https://<域名>:2096/<subPath>/<subId>?format=clash    Clash YAML
https://<域名>:2096/<subPath>/<subId>?format=json     sing-box JSON
```

把通用那条填给 Clash 会报 `cannot unmarshal !!str`。

## 测试

```bash
python -m unittest discover -s tests -v
```

不需要 VPS、不需要网络。

`TestDocs` 会拿文档去核对代码：所有 `§x.y` 引用必须在 `pitfalls.md` 里真实存在，
症状速查表每行指向的章节必须落地，README 的兼容性表必须与 `render_report.CLIENT_SUPPORT`
逐格相等。改代码忘了改文档，测试会红。

### 优化方法：极限施压式提示词的工程化版本

给这个 skill 提需求时不要直接用金句原版（「100x faster」「delete half」「formally prove」），
套这个公式：**数量级目标 + 防作弊红线 + 可执行验证器 + 收敛边界**，
并且先停在「基线测量 + 候选清单」阶段确认方向，再放行改代码循环验证。

- **数量级目标**：本仓没有热路径，要降的是 agent 上下文与排障轮次——
  happy path 只读 `SKILL.md` 执行契约 + 当前 Step，`pitfalls.md` 只读症状命中的那一节。
- **防作弊红线**：不得用 `lo` 自测冒充外部可达、不得编造实测数字、不得删错误处理凑行数、
  不得为让测试变绿放宽性质测试、不得悄改 CLI 与 `deploy.env` 契约（全文见 `SKILL.md` 执行契约）。
- **可执行验证器**：离线测试全集（单点回归 + 性质/不变量）、三层真机验证，拒收口头「已验证」。
- **收敛边界**：每次只收敛一个模块或一类缺陷（如一个不变量一组验证器），
  跑通全量离线测试再进下一项；审计明细见 `references/extreme-pressure-audit.md`。

## 从 3x-ui 迁移

3x-ui 只需 `systemctl stop x-ui`（数据完整保留），回退一条命令：

```bash
systemctl enable --now x-ui && systemctl disable --now s-ui
```

详见 `SKILL.md` 的「从 3x-ui 迁移」。

## 免责声明

本项目仅用于个人学习与网络技术研究。使用者应遵守所在地区的法律法规，
作者不对任何滥用行为负责。

## License

GPL-3.0
