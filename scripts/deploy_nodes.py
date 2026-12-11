#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""在 S-UI 上创建入站与订阅用户。

**默认只部署两个**（覆盖 95% 的场景），全部避开 443（实测 443 被针对性干扰，详见 pitfalls §1）：

    AnyTLS + TLS      8443/tcp   解决 TLS-in-TLS 指纹，自带连接复用，1 个 RTT
    Hysteria2         2083/udp   高丢包链路吞吐最好（实测 51.8 vs TCP 系 8~10 Mbps）

其余三个都是**按需开启**，deploy.env 里填了端口才部署：

    VLESS+Reality     2053/tcp   抗主动探测、不依赖自有域名；但 3 个 RTT，丢包线路上垫底
    Shadowsocks 2022  2087/tcp   客户端兼容面最广（Surge / QX / Xray 内核）
    TUIC v5           8443/udp   实测被限速到 0.2~0.4 Mbps，基本不要开（pitfalls §6.8）

为什么默认只留两个：2026-11 在丢包 20% 的美国小鸡上实测，AnyTLS / SS / Reality
三个 TCP 协议吞吐 8.1 / 8.3 / 9.8 Mbps —— 实现完全不同却几乎同值，说明撞的是
跨境路径的天花板，多留只是让订阅里多两个慢节点（pitfalls §6.12）。

用法：
    python scripts/deploy_nodes.py              # 本地跑，自动上传到 VPS 执行
    python scripts/deploy_nodes.py --local      # 已在 VPS 上时直接执行
    python scripts/deploy_nodes.py --dry-run    # 只打印将要创建的内容

设计说明：
    脚本自身既是「本地编排器」也是「远端执行体」。本地跑时通过 SSH 把自己上传到
    VPS 再以 --local 执行 —— 这样所有面板 API 调用都在 127.0.0.1 上完成，
    不用操心 SNI / DNS / 防火墙 / 证书域名匹配。
"""
from __future__ import annotations

import argparse
import base64
import os
import subprocess
import sys
import uuid as uuidlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

SUI_DB = "/usr/local/s-ui/db/s-ui.db"

# node_specs() 的进程内缓存，见该函数的 docstring
_SPEC_CACHE = {}


# ---------------------------------------------------------------- 小工具

def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def gen_x25519() -> tuple:
    """生成 Reality 用的 x25519 密钥对，返回 (私钥, 公钥)，均为 base64url 无填充。

    走 openssl 而不是纯 Python：VPS 上一定有 openssl，cryptography 库不一定装。
    X25519 的 PKCS8 私钥 DER 固定 48 字节、SPKI 公钥 DER 固定 44 字节，
    末尾 32 字节就是原始密钥。
    """
    priv_der = subprocess.run(
        ["openssl", "genpkey", "-algorithm", "X25519", "-outform", "DER"],
        capture_output=True, check=True,
    ).stdout
    pub_der = subprocess.run(
        ["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"],
        input=priv_der, capture_output=True, check=True,
    ).stdout
    return b64url(priv_der[-32:]), b64url(pub_der[-32:])


def gen_password(n: int = 22) -> str:
    return b64url(os.urandom(32)).replace("-", "").replace("_", "")[:n]


def short_id() -> str:
    return os.urandom(8).hex()


def gen_ss_key(method: str) -> str:
    """生成 SS2022 的 psk。

    长度由 method 决定：aes-128-gcm = 16 字节，aes-256-gcm / chacha20-poly1305 = 32 字节。
    长度不对 sing-box 会直接起不来（日志里是 initialize inbound: invalid password）。
    必须是标准 base64（带 `=` 填充），不能像别的密码那样用 urlsafe 去填充版。
    """
    size = 16 if "128" in method else 32
    return base64.b64encode(os.urandom(size)).decode()


def load_inbound_out(tag: str) -> dict:
    """从面板 DB 读回某个入站的 out_json（客户端侧配置）。

    GET /api/inbounds 只返回 id/tag/type/port/tls_id/users，不含 out_json，
    所以要拿 SS 的 method / psk 只能直接读库。
    ⚠️ out_json 是 BLOB 列，sqlite3 返回的是 bytes，必须 decode 再 json.loads。
    """
    import json
    import sqlite3
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % SUI_DB, uri=True)
        try:
            row = conn.execute("select out_json from inbounds where tag=?", (tag,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return {}
    if not row or not row[0]:
        return {}
    raw = row[0]
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}


def load_client_config(cid: int) -> dict:
    """从面板 DB 读回某个 client 的 config。

    GET /api/clients 出于安全考虑不返回 config，而 edit 时又必须带上，
    否则 S-UI 会在 UpdateInboundsUsers 里对 NULL 做 json_extract 而报错。
    """
    import json
    import sqlite3
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % SUI_DB, uri=True)
        try:
            row = conn.execute("select config from clients where id=?", (cid,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return {}
    if not row or not row[0]:
        return {}
    try:
        return json.loads(row[0])
    except Exception:  # noqa: BLE001
        return {}


def merge_client_config(existing: dict, desired: dict) -> tuple[dict, bool]:
    """合并新协议凭据到已有客户端 config，保留旧键避免密码漂移。"""
    merged = dict(existing or {})
    changed = False
    for k, v in (desired or {}).items():
        if not merged.get(k):
            merged[k] = v
            changed = True
    return merged, changed


# ---------------------------------------------------------------- 节点定义

def node_specs(cfg: dict) -> list:
    """返回要部署的节点声明。顺序即创建顺序。

    节点名（inbound tag）形如 `<NODE_PREFIX>-AnyTLS-8443`，
    NODE_PREFIX 取自 deploy.env（默认 US）—— 换地区时只改一处，
    不要像以前那样把地区写死在脚本里。

    TUIC / SS 都是可选的：deploy.env 里对应端口留空就不生成，
    这样不会出现「建了节点但防火墙没开端口」的半成品。

    ⚠️ 结果按配置缓存：本函数里会**随机生成** SS 的 psk，
    而 deploy() 里要调用两次（建入站一次、写客户端凭据一次）。
    不缓存的话两次拿到两把不同的钥匙，客户端必然连不上。
    """
    cache_key = (cfg.get("NODE_PREFIX"), cfg.get("ANYTLS_PORT"), cfg.get("HY2_PORT"),
                 cfg.get("REALITY_PORT"), cfg.get("TUIC_PORT"), cfg.get("SS_PORT"),
                 cfg.get("SS_METHOD"), cfg.get("SS_PASSWORD"))
    if cache_key in _SPEC_CACHE:
        return _SPEC_CACHE[cache_key]

    prefix = (cfg.get("NODE_PREFIX") or "US").strip().upper() or "US"

    def _port_int(key, raw, default):
        try:
            return int(raw or default)
        except (TypeError, ValueError):
            raise ValueError("%s=%r 不是有效端口（须为整数）" % (key, raw))

    anytls_port = _port_int("ANYTLS_PORT", cfg.get("ANYTLS_PORT"), 8443)
    hy2_port = _port_int("HY2_PORT", cfg.get("HY2_PORT"), 2083)
    # 键不存在时用默认值；**显式留空**（REALITY_PORT= / SS_PORT= / TUIC_PORT=）表示关掉这个节点。
    # 所以不能用 `or 默认值` —— 那样空字符串会被当成「没设置」又填回默认。
    def _opt(key, default):
        raw = cfg.get(key)
        return default if raw is None else _port_int(key, raw, 0)

    reality_port = _opt("REALITY_PORT", 0)      # 默认关；要抗探测就填端口
    tuic_port = _opt("TUIC_PORT", 0)            # 默认关（§6.8）
    ss_port = _opt("SS_PORT", 0)                # 默认关；要客户端兼容面就填端口

    specs = [
        {
            "tag": "%s-AnyTLS-%d" % (prefix, anytls_port),
            "type": "anytls",
            "port": anytls_port,
            "tls": "le",
            "out_extra": {},
        },
        {
            "tag": "%s-Hysteria2-%d" % (prefix, hy2_port),
            "type": "hysteria2",
            "port": hy2_port,
            "tls": "le",
            "out_extra": {},
        },
    ]

    if reality_port:
        # 3 个 RTT（TCP + TLS + 请求），在丢包线路上永远垫底；
        # 只在需要「抗主动探测 / 不依赖域名」时才留，纯提速场景可以留空关掉。
        specs.append({
            "tag": "%s-Reality-%d" % (prefix, reality_port),
            "type": "vless",
            "port": reality_port,
            "tls": "reality",
            "out_extra": {"flow": "xtls-rprx-vision"},
        })

    if ss_port:
        method = cfg.get("SS_METHOD") or "2022-blake3-aes-128-gcm"
        specs.append({
            "tag": "%s-Shadowsocks-%d" % (prefix, ss_port),
            "type": "shadowsocks",
            "port": ss_port,
            "tls": None,             # SS 自己就是加密协议，不挂 TLS 对象
            "out_extra": {"method": method,
                          "password": cfg.get("SS_PASSWORD") or gen_ss_key(method)},
        })

    if tuic_port:
        # TUIC 实测在本机线路被限速（§6.8），默认关掉，填了端口才建
        specs.append({
            "tag": "%s-TUIC-%d" % (prefix, tuic_port),
            "type": "tuic",
            "port": tuic_port,
            "tls": "tuic",   # 必须用带 alpn:["h3"] 的独立 TLS 对象
            "out_extra": {"congestion_control": "bbr", "udp_relay_mode": "native"},
        })

    # 承重不变量（见 references/extreme-pressure-audit.md）：已启用节点的端口必须在
    # 1-65535 内，且同一传输层内不得重复——重复监听会让 sing-box 核心起不来，
    # 报错却远在面板/日志里，根因（deploy.env 写错）很难被找到。
    # 注意 SS 同时占 TCP 与 UDP 两个命名空间，冲突判定要算两边。
    # 显式把端口填成 443 本函数仍放行：那是用户知情后的覆盖（默认与端口池永不含 443，另有测试锁）。
    for s in specs:
        if not 1 <= s["port"] <= 65535:
            raise ValueError(
                "%s 端口 %d 无效（须在 1-65535），请修正 deploy.env 后重试" % (s["tag"], s["port"]))
    for proto_name, types in (("TCP", ("anytls", "vless", "shadowsocks")),
                              ("UDP", ("hysteria2", "tuic", "shadowsocks"))):
        seen = {}
        for s in specs:
            if s["type"] not in types:
                continue
            if s["port"] in seen:
                raise ValueError(
                    "端口冲突：%s 与 %s 同为 %s/%d，请给其中一个换端口"
                    % (seen[s["port"]], s["tag"], proto_name, s["port"]))
            seen[s["port"]] = s["tag"]

    _SPEC_CACHE[cache_key] = specs
    return specs


# ---------------------------------------------------------------- 多入站兜底

def patch_client_inbounds_sql(client_id: int, ids: list) -> None:
    """直接把 clients.inbounds 写成紧凑 JSON 数组，绕过面板 API。

    只做「绑定关系」，不动 config / links —— 那两个字段面板自己写得没问题。
    """
    arr = "[" + ",".join(str(int(i)) for i in ids) + "]"
    sql = "update clients set inbounds = cast('%s' as blob) where id = %d;" % (arr, int(client_id))
    subprocess.run(["sqlite3", SUI_DB, sql], check=True, capture_output=True)
    got = subprocess.run(
        ["sqlite3", SUI_DB, "select cast(inbounds as text) from clients where id=%d;" % int(client_id)],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    print("[client] DB 直写 inbounds = %s" % got)


def save_client_with_fallback(api, payload: dict, ids: list, label: str) -> None:
    """保存客户端；撞上「多入站必失败」这个上游 bug 时退化为 DB 直写。

    ⚠️ 已知问题（2026-11-28 在 s-ui 1.6.7 build fd54b2bf 上实测，JP / US 两台都复现）：

        save: failed to update users for inbounds: malformed JSON

    根因不是数据写坏了：`clients.inbounds` 是以 BLOB 存的文本 JSON，首字节 '['（0x5B）
    的低半字节 0x0B 恰好等于 SQLite JSONB 的 array 类型码；内嵌 SQLite ≥3.45 会把这个
    ≥4 字节的 BLOB 当 JSONB 解析，而 `updateUsersForInbounds` 正好对
    `json_each(clients.inbounds)` 调了 JSON1 函数 → `malformed JSON`。

    - 绑 **1** 个入站：数组 `[1]` 只有 3 字节，不触发 → 保存正常
    - 绑 **≥2** 个入站：数组 ≥5 字节 → 一定失败（换成 `[1,1]` / `[1,3]` 都一样）

    **读路径完全不受影响**：面板列表、users 注入、三格式订阅、核心配置都能正确解析。
    所以兜底做法是「先用 1 个入站存进去（拿到 id 和 config/links），再把完整列表直写 DB」。
    副作用：之后在面板里点「编辑」这个用户仍会报同一个错（改动本身不生效），
    改凭据/流量请走脚本或 `sqlite3` —— 详见 references/pitfalls.md §3.12。
    """
    from sui_api import SuiError

    try:
        api.save_client(payload)
        return
    except SuiError as exc:
        if "malformed JSON" not in str(exc) or len(ids) < 2:
            raise

    print("[client] 面板拒绝保存（多入站触发 SQLite JSONB 误判），改走 DB 直写兜底")
    single = dict(payload)
    single["inbounds"] = [ids[0]]
    if payload.get("id"):
        api.save_client(single)
        cid = int(payload["id"])
    else:
        api.save_client(single)
        cid = next((c["id"] for c in api.clients() if c.get("name") == label), None)
        if cid is None:
            raise RuntimeError("兜底创建后仍找不到用户 %s" % label)

    patch_client_inbounds_sql(cid, ids)
    try:
        api.restart_core()
        print("[client] 已重启 sing-box，让新绑定的入站用户生效")
    except Exception as exc:  # noqa: BLE001
        print("⚠️  重启核心失败（配置已落库，可稍后手动重启）：%s" % exc)


# ---------------------------------------------------------------- 分享链接

def build_link(ib: dict, conf: dict, domain: str, hop_range: str = ""):
    """按 S-UI 自己的 URL 格式拼一条分享链接。

    只覆盖本脚本默认会部署的两个协议 —— 格式是照着 S-UI 写出来的
    `clients.links` 逐字抄的（它那边 `&` 存成 `\\u0026`，这里用裸 `&`，
    客户端解析 JSON 后完全等价）。其它协议返回 None，由调用方决定怎么处理。

    `hop_range` 给了就往 Hysteria2 的链接里塞 `mport` —— v2rayN / v2rayNG 认这个参数
    做端口跳跃（查过 Hysteria2Fmt.cs：`mport` → ProtocolExtra.Ports），
    而 Clash 系的 `ports:` 字段它们不认。S-UI 自己生成链接时不会带，所以只能在这里补。
    """
    typ = ib.get("type")
    tag = ib.get("tag") or ""
    port = ib.get("listen_port")
    if typ not in ("anytls", "hysteria2") or not port:
        return None
    password = (conf.get(typ) or {}).get("password") or ""
    if not password:
        return None
    query = "security=tls&sni=%s" % domain
    if typ == "hysteria2":
        query += "&fastopen=0"
        if hop_range:
            # v2rayN 导出的链接里就是 `a-b` 形式（源码里把 ':' 换成 '-'）
            query += "&mport=%s" % hop_range.replace(":", "-")
    return "%s://%s@%s:%s?%s#%s" % (typ, password, domain, port, query, tag)


def _links_from_db(cid: int) -> list:
    import json
    import sqlite3

    try:
        conn = sqlite3.connect("file:%s?mode=ro" % SUI_DB, uri=True)
        try:
            row = conn.execute("select cast(links as text) from clients where id=?", (cid,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    if not row or not row[0]:
        return []
    try:
        return json.loads(row[0]) or []
    except ValueError:
        return []


def ensure_client_links(api, cfg: dict, conf: dict, sub_id: str) -> None:
    """让 clients.links 覆盖当前所有入站。

    ⚠️ 为什么必须单独修：`clients.links` 是**落库字段**，不是动态生成的 ——
    而绑 ≥2 个入站的用户只能走「先存 1 个入站再 DB 直写」的兜底路径
    （见 save_client_with_fallback），于是 links 里只有第一个节点：

        base64（通用）订阅：只有 1 个节点   ← v2rayN / v2rayNG 只吃这个
        Clash / sing-box 订阅：节点齐全      ← 这两个是按 inbounds 动态生成的

    表现就是「v2rayN 里只刷出 AnyTLS，Hysteria2 不见了」，但面板里两个入站都在。
    """
    import json
    import sqlite3

    domain = cfg["DOMAIN"]
    hop_range = cfg.get("HY2_HOP_RANGE") or ""
    client = next((c for c in api.clients() if c.get("name") == sub_id), None)
    if not client:
        return
    mine = set(client.get("inbounds") or [])
    wanted = []
    for ib in api.inbounds():
        if ib["id"] not in mine:
            continue
        uri = build_link(ib, conf, domain, hop_range)
        if uri is None:
            print("[client] ⚠️ %s（%s）不支持自动重建分享链接 —— base64 订阅里会缺这个节点，"
                  "请用 Clash / sing-box 格式的订阅" % (ib.get("tag"), ib.get("type")))
            return
        wanted.append({"remark": ib["tag"], "type": "local", "uri": uri})

    # 比 uri 而不只比 remark：加了 mport / 换了端口时也要能重写
    old = [(e.get("remark"), e.get("uri")) for e in _links_from_db(client["id"])]
    if old == [(w["remark"], w["uri"]) for w in wanted]:
        return

    conn = sqlite3.connect(SUI_DB)
    try:
        conn.execute("update clients set links = cast(? as blob) where id=?",
                     (json.dumps(wanted, ensure_ascii=False), client["id"]))
        conn.commit()
    finally:
        conn.close()
    print("[client] 已重建分享链接（base64 订阅会随之齐全）：%s"
          % "、".join(w["remark"] for w in wanted))


# ---------------------------------------------------------------- 核心

def deploy(cfg: dict, dry_run: bool = False) -> int:
    from sui_api import SuiApi

    domain = cfg["DOMAIN"]
    cert_dir = cfg.get("CERT_DIR") or "/root/cert/" + domain
    sni = cfg.get("REALITY_SNI") or "www.apple.com"
    sub_id = cfg.get("SUB_ID") or "us"

    api = SuiApi.from_env(cfg)
    api.login()
    print("已登录面板 %s" % api.base)

    # ---------------------------------------------------------- 1. TLS 对象
    tls_by_name = {t["name"]: t for t in api.tls()}

    def ensure_tls(name, server, client):
        exist = tls_by_name.get(name)
        if exist:
            print("[tls] %s 已存在 (id=%s)，跳过" % (name, exist["id"]))
            return exist
        if dry_run:
            print("[tls] 将创建 %s" % name)
            return {"id": -1, "name": name, "server": server, "client": client}
        api.save_tls(name, server, client)
        fresh = {t["name"]: t for t in api.tls()}[name]
        print("[tls] %s 创建成功 (id=%s)" % (name, fresh["id"]))
        return fresh

    # 1a. 域名证书（AnyTLS / Hysteria2 共用）
    le_server = {
        "enabled": True, "server_name": domain,
        "certificate_path": cert_dir + "/fullchain.pem",
        "key_path": cert_dir + "/privkey.pem",
    }
    le_client = {"enabled": True, "server_name": domain, "insecure": False}
    tls_le = ensure_tls(domain, le_server, le_client)

    # 1b. TUIC 专用 —— 必须带 alpn h3，否则客户端报
    #     `tls: server did not select an ALPN protocol`
    #     只有真的建 TUIC 时才创建这个对象，避免留一个没人用的 TLS
    tls_tuic = None
    if int(cfg.get("TUIC_PORT") or 0):
        tls_tuic = ensure_tls(
            "tuic-" + domain,
            dict(le_server, alpn=["h3"]),
            dict(le_client, alpn=["h3"]),
        )

    # 1c. Reality —— 优先复用已有对象里的密钥，避免重复运行时凭据"漂移"
    #      REALITY_PORT 留空 = 不部署，连 TLS 对象都不建（避免留孤儿）
    reality_name = "reality-" + domain
    tls_reality = None
    if any(s["tls"] == "reality" for s in node_specs(cfg)):
        exist_rt = tls_by_name.get(reality_name)
        if exist_rt:
            srv = exist_rt.get("server") or {}
            cli_ = exist_rt.get("client") or {}
            rt_srv = srv.get("reality") or {}
            rt_cli = cli_.get("reality") or {}
            priv = rt_srv.get("private_key") or ""
            pub = rt_cli.get("public_key") or ""
            sids = rt_srv.get("short_id") or []
            sid = sids[0] if sids else ""
            sni = srv.get("server_name") or sni
            print("[reality] 复用已有对象 (id=%s)  pub=%s..." % (exist_rt["id"], pub[:12]))
        else:
            priv = cfg.get("REALITY_PRIV") or ""
            pub = cfg.get("REALITY_PUB") or ""
            sid = cfg.get("REALITY_SID") or ""
            if not (priv and pub and sid):
                priv, pub = gen_x25519()
                sid = short_id()
                print("[reality] 已生成新密钥对  pub=%s...  sid=%s" % (pub[:12], sid))

        reality_server = {
            "enabled": True, "server_name": sni,
            "reality": {
                "enabled": True,
                "handshake": {"server": sni, "server_port": 443},
                "private_key": priv,
                "short_id": [sid],
            },
        }
        reality_client = {
            "enabled": True, "server_name": sni,
            "utls": {"enabled": True, "fingerprint": "chrome"},
            "reality": {"enabled": True, "public_key": pub, "short_id": sid},
        }
        tls_reality = ensure_tls(reality_name, reality_server, reality_client)
    else:
        print("[reality] REALITY_PORT 留空，跳过 Reality 节点")

    tls_map = {"le": tls_le, "tuic": tls_tuic, "reality": tls_reality, None: None}

    # ---------------------------------------------------------- 2. 入站
    existing = {i["tag"]: i for i in api.inbounds()}

    for spec in node_specs(cfg):
        tag = spec["tag"]
        if tag in existing:
            print("[inbound] %s 已存在 (id=%s)，跳过" % (tag, existing[tag]["id"]))
            continue

        tls_obj = tls_map[spec["tls"]]
        out = {
            "type": spec["type"],
            "server": domain,
            "server_port": spec["port"],
        }
        if tls_obj:                       # SS 不挂 TLS
            client_tls = dict(tls_obj.get("client") or {})
            client_tls.setdefault("enabled", True)
            out["tls"] = client_tls
        out.update(spec["out_extra"])

        inbound = {
            "type": spec["type"],
            "tag": tag,
            "listen": "::",
            "listen_port": spec["port"],
            "tls_id": tls_obj["id"] if tls_obj else 0,
            "addrs": [{"server": domain, "server_port": spec["port"], "remark": ""}],
            "out_json": out,
        }
        # ⚠️ SS 的 method / password 必须放在入站**顶层**，
        #    面板服务端会自己把它们塞进 DB 的 options 列。
        #    传 {"options": {...}} 会直接被拒：json: unknown field "options"。
        if spec["type"] == "shadowsocks":
            inbound["method"] = spec["out_extra"]["method"]
            inbound["password"] = spec["out_extra"]["password"]

        if dry_run:
            print("[inbound] 将创建 %s (%s/%s)" % (tag, spec["type"], spec["port"]))
            continue

        api.save_inbound(inbound)
        print("[inbound] %s (%s/%s) 创建成功" % (tag, spec["type"], spec["port"]))

    # ---------------------------------------------------------- 3. 订阅用户
    ib_ids = [i["id"] for i in api.inbounds() if i["id"] > 0]
    me = next((c for c in api.clients() if c["name"] == sub_id), None)

    specs = node_specs(cfg)

    config = {
        "anytls": {"name": sub_id, "password": cfg.get("ANYTLS_PASSWORD") or gen_password()},
        "hysteria2": {"name": sub_id, "password": cfg.get("HY2_PASSWORD") or gen_password()},
    }
    # 只有真的建了 Reality 才往客户端配置里写 vless —— 多写一条会在订阅里
    # 生成一个没有入站承接的死节点（pitfalls §3.11）
    if any(s["type"] == "vless" for s in specs):
        config["vless"] = {"name": sub_id,
                           "uuid": cfg.get("REALITY_UUID") or str(uuidlib.uuid4()),
                           "flow": "xtls-rprx-vision"}

    ss_spec = next((s for s in specs if s["type"] == "shadowsocks"), None)
    if ss_spec:
        method = ss_spec["out_extra"]["method"]
        psk = ss_spec["out_extra"]["password"]
        # 入站已存在时以服务端实际存下来的为准，否则重跑脚本会让客户端 psk 漂移
        live_ss = load_inbound_out(ss_spec["tag"])
        if live_ss:
            method = live_ss.get("method") or method
            psk = live_ss.get("password") or psk
        # ⚠️ SS2022 的 client config key 是 `shadowsocks16`，不是 `shadowsocks`。
        #    写成 shadowsocks 会让 UpdateInboundsUsers 里
        #    json_extract(config,'$.shadowsocks16') 拿到 NULL，报
        #    "converting NULL to string is unsupported"，整个核心直接起不来。
        key = "shadowsocks16" if str(method).startswith("2022-") else "shadowsocks"
        config[key] = {"name": sub_id, "password": psk}

    if any(s["type"] == "tuic" for s in specs):
        config["tuic"] = {"name": sub_id,
                          "uuid": cfg.get("TUIC_UUID") or str(uuidlib.uuid4()),
                          "password": cfg.get("TUIC_PASSWORD") or gen_password()}

    if me is None:
        payload = {
            "enable": True,
            "name": sub_id,
            "remark": "",          # 留空：节点名直接用 inbound tag，避免 "JP-JP-xxx"
            "desc": "", "group": "",
            "inbounds": ib_ids,
            "links": [],           # ⚠️ 必须显式给，见 sui_api.save_client
            "volume": 0, "expiry": 0,
            "config": config,
        }
        if dry_run:
            print("[client] 将创建订阅用户 %s" % sub_id)
        else:
            save_client_with_fallback(api, payload, ib_ids, sub_id)
            print("[client] 订阅用户 %s 创建成功" % sub_id)
    else:
        old_ids = me.get("inbounds") or []
        if isinstance(old_ids, str):
            import json as _json
            old_ids = _json.loads(old_ids)
        # ⚠️ GET /api/clients 不返回 config 字段，直接回存会把凭据清空，
        #    随后 UpdateInboundsUsers 里 json_extract(config,'$.anytls')
        #    拿到 NULL，报 "converting NULL to string is unsupported"。
        #    所以从 DB 里把 config 读回来补上，并合并新增协议的凭据。
        existing_cfg = me.get("config") or load_client_config(me["id"])
        merged_cfg, cfg_changed = merge_client_config(existing_cfg, config)
        if sorted(old_ids) == sorted(ib_ids) and not cfg_changed:
            print("[client] %s 已存在且 inbounds/config 一致，跳过" % sub_id)
        else:
            print("[client] %s 已存在，同步 inbounds %s -> %s%s" % (
                sub_id, old_ids, ib_ids,
                "（含新增协议凭据）" if cfg_changed else ""))
            if not dry_run:
                me["inbounds"] = ib_ids
                me.setdefault("links", [])
                me["config"] = merged_cfg
                save_client_with_fallback(api, me, ib_ids, sub_id)
        if merged_cfg:
            config = merged_cfg

    # ---------------------------------------------------------- 3.5 分享链接
    # base64 订阅只认 clients.links 这个落库字段，兜底路径写完 inbounds 后要补一次
    if not dry_run:
        ensure_client_links(api, cfg, config, sub_id)

    # ---------------------------------------------------------- 4. 汇总
    print("")
    print("=" * 62)
    print("节点凭据（务必记入交付文档）")
    print("=" * 62)
    for proto, cred in config.items():
        parts = ["%s=%s" % (k, v) for k, v in cred.items() if k != "name"]
        print("  %-10s %s" % (proto, "  ".join(parts)))
    print("")
    if tls_reality is not None:
        rt_srv = (tls_reality.get("server") or {}).get("reality") or {}
        rt_cli = (tls_reality.get("client") or {}).get("reality") or {}
        print("  Reality  SNI=%s  pbk=%s" % (
            (tls_reality.get("server") or {}).get("server_name"),
            rt_cli.get("public_key")))
        print("  Reality  sid=%s" % ((rt_srv.get("short_id") or [""])[0]))
    else:
        print("  Reality  未部署（REALITY_PORT 留空）")
    print("=" * 62)

    if not dry_run:
        verify_core(api)
    return 0


def verify_core(api) -> None:
    """回读 sing-box 实际运行的配置，确认 users 已注入。"""
    try:
        cfg = api.singbox_config()
    except Exception as exc:  # noqa: BLE001
        print("⚠️  回读 sing-box 配置失败：%s" % exc)
        return
    inbounds = cfg.get("inbounds") or []
    print("")
    print("sing-box 运行中的入站：")
    for ib in inbounds:
        users = ib.get("users") or []
        flag = "OK  " if users else "⚠️  无用户"
        print("  %s %-22s %-10s :%s  users=%d" % (
            flag, ib.get("tag", ""), ib.get("type", ""),
            ib.get("listen_port"), len(users)))
    if not inbounds:
        print("  ⚠️  读不到 inbounds，检查 journalctl -u s-ui")


# ---------------------------------------------------------------- 入口

def run_remote(cfg: dict, argv: list) -> int:
    """本地模式：把自己上传到 VPS，用 --local 执行。"""
    from ssh_run import get_client, put_text, run, env_prefix, fill_from_install_result

    cli = get_client(cfg)
    try:
        remote_dir = "/root/.sui-skill"
        # deploy.env 里 PANEL_PATH / SUB_PATH 留空时，从 VPS 的 install-result.env 补上
        fill_from_install_result(cli, cfg)
        run(cli, "mkdir -p " + remote_dir, timeout=20)
        for name in ("deploy_nodes.py", "sui_api.py", "ssh_run.py"):
            with open(os.path.join(HERE, name), "r", encoding="utf-8", newline="\n") as fh:
                put_text(cli, fh.read(), remote_dir + "/" + name)
        # 配置走环境变量，不落盘
        cmd = "cd %s && %s python3 deploy_nodes.py --local %s" % (
            remote_dir, env_prefix(cfg), " ".join(argv))
        rc, out, err = run(cli, cmd, timeout=300)
        sys.stdout.write(out)
        if err.strip():
            sys.stderr.write("\n[stderr]\n" + err)
        return rc
    finally:
        cli.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="在 S-UI 上创建协议节点（默认 AnyTLS + Hysteria2）")
    ap.add_argument("--local", action="store_true", help="已在 VPS 上，直接执行")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写入")
    ap.add_argument("--env", help="指定配置文件路径，替代默认 deploy.env")
    args = ap.parse_args()

    from ssh_run import load_env
    cfg = load_env(args.env)

    on_vps = os.path.exists(SUI_DB)
    if not (args.local or on_vps):
        passthrough = ["--dry-run"] if args.dry_run else []
        return run_remote(cfg, passthrough)

    if not cfg.get("DOMAIN"):
        sys.stderr.write("deploy.env 缺少 DOMAIN\n")
        return 2
    return deploy(cfg, dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
