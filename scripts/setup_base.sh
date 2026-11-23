#!/bin/bash
# ============================================================================
# 系统基线：时区 / 依赖 / iptables 白名单 / BBR
#
# 通过 `python scripts/ssh_run.py -f scripts/setup_base.sh` 执行。
# 所有参数从 deploy.env 注入的环境变量读取（ssh_run.py 会自动 export）。
#
# ⚠️ 本脚本不使用 UFW。
#    Debian 12+ 上 ufw 与 iptables-persistent / netfilter-persistent 互斥
#    （ufw 的包声明了 Breaks:），安装 ufw 会把 iptables-persistent 卸掉，
#    留下一套残缺规则，非常容易把自己锁在外面。直接用纯 iptables。
# ============================================================================
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive

# ---------------------------------------------------------------- 参数
SSH_PORT="${SSH_PORT:-22}"
PANEL_PORT="${PANEL_PORT:-46821}"
SUB_PORT="${SUB_PORT:-2096}"
# ⚠️ 全部避开 443：实测 443 被针对性干扰（Reality 认证失败、Hy2 timeout），
#    换到 2053/2083 立刻恢复。详见 references/pitfalls.md §1。
ANYTLS_PORT="${ANYTLS_PORT:-8443}"
# TUIC 留空 = 不开 UDP 端口（本机线路实测 TUIC 被限速到 0.2~0.4 Mbps，
# 见 references/pitfalls.md §6.8，默认不再部署，想开就显式给个端口号）
# 注意用的是 ${VAR-默认} 而不是 ${VAR:-默认}：带冒号的写法会把「显式留空」
# 当成未设置、又填回默认值，那就没法关掉了。
TUIC_PORT="${TUIC_PORT-}"
# Reality 留空 = 不部署（3 个 RTT，丢包线路上最慢；只要 Hy2+AnyTLS 时可以关掉）
REALITY_PORT="${REALITY_PORT-}"
HY2_PORT="${HY2_PORT:-2083}"
# Shadowsocks 端口。⚠️ SS 入站默认带 UDP relay，sing-box 会同时监听 tcp+udp，
# 只放行 tcp 会让 udp 那个 socket 白开着、静默丢包。留空 = 不部署 SS。
SS_PORT="${SS_PORT-}"
HY2_HOP_RANGE="${HY2_HOP_RANGE-58888:60888}"
ACME_PORT="${ACME_PORT:-80}"
# 1 = 屏蔽 IPv6，强制代理仅走 IPv4 出口（默认开启）
DISABLE_IPV6="${DISABLE_IPV6:-1}"
# 关 IPv6 前要先把 DNS 换成纯 IPv4，否则 IPv6 nameserver 会拖慢/中断解析
DNS_SERVERS="${DNS_SERVERS:-8.8.8.8 8.8.4.4 1.1.1.1}"

# 可选端口的规则片段 —— 空字符串就什么都不加，避免出现「端口没开却写了规则」
EXTRA_V4=""
[ -n "${HY2_HOP_RANGE}" ] && EXTRA_V4="${EXTRA_V4}-A INPUT -p udp -m udp --dport ${HY2_HOP_RANGE} -j ACCEPT
"
[ -n "${TUIC_PORT}" ] && EXTRA_V4="${EXTRA_V4}-A INPUT -p udp -m udp --dport ${TUIC_PORT} -j ACCEPT
"
if [ -n "${REALITY_PORT}" ]; then
  EXTRA_V4="${EXTRA_V4}-A INPUT -p tcp -m tcp --dport ${REALITY_PORT} -j ACCEPT
"
fi
if [ -n "${SS_PORT}" ]; then
  EXTRA_V4="${EXTRA_V4}-A INPUT -p tcp -m tcp --dport ${SS_PORT} -j ACCEPT
-A INPUT -p udp -m udp --dport ${SS_PORT} -j ACCEPT
"
fi
EXTRA_V4="${EXTRA_V4%$'\n'}"

NAT_HOP_RULE=""
[ -n "${HY2_HOP_RANGE}" ] && NAT_HOP_RULE="-A PREROUTING -p udp -m udp --dport ${HY2_HOP_RANGE} -j REDIRECT --to-ports ${HY2_PORT}"

echo "########## 参数 ##########"
cat <<EOF
SSH_PORT        = ${SSH_PORT}
ACME_PORT       = ${ACME_PORT}
PANEL_PORT      = ${PANEL_PORT}
SUB_PORT        = ${SUB_PORT}
ANYTLS_PORT     = ${ANYTLS_PORT} (tcp)
TUIC_PORT       = ${TUIC_PORT:-<未启用>} (udp)
REALITY_PORT    = ${REALITY_PORT:-<未启用>} (tcp)
HY2_PORT        = ${HY2_PORT} (udp)
SS_PORT         = ${SS_PORT:-<未启用>} (tcp+udp)
HY2_HOP_RANGE   = ${HY2_HOP_RANGE:-<未启用>} (udp)
DISABLE_IPV6    = ${DISABLE_IPV6} (1=屏蔽 IPv6，仅 IPv4 出口)
DNS_SERVERS     = ${DNS_SERVERS}
EOF

# ---------------------------------------------------------------- 1. 依赖
echo ""
echo "########## 1. 安装基础依赖 ##########"
apt-get update -y
# python3：本仓库的远端脚本（deploy_nodes / verify_nodes /
#   render_report 的采集段）全都用 python3 解析 JSON，最小化系统上可能没有，
#   所以在这里显式装上。
# binutils（提供 strings）：可选，只为排查协议字符串方便；
#   脚本本身不依赖它（用 grep -a 代替，见 references/pitfalls.md §1.4）。
apt-get install -y \
  sudo curl wget ca-certificates unzip socat cron tzdata jq sqlite3 \
  python3 binutils bc \
  iptables iptables-persistent netfilter-persistent

echo "########## 2. 设置时区 Asia/Shanghai ##########"
timedatectl set-timezone Asia/Shanghai 2>/dev/null \
  || ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime
date

# ---------------------------------------------------------------- 3. 防火墙
echo ""
echo "########## 3. 备份现有 iptables 规则（回滚用） ##########"
mkdir -p /root/.sui-skill
if command -v iptables-save >/dev/null 2>&1; then
  iptables-save > /root/.sui-skill/rules.v4.bak 2>/dev/null || true
  ip6tables-save > /root/.sui-skill/rules.v6.bak 2>/dev/null || true
else
  cp -f /etc/iptables/rules.v4 /root/.sui-skill/rules.v4.bak 2>/dev/null || true
  cp -f /etc/iptables/rules.v6 /root/.sui-skill/rules.v6.bak 2>/dev/null || true
fi
echo "已备份到 /root/.sui-skill/rules.v{4,6}.bak"

echo "########## 4. 写入 IPv4 规则 ##########"
cat > /etc/iptables/rules.v4 <<EOF
*filter
:INPUT DROP [0:0]
:FORWARD DROP [0:0]
:OUTPUT ACCEPT [0:0]
-A INPUT -i lo -j ACCEPT
-A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
-A INPUT -p icmp --icmp-type echo-request -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${SSH_PORT} -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${ACME_PORT} -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${ANYTLS_PORT} -j ACCEPT
-A INPUT -p udp -m udp --dport ${HY2_PORT} -j ACCEPT
${EXTRA_V4}
-A INPUT -p tcp -m tcp --dport ${SUB_PORT} -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${PANEL_PORT} -j ACCEPT
-A INPUT -m conntrack --ctstate INVALID -j DROP
COMMIT
*nat
:PREROUTING ACCEPT [0:0]
:INPUT ACCEPT [0:0]
:OUTPUT ACCEPT [0:0]
:POSTROUTING ACCEPT [0:0]
${NAT_HOP_RULE}
COMMIT
EOF

echo "########## 5. 写入 IPv6 规则 ##########"
if [ "${DISABLE_IPV6}" = "1" ]; then
  # 屏蔽 IPv6 时只保留最小规则集，业务端口一律不对 IPv6 开放
  cat > /etc/iptables/rules.v6 <<'EOF'
*filter
:INPUT DROP [0:0]
:FORWARD DROP [0:0]
:OUTPUT ACCEPT [0:0]
-A INPUT -i lo -j ACCEPT
-A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
-A INPUT -p ipv6-icmp -j ACCEPT
-A INPUT -m conntrack --ctstate INVALID -j DROP
COMMIT
EOF
  echo "  （DISABLE_IPV6=1：IPv6 只放行 lo / established / icmpv6）"
else
cat > /etc/iptables/rules.v6 <<EOF
*filter
:INPUT DROP [0:0]
:FORWARD DROP [0:0]
:OUTPUT ACCEPT [0:0]
-A INPUT -i lo -j ACCEPT
-A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
-A INPUT -p ipv6-icmp -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${SSH_PORT} -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${ACME_PORT} -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${ANYTLS_PORT} -j ACCEPT
-A INPUT -p udp -m udp --dport ${HY2_PORT} -j ACCEPT
${EXTRA_V4}
-A INPUT -p tcp -m tcp --dport ${SUB_PORT} -j ACCEPT
-A INPUT -p tcp -m tcp --dport ${PANEL_PORT} -j ACCEPT
-A INPUT -m conntrack --ctstate INVALID -j DROP
COMMIT
*nat
:PREROUTING ACCEPT [0:0]
:INPUT ACCEPT [0:0]
:OUTPUT ACCEPT [0:0]
:POSTROUTING ACCEPT [0:0]
${NAT_HOP_RULE}
COMMIT
EOF
fi

echo "########## 6. 应用规则（带 180 秒自动回滚保险） ##########"
# 万一规则写错把自己锁在外面，180 秒后自动恢复旧规则。
# 确认能正常登录后，执行： kill "$(cat /root/.sui-skill/fw_rollback.pid)"
if [ -s /root/.sui-skill/rules.v4.bak ]; then
  nohup sh -c "sleep 180; iptables-restore < /root/.sui-skill/rules.v4.bak 2>/dev/null; \
               ip6tables-restore < /root/.sui-skill/rules.v6.bak 2>/dev/null" \
        >/dev/null 2>&1 &
  echo $! > /root/.sui-skill/fw_rollback.pid
  echo "回滚定时器 PID: $(cat /root/.sui-skill/fw_rollback.pid)（180 秒后触发）"
else
  rm -f /root/.sui-skill/fw_rollback.pid
  echo "未检测到旧规则文件，跳过自动回滚定时器"
fi

iptables-restore < /etc/iptables/rules.v4
ip6tables-restore < /etc/iptables/rules.v6

echo "--- INPUT 链 ---"
iptables -S INPUT
echo "--- nat PREROUTING ---"
iptables -t nat -S PREROUTING

netfilter-persistent save >/dev/null 2>&1 && echo "规则已持久化"

# ---------------------------------------------------------------- 6.5 屏蔽 IPv6
if [ "${DISABLE_IPV6}" = "1" ]; then
  echo ""
  echo "########## 6.5 屏蔽 IPv6（强制代理仅走 IPv4 出口） ##########"

  # ⚠️ 必须先换 DNS：很多 VPS 的 resolv.conf 里混着 IPv6 nameserver，
  #    关掉 IPv6 后解析器会去尝试不可达的服务器，拖慢甚至中断 DNS。
  cp -aL /etc/resolv.conf /root/.sui-skill/resolv.conf.bak 2>/dev/null || true
  echo "--- 原 resolv.conf（已备份到 /root/.sui-skill/resolv.conf.bak）---"
  sed 's/^/    /' /etc/resolv.conf 2>/dev/null || true
  command -v chattr >/dev/null 2>&1 && chattr -i /etc/resolv.conf 2>/dev/null || true
  [ -L /etc/resolv.conf ] && rm -f /etc/resolv.conf
  {
    echo "# 由 s-ui-proxy-skill 写入：仅使用 IPv4 DNS（配合 IPv6 屏蔽）"
    for ns in ${DNS_SERVERS}; do echo "nameserver ${ns}"; done
  } > /etc/resolv.conf
  echo "--- 新 resolv.conf ---"
  sed 's/^/    /' /etc/resolv.conf
  command -v chattr >/dev/null 2>&1 && chattr +i /etc/resolv.conf 2>/dev/null \
    && echo "    已加 immutable 防覆盖" || true

  cat > /etc/sysctl.d/99-disable-ipv6.conf <<'EOF'
# 由 s-ui-proxy-skill 写入：屏蔽 IPv6，代理仅走 IPv4 出口
# 回滚：rm -f /etc/sysctl.d/99-disable-ipv6.conf && sysctl --system
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv6.conf.default.disable_ipv6 = 1
net.ipv6.conf.lo.disable_ipv6 = 1
EOF
  sysctl --system >/dev/null 2>&1
  sleep 1

  echo "--- 结果 ---"
  echo "    disable_ipv6 = $(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null)"
  ip -6 addr show scope global 2>/dev/null | grep inet6 | sed 's/^/    /' \
    || echo "    (无全局 IPv6 地址)"

  # 连通性自检，失败自动回滚，避免把机器搞成断网
  if ! curl -4 -s --max-time 10 -o /dev/null https://www.cloudflare.com/cdn-cgi/trace \
     || ! getent ahostsv4 www.apple.com >/dev/null 2>&1; then
    echo "    !! IPv4 / DNS 自检失败，回滚 IPv6 设置"
    rm -f /etc/sysctl.d/99-disable-ipv6.conf
    sysctl --system >/dev/null 2>&1
    chattr -i /etc/resolv.conf 2>/dev/null || true
    cp -a /root/.sui-skill/resolv.conf.bak /etc/resolv.conf 2>/dev/null || true
    echo "    已回滚。"
  else
    echo "    IPv4 出网与 DNS 正常。"
    echo "    出口 IPv4 : $(curl -4 -s --max-time 8 https://api.ipify.org 2>/dev/null)"
    echo "    出口 IPv6 : $(curl -6 -s --max-time 5 https://api64.ipify.org 2>/dev/null || echo '(已屏蔽)')"
  fi
fi

# ---------------------------------------------------------------- 7. BBR
echo ""
echo "########## 7. 开启 BBR + 内核调优 ##########"
# ⚠️ Debian 13 起 /etc/sysctl.conf 已废弃，用 /etc/sysctl.d/*.conf
cat > /etc/sysctl.d/99-network-tuning.conf <<'EOF'
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.ipv4.tcp_fastopen = 3
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.core.rmem_default = 1048576
net.core.wmem_default = 1048576
net.core.netdev_max_backlog = 16384
net.ipv4.udp_rmem_min = 16384
net.ipv4.udp_wmem_min = 16384
net.ipv4.tcp_rmem = 4096 87380 16777216
net.ipv4.tcp_wmem = 4096 65536 16777216
net.ipv4.tcp_notsent_lowat = 16384
fs.file-max = 1000000
# 跨境线路常见 PMTUD 黑洞：中途设备丢 ICMP frag-needed 时，大包会被静默丢弃，
# 表现是「握手卡 1~3 秒甚至超时」。开着探测能让内核自己把 MSS 降下来。
net.ipv4.tcp_mtu_probing = 1
# 空闲后不清零 cwnd：代理场景下连接是一阵一阵的，清空后每个新请求都要重新慢启动
net.ipv4.tcp_slow_start_after_idle = 0
EOF
sysctl --system >/dev/null 2>&1

echo "--- 拥塞控制 ---"
sysctl net.ipv4.tcp_congestion_control
sysctl net.core.default_qdisc
echo "--- 可用算法 ---"
sysctl net.ipv4.tcp_available_congestion_control

# ---------------------------------------------------------------- 7.5 日志上限
echo ""
echo "########## 7.5 限制 journal 大小 ##########"
# sing-box 的 info 日志会为每个连接记一行，长期跑下来很吃盘。
# 实测一台跑了 4 天的机器 journal 已涨到 499M（30G 盘占 16%）。
# 不设上限的话迟早撑满磁盘，而且这类问题不会立刻报错，只在 df 时才被发现。
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/99-size-limit.conf <<'EOF'
[Journal]
# 留 150M 足够排查近几天的问题；单文件 30M 便于轮转
SystemMaxUse=150M
SystemMaxFileSize=30M
RuntimeMaxUse=50M
EOF
systemctl restart systemd-journald 2>/dev/null || true
sleep 1
journalctl --vacuum-size=150M >/dev/null 2>&1 || true
echo "--- 当前 journal 占用 ---"
journalctl --disk-usage 2>/dev/null || true

# ---------------------------------------------------------------- 8. 校验
echo ""
echo "########## 8. 网卡与监听 ##########"
ip -brief addr
echo "--- 当前监听端口 ---"
ss -lntup | head -30 || true

echo ""
echo "########## BASE SETUP DONE ##########"
echo "提醒：确认 SSH 仍可登录后，执行下面这条关掉回滚定时器："
echo "  kill \$(cat /root/.sui-skill/fw_rollback.pid) 2>/dev/null"
