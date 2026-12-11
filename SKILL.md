---
name: s-ui-proxy-skill
description: 在全新 VPS 上部署 S-UI（sing-box 内核）面板与抗封锁代理节点（AnyTLS / Hysteria2 / VLESS-Reality / Shadowsocks 2022，可选 TUIC），覆盖非交互安装、Let's Encrypt 证书、iptables 白名单、BBR 调优、面板 API 建站、三格式订阅与端到端真机验证。当用户要求「搭梯子 / 部署机场节点 / 装 S-UI / 配 AnyTLS、Hysteria2、Reality、Shadowsocks / 照教程部署代理 / 自建科学上网 / 从 3x-ui 迁移到 S-UI」时使用。Deploy a censorship-resistant proxy stack (S-UI panel + sing-box, with AnyTLS, Hysteria2, VLESS-Reality and Shadowsocks 2022) on a fresh VPS with non-interactive install, ACME certs, iptables hardening and end-to-end verification.
metadata:
  description_zh: 在 VPS 上部署 S-UI（sing-box）面板与 AnyTLS / Hysteria2 / Reality / Shadowsocks 节点
  description_en: Deploy an S-UI (sing-box) panel with AnyTLS, Hysteria2, VLESS-Reality and Shadowsocks 2022 nodes
  version: 1.6.0
---

# S-UI 代理节点部署

## 用途

把一台**全新的 Linux VPS** 变成一套可用的代理服务：S-UI 管理面板 + **默认两个**代理协议节点
（Reality / Shadowsocks / TUIC 填了端口才部署），
并输出可直接导入客户端的分享链接与三格式订阅地址。

| 产物 | 说明 |
|---|---|
| S-UI 面板 | 随机路径 + 随机端口 + Let's Encrypt 证书（HTTPS），内嵌 sing-box |
| 节点 1：AnyTLS | TCP 8443，解决 TLS-in-TLS 指纹，自带连接复用 —— 实测 207ms，每个请求只付 1 个 RTT |
| 节点 2：Hysteria2 | UDP 2083，高丢包链路吞吐最强；**58888-60888 端口跳跃默认开**，抗单端口 UDP QoS |
| （按需）VLESS + Reality + Vision | TCP 2053，抗主动探测、不依赖自有域名；但 3 个 RTT，丢包线路上永远垫底。填 `REALITY_PORT` 才部署 |
| （按需）Shadowsocks 2022 | TCP 2087，客户端兼容面最广（Surge / QX / Xray 内核）。填 `SS_PORT` 才部署 |
| （按需）TUIC v5 | UDP 8443，实测被限速到 0.2~0.4 Mbps，基本不要开 —— 见下方「TUIC 默认关闭」 |
| 三条订阅 | 通用 base64 / Clash YAML / sing-box JSON，同一客户端身份天然合并 |
| 交付文档 | 面板凭据、节点参数、兼容性矩阵、防火墙、运维命令、实测数据 |

**为什么默认只留两个**：2026-11 在一台丢包 20% 的美国小鸡上实测，
AnyTLS / SS / Reality 三个 TCP 协议吞吐 8.1 / 8.3 / 9.8 Mbps —— 实现完全不同却几乎同值，
说明撞的是跨境路径的天花板，多留只是让订阅里多两个慢节点。
Hy2 吃带宽、AnyTLS 保「UDP 被封」的场景，这两个就覆盖了 95% 的用法。
详见 `references/pitfalls.md` §6.12；要加回 Reality / SS 就把对应端口填上重跑 `deploy_nodes.py`。

## 执行契约（先读这一节：基线 → 验证 → 才改动）

本 skill 用极限施压式提示词的**优化版公式**约束执行：
**数量级目标 + 防作弊红线 + 可执行验证器 + 收敛边界**（审计明细见 `references/extreme-pressure-audit.md`）。
这里的数量级目标不是网速幻觉，而是**上下文与排障轮次降一个量级**：
happy path 只读本节 + 当前 Step；`pitfalls.md` 先看开头症状速查、命中哪节只读哪节，
禁止默认通读全文（1300+ 行）。

### 阶段门（每门通过再进下一门）

| 门 | 必须先拿到 | 未过时 |
|---|---|---|
| G0 基线 | `check_dns.py` 通过；SSH 探测回读（发行版/架构/面板是否已装）；`deploy.env` 端口集与可选节点清单 | 先修诊断项，不写远端任何东西 |
| G1 破坏性操作前 | 说明将改什么 + 回滚方式（防火墙 180 秒回滚、DB 备份），破坏性操作取得用户确认（见约束 19） | 停下汇报，不自动执行 |
| G2 每步回读 | setup/install/deploy 每步回读校验（见各 Step），不假定命令成功 | 停在该步按症状表定位 |
| G3 交付前 | `verify_nodes.sh`（服务端层）+ `check_ports.py`（外部层）+ 本机真机拨测（客户端层）三层齐全 | 缺哪层就明说哪层未验证，不许写「已验证」一笔带过 |

### 防作弊红线（违反任意一条都算失败）

1. 不得用 VPS 本机 `lo` 自测冒充外部可达；不得跳过真机拨测就报告吞吐结论。
2. 不得编造实测数字：没有 `measured.json` 就省略实测一节（`render_report.py` 已内置此行为，别绕过）。
3. 不得为了「简化/省行数」删错误处理、回滚、凭据合并、边界校验。
4. 不得为了让测试变绿而放宽性质测试；跑出反例先保留反例证据，再修代码（见 `tests/test_invariants.py`）。
5. 不得输出没有命令输出支撑的「已验证 / 已修复」；结论必须能指到某一层验证的结果。
6. 不得悄悄改公开契约：脚本 CLI（`--env` / `--redact` / `--dry-run`）、`deploy.env` 键名与留空语义、三格式订阅、客户端 config 键名。

### 承重不变量（跨模块默认成立、但必须有代码或测试兜底）

1. **端口合法且同传输层唯一**：已启用节点端口须在 1-65535、同 TCP（或同 UDP）内不重复；
   Shadowsocks 同时占 TCP+UDP 两个命名空间。`deploy_nodes.node_specs()` 入口校验 + `TestNodeSpecValidation`。
2. **443 只作显式覆盖**：默认值、轮换候选池、示例配置永不含 443；用户显式填 443 才放行（见下方第一条原则）。
   `TestCrossModuleInvariants.test_no_443_in_defaults_pools_or_example`。
3. **可选节点开⇔全链路出现、关⇔全链路消失**：入站、TLS 对象、防火墙规则、客户端 `config` 键、报告行必须同生同灭，
   多写一个客户端键会在订阅里生成死节点（§3.11）。
4. **六处节点集/传输层一致**：`node_specs`、`check_ports.PORT_SPECS`、`rotate_port.NODE_MAP`、
   `render_report.PROTO_META`、`setup_base.sh`、`verify_nodes.sh` 覆盖同一节点集，传输层判定一致。
   `TestCrossModuleInvariants`。
5. **分享链接可往返**：`build_link` 产出的链接能被 `link_params` 原样解析；Hy2 的 `mport` 只在给了跳跃范围时出现（§6.10）。
6. **凭据合并与脱敏幂等**：`merge_client_config` 不覆盖已有凭据且重复合并无变化；`redact_data` 不改原件、输出不含明文秘密。
7. **诊断不越界断言**：TCP 为 OPEN 必判「正常」；UDP 永不判「正常/端口被封锁」，只给「需客户端验证」（§1.5）。
8. **文档即契约**：README 与本文件的兼容性表必须与 `CLIENT_SUPPORT` 逐格一致，所有 § 引用必须能落到真实章节。
   `tests/test_sui.py:TestDocs` + `tests/test_invariants.py:TestDocInvariants`。

离线验证入口（不需要 VPS）：

```bash
python -m unittest discover -s tests -v
```

## 何时使用

- 用户给了 VPS 凭据，要求搭代理、部署节点、"搭梯子"、自建科学上网
- 用户要求安装 / 配置 S-UI、sing-box、AnyTLS、Hysteria2、TUIC、Reality、Shadowsocks
- 用户想把 3x-ui / x-ui 换成 sing-box 系面板
- 用户提供一份代理部署教程并要求照着做
- 用户要求为已有面板新增节点、排查节点连不上

**不适用**：客户端软件界面操作、纯 DNS 分流规则、商业机场选购。

## ⚠️ 第一条原则：避开 443

**这不是偏好，是实测结论。** 2026-11 实测数据：

| 节点 | 结果 |
|---|---|
| VLESS-Reality @ **443**/TCP | `REALITY authentication failed` |
| Hysteria2 @ **443**/UDP | 全部 `context deadline exceeded` |
| Shadowsocks @ 2087/TCP | 3/3 通过（无 TLS 握手，受 443 干扰影响最小） |

同一 VPS 对 443 未认证握手能拿到上游真证书，说明服务端没问题，是链路在干扰 443；
Reality 换 2053、Hy2 换 2083 后立刻 3/3 全通。所以本 skill 默认端口全部避开 443：
AnyTLS 8443/TCP、Hysteria2 2083/UDP、Reality 2053/TCP、Shadowsocks 2087/TCP。
用户说「节点突然不能用了」时**先做对照实验**（换端口重试），别先怀疑协议或重装面板。详见 §1。

## TUIC 默认关闭

2026-11 实测：TUIC 能连、能认证、延迟正常，但吞吐只有 **0.2~0.4 Mbps**。
换端口、换客户端（mihomo → sing-box 官方）都一样慢，服务端日志同秒转发、
`UdpRcvbufErrors` 增量为 0 —— 不是端口被封、不是客户端、不是服务端卡住。
同机 Hy2 能跑 78 Mbps 也**不是混淆的功劳**（其入站根本没配 `obfs`）；
更可能是 TUIC 的会话模型触发了路径 QoS，机制没有定论。
**别把「TUIC 慢」简化成「明文 QUIC 都被限速」**，否则排查方向全错（§6.8）。

所以默认**不部署 TUIC**；补位用 Shadowsocks 2022（兼容面最广，价值在兼容兜底，
不是速度 —— 实测 402ms，比 AnyTLS 慢一倍多，见 §1.6）。
用户明确要 TUIC 时先告知上述结论，再填 `TUIC_PORT`。

## 端口跳跃默认开

Hysteria2 的监听端口是固定的 2083，而 UDP 限速通常是**按单端口**做的 ——
TUIC 就是这么死的。所以 `setup_base.sh` 默认把 **58888-60888/udp**
REDIRECT 到 2083，真掉速时客户端换个端口就能绕开，比换协议便宜得多。

- 服务端：nat 表 `REDIRECT` + filter 表 `ACCEPT`，`netfilter-persistent save` 持久化
- 客户端：订阅里**不带**这段，要手动加一次 —— mihomo `ports: 58888-60888`，
  sing-box `server_ports: ["58888:60888"]`
- 代价：实测为零（固定端口 198ms/78.4Mbps，跳端口 207ms/77.4Mbps）

细节和验证方法见 `references/pitfalls.md` §6.10。

## 前置条件

1. VPS 公网 IP、SSH 端口、用户名、密码或密钥
2. 一个指向 VPS 的完整域名（面板、证书、订阅都要用）；没有时按 `references/domain-and-dns.md` 引导
3. 期望的面板端口 / 订阅端口（未指定则默认面板 46821、订阅 2096）

## 工作流

按顺序执行，**每一步验证通过再进入下一步**。

### 准备向导 · 域名与 DNS

先确认用户是否已有域名和 DNS 权限。没有则读 `references/domain-and-dns.md`，
引导免费域名申请 → Cloudflare 可选接入 → NS 激活 → A 记录指向 VPS（**灰云**）。

注册验证由用户在官方页面完成；不要索取验证码，不要把账号注册说成全自动步骤。

```bash
python scripts/check_dns.py --domain us.example.com --ipv4 203.0.113.10
```

预检不修改 DNS、不读 deploy.env。默认要求无 AAAA（否则代理出口会变 IPv6）。
退出码非零时先解决诊断问题再继续。

### Step 0 · 准备参数

```bash
cp examples/deploy.env.example deploy.env
$EDITOR deploy.env
```

所有脚本都从 `deploy.env`（或同名环境变量）读配置。
管理多台 VPS 时，可以把配置分开放进 `envs/`（已在 `.gitignore` 中排除），
再通过 `--env envs/us.env` 或环境变量 `SUI_ENV=envs/us.env` 指定（`ssh_run.py`、`sui_api.py`、
`deploy_nodes.py`、`check_ports.py`、`rotate_port.py`、`render_report.py` 均支持 `--env`）。
**行内注释会被正确剥离**（`ANYTLS_PORT=8443  # TCP` 解析为 `8443`），可以放心加注释。

### Step 1 · 探测环境

```bash
python scripts/ssh_run.py -c "cat /etc/os-release | head -3; uname -m; free -m | head -2; df -h / | tail -1"
python scripts/ssh_run.py -c "systemctl is-active s-ui 2>/dev/null || echo 's-ui not installed'"
```

记录：发行版（影响防火墙方案）、架构（影响二进制选择）、内存。

### Step 2 · 系统基线

```bash
python scripts/ssh_run.py -f scripts/setup_base.sh
```

五件事：设时区 → 装依赖 → iptables 白名单 → 屏蔽 IPv6（可选）→ 启用 BBR + 网络缓冲区与 journald 上限。

脚本应用新防火墙规则前会建立 180 秒自动回滚定时器（`fw_rollback.pid`）。
跑完后立即确认 SSH 仍能连上，然后删掉回滚定时器，避免 3 分钟后把旧规则还原回来：

```bash
python scripts/ssh_run.py -c 'kill "$(cat /root/.sui-skill/fw_rollback.pid)" 2>/dev/null || true'
```

⚠️ **不要用 UFW**：Debian 12+ 上 `ufw` 与 `iptables-persistent` 互斥，
装了会把后者卸掉并留下残缺规则。用纯 iptables。

IPv6 默认屏蔽（`DISABLE_IPV6=1`）：sing-box 的域名解析会优先拿 AAAA，
VPS 有 IPv6 时代理出口就变 IPv6，容易被针对性封锁。脚本会先把 DNS 换成纯 IPv4
再关 IPv6，并做一次自检，失败自动回滚。

### Step 3 · 安装面板 + 申请证书

```bash
python scripts/ssh_run.py -f scripts/install_sui.sh
```

**不走官方 install.sh**（它是交互式的，问语言、端口、路径、账号）。
本脚本改成「下 release 包 → 解压 → 改 DB 里的 settings → 重启」，每步可回读校验。

自动完成：
1. 下载 `s-ui-linux-<arch>.tar.gz` 并解压到 `/usr/local/s-ui`
2. 首次启动生成 `db/s-ui.db`（默认端口可能冲突，起不来是正常的）
3. 直接改 settings 表：面板端口/路径、订阅端口/路径、时区、订阅格式开关
4. acme.sh 申请 Let's Encrypt 证书，写入面板与订阅的 HTTPS 配置（复用旧证书时也会自动修正 `reloadcmd` 为 `systemctl restart s-ui`）
5. 重启并改掉默认的 `admin/admin`
6. 写入每日 WAL DB 备份 cron 与 SQLite ≥3.45 JSONB 自愈钩子（`sui-fix-inbounds.sh`，见 `pitfalls §2.10`）

结果落在 `/usr/local/s-ui/install-result.env`，脚本会打印。

### Step 4 · 创建节点

```bash
python scripts/deploy_nodes.py
```

幂等：已存在的 TLS 对象 / 入站 / 用户会跳过，不会重复创建或覆盖凭据。

**绑多个入站时保存会失败，脚本已内置兜底**：s-ui 1.6.7 的内嵌 SQLite（3.49.1）把
`clients.inbounds` 的数组 BLOB 误判成 JSONB，面板自己的 `json_each()` 报 `malformed JSON`
（详见 `pitfalls §3.12`）。`save_client_with_fallback()` 会自动改成「先用 1 个入站落库
→ `sqlite3` 直写完整数组 → 重启核心」，随后 `ensure_client_links()` 按入站重建
`clients.links` —— **这一步不能省**：base64 订阅只认 links，不重建的话 v2rayN 里
只刷得出第一个节点（Clash / sing-box 两种格式是动态生成的，所以看着是好的）。
脚本既是本地编排器也是远端执行体 —— 本地跑时把自己上传到 VPS 再以 `--local` 执行，
所有 API 调用都在 VPS 本机完成。

创建内容：
- TLS 对象：域名证书（LE）必有；`reality-<域名>` 只在部署 Reality 时创建；
  `tuic-<域名>` 只在部署 TUIC 时创建（**必须带 alpn h3**）
- 入站：**默认只有 AnyTLS + Hysteria2**；填了 `REALITY_PORT` / `SS_PORT` / `TUIC_PORT`
  才追加对应节点。全部带 `addrs` 与 `out_json`。
  Shadowsocks 的 `method` / `password` 放在入站**顶层**，不是 `options`（见 pitfalls §3.10）
- 1 个订阅用户，一个身份绑定全部入站（S-UI 天然一条订阅出全部节点，不需要合并脚本）

节点集完全可配：`REALITY_PORT` / `SS_PORT` / `TUIC_PORT` 不填（或留空）就不生成对应节点
（客户端 `config` 里对应的键也不会写 —— 多写一条会在订阅里生成死节点），
`setup_base.sh` 的防火墙规则也跟着走 —— 不会出现「建了节点但端口没开」的半成品。
已经部署过的机器要增减节点，改完 `deploy.env` 重跑本脚本即可（幂等，新增协议凭据会自动合并进客户端配置）；
多余的入站可在面板删除或调 `sui_api.del_inbound("<tag>")`，并同步清理 `clients.config`（见 `pitfalls §3.11`）。

Reality 密钥对用 `openssl genpkey -algorithm X25519` 生成，
取 PKCS8/SPKI DER 的末 32 字节转 base64url —— 与 Xray 的 `privateKey` 格式一致。

### Step 5 · 端到端验证

```bash
python scripts/ssh_run.py -f scripts/verify_nodes.sh
```

检查 15+ 项：服务状态、各节点端口监听（SS 的 tcp+udp 两个都查）、
每个入站的 users 注入、SS 的 method 与 psk 字节数、TUIC 的 alpn（有才查）、
三格式订阅可读、Clash YAML 含 `udp: true`、订阅响应头、证书有效期。

⚠️ **这个脚本验证不了防火墙**：VPS 访问自己走 `lo`，不经过 INPUT 链。
外部可达性必须从本机用真实客户端拨号，或对每个端口做外部 TCP 探测。

### Step 6 · 本机真机拨测（必做）

在**本机**（中国大陆）用真实客户端逐个节点拨号，这是唯一能同时验证
DNS、防火墙、证书、协议配置的方法。

```bash
# 有 mihomo 可执行文件的话，一条命令跑完延迟 + 100MB 持续吞吐
python scripts/bench_nodes.py \
    --sub "https://<域名>:2096/<subPath>/<subId>?format=clash" \
    --mihomo /path/to/mihomo

# 只想快速看连通性（不跑吞吐）
python scripts/bench_nodes.py --sub ... --mihomo ... --size 0
```

脚本会把订阅里的每个节点切一遍，输出延迟样本和 100MB 整包吞吐。
**必须跑满大文件**：6 秒窗口量到的是 TCP 慢启动，会把带宽低估 3~4 倍。

判据：出口 IP 等于 VPS 公网 IP 即为通过。**延迟排序看三次是否一致，
吞吐只看量级不看排名**（同节点三次能差一倍）。

### Step 7 · 输出交付文档

```bash
python scripts/render_report.py -o .
# 需要脱敏版用于外发或排查时：
python scripts/render_report.py --redact -o .

# 之后定期体检，端口失效就轮换
python scripts/check_ports.py
python scripts/rotate_port.py --node <节点>
```

生成 `VPS-<域名>-部署信息.md` 与 `.html`（带复制按钮），数据全部来自实测回读；加 `--redact` 会生成隐藏密码、路径与分享链接凭据的 `.redacted` 副本。

**兼容性矩阵必须整张给出**，不能只写一行：

| 客户端 / 内核 | AnyTLS | Hysteria2 | VLESS-Reality | Shadowsocks |
|---|:--:|:--:|:--:|:--:|
| sing-box ≥1.12（Hiddify / Karing / NekoBox） | 是 | 是 | 是 | 是 |
| mihomo / Clash Meta ≥1.19（Verge Rev / FlClash） | 是 | 是 | 是 | 是 |
| Xray 系（v2rayN / v2rayNG 默认内核） | 否 | 否 | 是 | 是 |
| Shadowrocket（≥2.2.65） | 是 | 是 | 是 | 是 |
| Surge | 否 | 是 | 否 | 是 |
| QuantumultX | 否 | 否 | 否 | 是 |

（这张表由 `render_report.py` 按**实际入站类型**动态生成，加协议不用改渲染代码。）

只写一半的话，用 Xray 内核的人会以为节点全挂了。详见 `references/pitfalls.md` §6。

### Step 8 · 端口维护

**端口不是配好就永久有效。** 实测同一台机器间隔 11 天：

| 端口 | 11-07 | 11-18 |
|---|---|---|
| 8443/tcp (AnyTLS) | 3/3 | 3/3 |
| 2083/udp (Hysteria2) | 3/3 | 3/3 |
| 2053/tcp (Reality) | 3/3 | **0/3，TCP 握手全超时** |

2053 失效时服务端仍在监听、iptables 也放行、日志里连一条连接记录都没有 ——
纯粹是链路中间被阻断。这时改协议、改证书、重装面板全是白费。

```bash
python scripts/check_ports.py                 # 体检（必须在本机跑）
python scripts/check_ports.py --no-ssh        # 只做外部探测，不依赖 paramiko
python scripts/rotate_port.py --node reality  # 换端口（换完自动从外部验证）
python scripts/rotate_port.py --list          # 看候选池
```

**体检会同时查外部和内部，直接给结论** —— 因为「端口被封」和「防火墙没放行」
从外部看都是超时，但处理方式完全不同：

| 诊断列 | 含义 | 动作 |
|---|---|---|
| 正常 | 外部可连 | — |
| **端口被封锁** | 服务端在听、防火墙也放行，但外部连不上 | 换端口（动配置） |
| **防火墙未放行** | 服务端在听，但 iptables 缺规则 | 补一条规则，**几秒钟的事** |
| 服务未监听 | 没有进程在听 | `journalctl -u s-ui` |
| 需客户端验证 | UDP 端口，TCP 探测无意义 | `bench_nodes.py` 量吞吐 |

只做外部探测（`--no-ssh`）的话，后两者会被混成一个"连不上"，容易白折腾一轮。

**失效端口要记账**：写进 `deploy.env` 的 `DEAD_PORTS`（逗号分隔），
`rotate_port.py` 自动跳过。被封的端口在服务端看起来完全正常，脚本判断不了，只能人工维护。

### Step 9 · 定期运维检查（长期）

部署完不是结束。这三件事**不会报错，只会在某天突然变成事故**：

```bash
# 1. 端口还活着吗
python scripts/check_ports.py

# 2. 磁盘会被 journal 吃满吗（sing-box 每个连接记一行日志）
journalctl --disk-usage
df -h /

# 3. 面板 DB 有备份吗
ls -lh /root/backups/s-ui/ | tail -3
crontab -l | grep sui-backup
```

`setup_base.sh` 已内置 journal 上限（150M），`install_sui.sh` 已内置每日 DB 备份
（04:17，保留 7 天）和 SQLite ≥3.45 JSONB 自愈钩子（`/usr/local/bin/sui-fix-inbounds.sh`，见 `pitfalls §2.10`）。
但如果是从旧面板迁移或早期脚本部署的机器，这几项需要手工确认一次。

**防火墙审计**（迁移场景必做）：

```bash
iptables -L INPUT -n --line-numbers | head -8
```

如果有**无条件的** `ACCEPT all`（不带 `-i` / `-p`），说明 `policy DROP` 已失效，
所有端口对外裸奔。安全的改法见 `references/pitfalls.md` §5.2 ——
核心是**先架 5 分钟自动回滚，再删规则，最后从外部验证**。

## 关键约束

1. **所有节点避开 443**（见上）。用户坚持要 443 时，先做对照实验说明风险。
2. **端口有生命周期**。配好不等于永久有效，定期 `check_ports.py` 体检，
   失效就 `rotate_port.py` 换，并把旧端口记进 `DEAD_PORTS`。
3. **排查"连不上"先分层**：TCP 超时＝端口被阻断（换端口）；
   TCP 通但协议报错＝配置或协议问题（别换端口）。
4. **TUIC 默认不部署**：实测在部分线路上被限速到 0.2~0.4 Mbps，换端口换客户端都一样
   （pitfalls §6.8）。要开就把 `TUIC_PORT` 填上，且**必须用独立 TLS 对象带 `alpn:["h3"]`**，
   与 AnyTLS 共用会报 `tls: server did not select an ALPN protocol`。
5. **保存 clients 必须带 `"links":[]` 和 `inbounds`**，否则报
   `save: unexpected end of JSON input`（Go 侧对 nil 做 Unmarshal，报错完全误导）。
6. **`GET /api/clients` 不返回 `config`**，edit 前必须从 DB 补全，否则凭据被清空，
   随后报 `converting NULL to string is unsupported`。
7. **改 `webPort` / `webPath` / `webCertFile` 后必须 `systemctl restart s-ui`** ——
   S-UI 不会自动重启，settings 已经写进 DB 了，极易误判成"改了没生效"。
8. **前端 API 必须带 `Origin` 头**，否则 CSRF 拦成 403 且响应体为空。
9. **访问面板要用域名**（或 `curl --resolve` 钉到 127.0.0.1）。直接用 127.0.0.1 会因
   SNI 不匹配被拒：`tls: unrecognized server name`。
10. **不要删 `/root/cert/`** —— 面板、订阅、AnyTLS、Hysteria2 共用（SS 和 Reality 不用）。
11. **新增入站 sing-box 会自动热加载**，不需要重启；但改面板自身的端口/路径要重启。
12. **不要用 `pkill -f` / `pgrep -f` 匹配自己的脚本**（会匹配到脚本自身命令行导致自杀）。
13. **删入站要连 `clients.config` 一起清**，否则订阅里继续生成死节点（pitfalls §3.11）。
   删入站的 `del` 传的是 **tag 字符串**，不是 id（pitfalls §3.5）。
14. **SS2022 的客户端 config 键是 `shadowsocks16`**，服务端 `options` 必须同时有
   `method` 和 `password`，否则核心整个起不来（pitfalls §6.9）。
15. **端口跳跃的客户端配置订阅不会带**：服务端 REDIRECT 一段 UDP 端口只是准备好，
   客户端还得手动加 `ports`（mihomo）/ `server_ports`（sing-box）才生效（pitfalls §6.10）。
16. **不要部署 naive 入站**：S-UI 会把它写进 sing-box JSON 订阅，而官方 sing-box
   客户端没编译 `with_naive_outbound`，遇到 `type: naive` **整份订阅报错**（pitfalls §6.11）。
17. **测吞吐必须跑满大文件**：6 秒窗口量到的是 TCP 慢启动，会把带宽低估 3~4 倍
   （20~26 Mbps vs 实际的 53~108 Mbps）。而且吞吐波动大于节点之间的差异，
   **选节点只看延迟，别看吞吐**（§1.6）。
18. **journal 和 DB 备份不是可选项**。sing-box 每个连接记一行日志，无上限会吃满磁盘；
    `s-ui.db` 丢了要整个重配。新装的机器脚本会带上，迁移过来的机器要手工确认。
19. 涉及删除、覆盖、改端口等破坏性操作前，先向用户说明并取得确认。
20. **绑 ≥2 个入站的用户无法通过面板 API 保存**（`malformed JSON`）：s-ui 1.6.7 的内嵌 SQLite ≥3.45
   把 `clients.inbounds` 的数组 BLOB 误判成 JSONB。`deploy_nodes.py` 已内置兜底（先用 1 个入站存进去，
   再 `sqlite3` 直写完整数组）。副作用是**面板里点「编辑」该用户仍会报同一个错** —— 交付文档必须写明，
   改凭据/流量走脚本。详见 `pitfalls §3.12`。
21. **端口先过校验再建站**：`node_specs()` 拒绝越界（不在 1-65535）与同传输层重复的端口，报错直接指名冲突的两个节点。
    Shadowsocks 占 TCP+UDP 双栈，SS 与任一 TCP/UDP 节点同号都算冲突。显式填 443 仍放行（用户知情覆盖）。

## 排查入口

用户说「连不上 / 很慢 / 突然不能用了」时，**先查症状速查表**，不要从头读文档：

```
references/pitfalls.md  →  开头的「症状速查」表格
```

那张表把 20+ 个实际踩过的问题按「你看到的报错」索引到具体章节。
按层定位：服务端在跑？端口通？协议握手成功？（三层验证见 pitfalls §7.1）

三条最常命中的：

| 症状 | 先做什么 |
|---|---|
| 能连但极慢（几百 KB/s） | 换端口做对照实验；QUIC 系节点换 TCP 系验证（pitfalls §6.8） |
| 全部节点突然不通 | 换端口重试 —— 大概率是端口被干扰，不是协议失效（§1.1） |
| 某个端口昨天还好今天全超时 | 端口被逐步封锁，`check_ports.py` 确认后轮换（§1.5） |
| 只有一个节点连不上 | 先问客户端内核，再看兼容性矩阵（§6.1） |

**不要一上来就重装面板或换协议。** 先做对照实验定位层次。

## 参考资料

按需加载，不要一次性全读：

| 文件 | 何时读 |
|---|---|
| `references/pitfalls.md` | 先看开头的「症状速查」表，命中哪节只读哪节，**禁止默认通读全文** |
| `references/extreme-pressure-audit.md` | 改 skill 本身（代码/测试/文档）时读：基线、承重不变量与验证器的对应关系 |
| `references/sui-api.md` | 需要直接调面板 API 时（两套 API、鉴权、对象结构、del 语义） |
| `references/protocols-and-clients.md` | 选协议、排查"某客户端连不上"、写兼容性矩阵时 |
| `references/install-env.md` | 需要自定义安装参数（版本、端口、证书路径）时 |
| `references/domain-and-dns.md` | 未准备域名、接入 Cloudflare、DNS 预检失败时 |

## 脚本清单

| 脚本 | 作用 |
|---|---|
| `scripts/check_dns.py` | 只读检查公共 DNS 的 A/AAAA 是否符合预期 |
| `scripts/check_ports.py` | **从本机**探测各端口可达性（端口会失效，需定期跑） |
| `scripts/ssh_run.py` | 通用 SSH 执行器（跑单条命令或整个脚本，自动注入 deploy.env） |
| `scripts/sui_api.py` | 面板 API 客户端（Cookie 认证 + Origin 头；也可当 CLI 用） |
| `scripts/setup_base.sh` | 系统基线：时区、依赖、iptables 白名单、屏蔽 IPv6、BBR |
| `scripts/install_sui.sh` | 非交互安装 S-UI + ACME 证书 + 改默认密码 + DB 备份与 JSONB 自愈钩子 |
| `scripts/deploy_nodes.py` | 创建入站 + 订阅用户（幂等；默认 2 个节点 AnyTLS+Hy2，其余按需；多入站保存失败时自动 DB 直写兜底并重建分享链接） |
| `scripts/rotate_port.py` | 一键给节点换端口（改入站 + 放行防火墙 + 同步 Hy2 NAT + 验证监听） |
| `scripts/verify_nodes.sh` | 端到端验证（15+ 项检查，含端口跳跃规则；明确标注验证不了防火墙） |
| `scripts/bench_nodes.py` | 本机真机拨测：按订阅逐个节点量延迟 + 100MB 持续吞吐 |
| `scripts/render_report.py` | 生成交付文档 `.md` / `.html`（支持 `--env` 与 `--redact` 脱敏输出） |

> `render_report.py` 会读根目录的 `measured.json`（gitignored）生成「实测记录」一节。
> 没有这个文件就整节省略 —— 宁可少写一节，也不要编造吞吐数字。
> `measured.json` 里的数字由 `bench_nodes.py` 产出。

### 典型执行顺序

```bash
cp examples/deploy.env.example deploy.env && $EDITOR deploy.env

python scripts/check_dns.py --domain <域名> --ipv4 <IP>
python scripts/ssh_run.py -c "cat /etc/os-release | head -3; uname -m"
python scripts/ssh_run.py -f scripts/setup_base.sh
python scripts/ssh_run.py -f scripts/install_sui.sh
python scripts/deploy_nodes.py
python scripts/ssh_run.py -f scripts/verify_nodes.sh
# 本机用真实客户端逐个节点拨测
python scripts/render_report.py -o .

# 之后定期体检，端口失效就轮换
python scripts/check_ports.py
python scripts/rotate_port.py --node <节点>
```

## 从 3x-ui 迁移

1. **先备份**：`cp /etc/x-ui/x-ui.db /root/backup-3x-ui-$(date +%Y%m%d-%H%M)/`，
   连同 `/root/cert` 与 `iptables-save` 一起。
2. 装 S-UI 时先用**不冲突的端口**（面板 2095、订阅 2097），验证面板能起。
3. `deploy_nodes.py` 会避开 3x-ui 已占用的端口；确认新节点可用后再停 3x-ui：
   `systemctl disable --now x-ui`
4. 确认 `acme.sh` 续期重载命令已更新为 `systemctl restart s-ui`（`install_sui.sh` 会自动更新，见 `pitfalls §4.3`）。
5. 把 S-UI 的端口改回正式值，`systemctl restart s-ui`。
6. 回退只需：`systemctl enable --now x-ui && systemctl disable --now s-ui`。

## 风格要求

- 全程**边做边验证**，每步都回读确认，不要"发完命令就假定成功"。
- 所有凭据最终必须落到交付文档里，不要让用户去面板里自己找。
- 遇到与教程不一致的地方，**按实际系统版本修正并在文档里说明差异**。
- 排查问题先做对照实验（换端口、换客户端、换网络），不要凭猜测改配置。
