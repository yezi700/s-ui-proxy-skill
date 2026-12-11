#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""性质测试 + 跨模块不变量测试（极限施压式优化，见 references/extreme-pressure-audit.md）。

背景：`tests/test_sui.py` 主要是单点样例回归。真实故障往往是一类输入上的
系统性错误（端口冲突、诊断矩阵误判、格式往返不一致），单点样例盖不住，
所以这里把历史修复提炼成**对整类输入成立的性质**，用固定种子的随机/穷举
方式验证，不引入新依赖（标准库即可复现）。

铁律：性质跑出反例时修代码、不放宽性质凑绿。`node_specs` 端口校验与
`parse_listen` 行尾端口两处反例就是这样发现并修复的。

跑法：
    python -m unittest discover -s tests -v
"""
import base64
import copy
import itertools
import os
import random
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import bench_nodes  # noqa: E402
import check_ports  # noqa: E402
import deploy_nodes  # noqa: E402
import render_report  # noqa: E402
import rotate_port  # noqa: E402
import ssh_run  # noqa: E402
import sui_api  # noqa: E402


def _cfg(prefix, **kw):
    cfg = {"DOMAIN": "example.com", "NODE_PREFIX": prefix}
    cfg.update({k: str(v) for k, v in kw.items()})
    return cfg


# ---------------------------------------------------------------- node_specs 性质

class TestNodeSpecProperties(unittest.TestCase):
    """可选节点开关的 2^3 全部组合都必须成立：开=节点在、关=节点不在，
    且任意组合下同传输层端口不重复、tag 末尾即端口、TLS 挂法符合协议。"""

    TLS_WANT = {"anytls": "le", "hysteria2": "le", "vless": "reality",
                "shadowsocks": None, "tuic": "tuic"}

    def test_all_optional_combinations(self):
        n = 0
        for reality, ss, tuic in itertools.product([0, 1], repeat=3):
            n += 1
            kw = {}
            if reality:
                kw["REALITY_PORT"] = 2053
            if ss:
                kw["SS_PORT"] = 2087
            if tuic:
                kw["TUIC_PORT"] = 8443
            specs = deploy_nodes.node_specs(_cfg("C%d" % n, **kw))
            types = {s["type"] for s in specs}
            want = {"anytls", "hysteria2"}
            if reality:
                want.add("vless")
            if ss:
                want.add("shadowsocks")
            if tuic:
                want.add("tuic")
            self.assertEqual(types, want, kw)
            for s in specs:
                self.assertTrue(s["tag"].endswith("-%d" % s["port"]), s["tag"])
                self.assertEqual(s["tls"], self.TLS_WANT[s["type"]], s["tag"])
                self.assertNotEqual(s["port"], 443, s["tag"])
                self.assertTrue(1 <= s["port"] <= 65535, s["tag"])
            # SS 同时占 TCP+UDP 两个命名空间，两个都要无重复
            for typeset in (("anytls", "vless", "shadowsocks"),
                            ("hysteria2", "tuic", "shadowsocks")):
                ports = [s["port"] for s in specs if s["type"] in typeset]
                self.assertEqual(len(ports), len(set(ports)), (kw, ports))

    def test_random_valid_ports_never_collide_or_443(self):
        rng = random.Random(20261212)
        pool = [p for p in range(1024, 10000) if p != 443]
        for trial in range(50):
            ports = rng.sample(pool, 5)
            specs = deploy_nodes.node_specs(_cfg(
                "R%d" % trial, ANYTLS_PORT=ports[0], HY2_PORT=ports[1],
                REALITY_PORT=ports[2], SS_PORT=ports[3], TUIC_PORT=ports[4]))
            self.assertEqual(len(specs), 5)
            for s in specs:
                self.assertTrue(s["tag"].endswith("-%d" % s["port"]))

    def test_ss_psk_cached_per_config(self):
        """同一配置两次调用 SS psk 必须一致（建入站与写客户端凭据各调一次）。"""
        cfg = _cfg("CACHE1", SS_PORT=2087)
        a = deploy_nodes.node_specs(cfg)
        b = deploy_nodes.node_specs(cfg)
        pa = [s for s in a if s["type"] == "shadowsocks"][0]["out_extra"]["password"]
        pb = [s for s in b if s["type"] == "shadowsocks"][0]["out_extra"]["password"]
        self.assertEqual(pa, pb)
        # 且长度必须与 method 对得上
        self.assertEqual(len(base64.b64decode(pa)), 16)


class TestNodeSpecValidation(unittest.TestCase):
    """反例修复锁：重复/越界端口必须在建站前就被拒绝，而不是等核心起不来
    才在日志里猜根因。错误信息必须指出是哪个 tag/端口冲突。"""

    def test_duplicate_tcp_port_rejected(self):
        with self.assertRaises(ValueError) as cm:
            deploy_nodes.node_specs(_cfg("DUP1", REALITY_PORT=8443))
        self.assertIn("8443", str(cm.exception))

    def test_duplicate_udp_port_rejected(self):
        with self.assertRaises(ValueError):
            deploy_nodes.node_specs(_cfg("DUP2", TUIC_PORT=2083))

    def test_ss_collides_with_both_transports(self):
        # SS=8443 与 AnyTLS(TCP) 冲突；SS=2083 与 Hysteria2(UDP) 冲突；
        # SS=8443 与 TUIC(UDP 8443) 冲突——SS 占双栈，三种都不能放行。
        for prefix, kw in (("DUP3", {"SS_PORT": 8443}),
                           ("DUP4", {"SS_PORT": 2083}),
                           ("DUP5", {"SS_PORT": 8443, "TUIC_PORT": 8443})):
            with self.assertRaises(ValueError, msg=str(kw)):
                deploy_nodes.node_specs(_cfg(prefix, **kw))

    def test_same_port_different_transport_ok(self):
        # 8443/tcp(AnyTLS) 与 8443/udp(TUIC) 是两套命名空间，合法共存；
        # 但 SS 加入后会占掉其中一边，所以这个用例不带 SS。
        specs = deploy_nodes.node_specs(_cfg("OKNS1", TUIC_PORT=8443))
        ports = {(s["type"], s["port"]) for s in specs}
        self.assertIn(("anytls", 8443), ports)
        self.assertIn(("tuic", 8443), ports)

    def test_out_of_range_ports_rejected(self):
        for prefix, kw in (("BAD1", {"ANYTLS_PORT": 0}),
                           ("BAD2", {"ANYTLS_PORT": -1}),
                           ("BAD3", {"HY2_PORT": 65536}),
                           ("BAD4", {"REALITY_PORT": 70000}),
                           ("BAD5", {"SS_PORT": 99999}),
                           ("BAD6", {"TUIC_PORT": -5})):
            with self.assertRaises(ValueError, msg=str(kw)):
                deploy_nodes.node_specs(_cfg(prefix, **kw))

    def test_non_numeric_port_rejected_with_key_name(self):
        with self.assertRaises(ValueError) as cm:
            deploy_nodes.node_specs(_cfg("BAD7", ANYTLS_PORT="八四四三"))
        self.assertIn("ANYTLS_PORT", str(cm.exception))

    def test_boundary_ports_accepted(self):
        specs = deploy_nodes.node_specs(_cfg("EDGE1", ANYTLS_PORT=1, HY2_PORT=65535))
        self.assertEqual({s["port"] for s in specs}, {1, 65535})

    def test_explicit_443_is_user_override_not_default(self):
        # 显式填 443 是知情覆盖，校验放行；但默认值永不为 443（下一组测试锁池子与默认）。
        specs = deploy_nodes.node_specs(_cfg("OV443", REALITY_PORT=443))
        self.assertIn(443, {s["port"] for s in specs})
        defaults = deploy_nodes.node_specs(_cfg("DEF443"))
        self.assertNotIn(443, {s["port"] for s in defaults})


# ---------------------------------------------------------------- 诊断矩阵穷举

class TestDiagnoseMatrix(unittest.TestCase):
    """diagnose() 全部输入组合：外部结果 × 是否监听 × 是否放行 × 有无服务端数据。

    性质（任何组合都成立）：
    - TCP + OPEN 永远是「正常」（外部已证明可达，服务端数据不推翻它）
    - UDP 永远不会被断言成「正常/被封锁」——TCP 探测对 UDP 无意义
    - TCP 不通但在听且放行，才是「端口被封锁」；缺任一条都有别的解释
    """

    STATUSES = ("OPEN", "TIMEOUT", "REFUSED", "—")

    def test_exhaustive_matrix(self):
        seen = set()
        for proto, status, listening, fw, has_srv in itertools.product(
                ("tcp", "udp"), self.STATUSES, (False, True), (False, True), (False, True)):
            row = {"proto": proto, "status": status, "port": 2083}
            srv = None
            if has_srv:
                srv = {
                    "tcp_listen": {2083} if listening else set(),
                    "udp_listen": {2083} if listening else set(),
                    "allowed": {(proto, 2083)} if fw else set(),
                    "allow_all": False,
                }
            v = check_ports.diagnose(row, srv)
            seen.add(v)
            if proto == "tcp" and status == "OPEN":
                self.assertEqual(v, check_ports.OK, (status, listening, fw, has_srv))
            if proto == "udp":
                self.assertIn(v, (check_ports.UDP_ONLY, check_ports.NO_FW,
                                  check_ports.NO_LISTEN), (status, listening, fw))
            if proto == "tcp" and status != "OPEN" and has_srv and listening and fw:
                self.assertEqual(v, check_ports.BLOCKED, (status, listening, fw))
            if has_srv and not listening and proto == "tcp" and status != "OPEN":
                self.assertEqual(v, check_ports.NO_LISTEN, (status, fw))
        # 五种结论都必须在矩阵里真实出现过（防止某条分支死掉没人发现）
        self.assertEqual(seen, {check_ports.OK, check_ports.BLOCKED, check_ports.NO_FW,
                                check_ports.NO_LISTEN, check_ports.UDP_ONLY})


# ---------------------------------------------------------------- 选端口性质

class TestPickPortProperties(unittest.TestCase):
    def test_pick_is_first_free_pool_port(self):
        rng = random.Random(7)
        for trial in range(100):
            proto = rng.choice(("tcp", "udp"))
            pool = rotate_port.TCP_POOL if proto == "tcp" else rotate_port.UDP_POOL
            used = set(rng.sample(pool, rng.randint(0, len(pool))))
            dead = set(rng.sample(pool, rng.randint(0, len(pool) - len(used))))
            extra_used = {46821, 2096}  # 面板/订阅端口也算占用

            class Api:
                def inbounds(self):
                    return [{"listen_port": p} for p in used]

            cfg = {"DEAD_PORTS": ",".join(map(str, dead)),
                   "PANEL_PORT": "46821", "SUB_PORT": "2096"}
            free = [p for p in pool if p not in used and p not in dead
                    and p not in extra_used]
            if not free:
                with self.assertRaises(sui_api.SuiError):
                    rotate_port.pick_port(Api(), proto, cfg)
            else:
                got = rotate_port.pick_port(Api(), proto, cfg)
                self.assertEqual(got, free[0], (proto, used, dead))
                self.assertNotEqual(got, 443)


# ---------------------------------------------------------------- 链接往返性质

class TestLinkRoundTrip(unittest.TestCase):
    """build_link 生成的链接必须能被 render_report.link_params 原样解析回来；
    Hy2 的端口跳跃参数只在给了 hop_range 时才出现，且 `:` 转 `-`。"""

    def test_random_links_round_trip(self):
        rng = random.Random(99)
        for _ in range(60):
            typ = rng.choice(("anytls", "hysteria2"))
            port = rng.choice([8443, 2083, 9443, 2053])
            domain = rng.choice(["us.example.com", "jp.example.net"])
            hop = rng.choice(["", "58888:60888", "50000:50100"])
            tag = "T-%s-%d" % (typ, port)
            uri = deploy_nodes.build_link(
                {"tag": tag, "type": typ, "listen_port": port},
                {typ: {"password": "Pw123abcXYZ"}}, domain, hop)
            self.assertIsNotNone(uri)
            p = render_report.link_params(uri)
            self.assertEqual(p["scheme"], typ, uri)
            self.assertEqual(p["host"], domain, uri)
            self.assertEqual(p["port"], port, uri)
            self.assertEqual(p["params"].get("sni"), domain, uri)
            if typ == "hysteria2":
                self.assertEqual(p["params"].get("fastopen"), "0", uri)
                if hop:
                    self.assertEqual(p["params"].get("mport"),
                                     hop.replace(":", "-"), uri)
                else:
                    self.assertNotIn("mport", p["params"], uri)

    def test_unsupported_and_missing_password_return_none(self):
        for ib, conf in (
                ({"tag": "x", "type": "vless", "listen_port": 2053}, {"vless": {"password": "p"}}),
                ({"tag": "x", "type": "anytls", "listen_port": 8443}, {}),
                ({"tag": "x", "type": "anytls", "listen_port": 0}, {"anytls": {"password": "p"}})):
            self.assertIsNone(deploy_nodes.build_link(ib, conf, "a.com"))


# ---------------------------------------------------------------- 合并 / 脱敏性质

class TestMergeAndRedactProperties(unittest.TestCase):
    def test_merge_idempotent_and_never_overwrites(self):
        rng = random.Random(3)
        for _ in range(60):
            existing = {"k%d" % i: {"password": "old%d" % i}
                        for i in range(rng.randint(0, 3))}
            desired = {"k%d" % i: {"password": "new%d" % i}
                       for i in range(rng.randint(0, 5))}
            snapshot = copy.deepcopy(existing)
            merged, changed = deploy_nodes.merge_client_config(existing, desired)
            self.assertEqual(existing, snapshot, "merge 不得原地改入参")
            for k, v in snapshot.items():
                self.assertEqual(merged[k], v, "已有凭据不得被覆盖")
            merged2, changed2 = deploy_nodes.merge_client_config(merged, desired)
            self.assertEqual(merged2, merged)
            self.assertFalse(changed2, "重复合并必须幂等")

    def test_redact_never_mutates_and_never_leaks(self):
        rng = random.Random(5)
        for trial in range(20):
            secret = "S3cret%d%s" % (trial, "x" * rng.randint(4, 12))
            d = {
                "domain": "us.example.com",
                "panel_url": "https://us.example.com:46821/p%s/" % secret,
                "panel_user": "admin", "panel_pass": secret,
                "sub_url": "https://us.example.com:2096/sub%s/us" % secret,
                "sub_clash": "https://us.example.com:2096/sub%s/us?format=clash" % secret,
                "sub_json": "https://us.example.com:2096/sub%s/us?format=json" % secret,
                "ssh_port": "22", "acme_port": "80", "server_ip": "203.0.113.10",
                "inbounds": [], "hop_range": "", "tls": [], "measured": {},
                "links": ["anytls://%s@us.example.com:8443?security=tls#T" % secret],
            }
            snapshot = copy.deepcopy(d)
            rd = render_report.redact_data(d)
            self.assertEqual(d, snapshot, "redact 不得原地改入参")
            for text in (render_report.render_md(rd), render_report.render_html(rd)):
                self.assertNotIn(secret, text)


# ---------------------------------------------------------------- 测速 URL 性质

class TestBenchUrlProperties(unittest.TestCase):
    def test_cloudflare_bytes_capped_below_100m(self):
        for size in (1, 10, 50, 95, 100, 101, 200):
            url = bench_nodes.format_tp_url(bench_nodes.DEFAULT_TP_URL, size)
            nbytes = int(url.rsplit("bytes=", 1)[1])
            self.assertLess(nbytes, 100_000_000, url)
            self.assertGreater(nbytes, 0)

    def test_non_cloudflare_templates_not_capped(self):
        url = bench_nodes.format_tp_url("https://proof.ovh.net/files/%dMb.dat", 100)
        self.assertTrue(url.endswith("files/100Mb.dat"))
        url = bench_nodes.format_tp_url("https://x.test/dl?mb={mb}", 100)
        self.assertTrue(url.endswith("mb=100"))


# ---------------------------------------------------------------- ss 输出解析性质

class TestParseListenProperties(unittest.TestCase):
    def test_port_at_eol_and_ip_octets_not_mistaken(self):
        # 行尾无空格的端口（输出被截断/无 peer 列时）也必须被认出来；
        # IP 的八位组不是端口，不能把 192.168.1.100 误报成端口。
        cases = {
            "LISTEN 0 4096 *:8443": {8443},
            "LISTEN 0 4096 192.168.1.100:22 0.0.0.0:*": {22},
            "LISTEN 0 4096 [::]:2053 [::]:*": {2053},
            "LISTEN 0 128 0.0.0.0:80 0.0.0.0:*": {80},
        }
        for line, want in cases.items():
            self.assertEqual(check_ports.parse_listen(line), want, line)

    def test_random_listen_lines(self):
        rng = random.Random(11)
        for _ in range(40):
            ports = rng.sample(range(1, 65536), rng.randint(1, 5))
            block = "\n".join("LISTEN 0 4096 *:%d *:*" % p for p in ports)
            self.assertEqual(check_ports.parse_listen(block), set(ports))


# ---------------------------------------------------------------- env 解析性质

class TestEnvParseProperties(unittest.TestCase):
    def _load(self, text):
        fd, path = tempfile.mkstemp(suffix=".env")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            # 清掉环境里可能存在的白名单键，保证只测文件解析本身
            with mock.patch.dict(os.environ, {}, clear=True):
                return ssh_run.load_env(path)
        finally:
            os.remove(path)

    def test_inline_comment_and_quoted_hash(self):
        rng = random.Random(21)
        for _ in range(30):
            port = rng.randint(1024, 65000)
            cfg = self._load("ANYTLS_PORT=%d  # TCP 主力\n" % port)
            self.assertEqual(cfg["ANYTLS_PORT"], str(port))
            cfg = self._load('PANEL_PASS="ab#%dcd"\n' % port)
            self.assertEqual(cfg["PANEL_PASS"], "ab#%dcd" % port)

    def test_empty_duplicate_and_plain_hash(self):
        cfg = self._load("REALITY_PORT=\nDOMAIN=a.com\nDOMAIN=b.com\nPANEL_PASS=ab#cd\n")
        self.assertEqual(cfg["REALITY_PORT"], "", "显式留空必须保留（关节点语义）")
        self.assertEqual(cfg["DOMAIN"], "b.com", "重复键后者胜")
        self.assertEqual(cfg["PANEL_PASS"], "ab#cd", "无空格的 # 不是注释")


# ---------------------------------------------------------------- 跨模块不变量

class TestCrossModuleInvariants(unittest.TestCase):
    """同一批事实在六个地方各写一遍（node_specs / check_ports / rotate_port /
    render_report / setup_base.sh / verify_nodes.sh），任意一边漂移都会在
    部署时以「建了节点却没开防火墙」之类难查的形式爆发。这里把它们钉死。"""

    DEPLOYABLE = {"anytls", "hysteria2", "vless", "shadowsocks", "tuic"}
    NODE_PORT_KEYS = {"ANYTLS_PORT", "HY2_PORT", "REALITY_PORT", "SS_PORT", "TUIC_PORT"}

    def test_all_modules_cover_same_node_set(self):
        specs = deploy_nodes.node_specs(_cfg(
            "XM1", REALITY_PORT=2053, SS_PORT=2087, TUIC_PORT=8443))
        self.assertEqual({s["type"] for s in specs}, self.DEPLOYABLE)
        # render 的协议元信息覆盖全部可部署协议，且传输层一致（SS 列为 TCP，
        # 它同时跑 UDP relay，防火墙双开由 firewall_protos 单独保证）
        self.assertTrue(self.DEPLOYABLE <= set(render_report.PROTO_META))
        # rotate 的 NODE_MAP 类型集与可部署集完全一致
        self.assertEqual({v[2] for v in rotate_port.NODE_MAP.values()}, self.DEPLOYABLE)
        # rotate 每个节点键唯一指向一个配置键，五节点五键不串
        self.assertEqual({v[0] for v in rotate_port.NODE_MAP.values()}, self.NODE_PORT_KEYS)
        # check_ports 的节点端口键集合与 NODE_PORT_KEYS 一致（面板/订阅是另外两键)
        node_keys = {k for k, _, _ in check_ports.PORT_SPECS} - {"PANEL_PORT", "SUB_PORT"}
        self.assertEqual(node_keys, self.NODE_PORT_KEYS)

    def test_transports_agree_across_modules(self):
        rotate_proto = {}
        for cfg_key, proto, ib_type in rotate_port.NODE_MAP.values():
            rotate_proto.setdefault(ib_type, set()).add(proto)
        check_proto = {k: p for k, _, p in check_ports.PORT_SPECS}
        key2type = {"ANYTLS_PORT": "anytls", "REALITY_PORT": "vless",
                    "SS_PORT": "shadowsocks", "HY2_PORT": "hysteria2", "TUIC_PORT": "tuic"}
        for cfg_key, ib_type in key2type.items():
            want = render_report.proto_transport(ib_type).lower()
            self.assertEqual(rotate_proto[ib_type], {want}, ib_type)
            self.assertEqual(check_proto[cfg_key], want, ib_type)
        # SS 防火墙必须 tcp+udp 双开（relay），其余单开
        self.assertEqual(rotate_port.firewall_protos("shadowsocks", "tcp"), ["tcp", "udp"])
        for ib_type, proto in (("anytls", "tcp"), ("vless", "tcp"),
                               ("hysteria2", "udp"), ("tuic", "udp")):
            self.assertEqual(rotate_port.firewall_protos(ib_type, proto), [proto])

    def test_no_443_in_defaults_pools_or_example(self):
        defaults = deploy_nodes.node_specs(_cfg("XM2"))
        self.assertNotIn(443, {s["port"] for s in defaults})
        self.assertNotIn(443, rotate_port.TCP_POOL)
        self.assertNotIn(443, rotate_port.UDP_POOL)
        with open(os.path.join(ROOT, "examples", "deploy.env.example"),
                  encoding="utf-8") as fh:
            example = fh.read()
        for key in ("ANYTLS_PORT", "HY2_PORT", "PANEL_PORT", "SUB_PORT"):
            m = re.search(r"^%s=(\d+)" % key, example, re.M)
            self.assertIsNotNone(m, key)
            self.assertNotEqual(int(m.group(1)), 443, key)

    def test_shell_scripts_reference_each_optional_port(self):
        # setup_base.sh 按可选端口写防火墙、verify_nodes.sh 按可选端口查监听：
        # 新增/改名任一可选键而漏改 shell，这组测试会先红。
        for name in ("setup_base.sh", "verify_nodes.sh"):
            with open(os.path.join(ROOT, "scripts", name), encoding="utf-8") as fh:
                text = fh.read()
            for key in ("REALITY_PORT", "SS_PORT", "TUIC_PORT"):
                self.assertIn(key, text, "%s 没有处理 %s" % (name, key))


# ---------------------------------------------------------------- 文档不变量

def _compat_table_matches_code(testcase, filename):
    """文件里的兼容性表必须与 render_report.CLIENT_SUPPORT 逐格一致。
    test_sui.py 已锁 README；SKILL.md 里是同一张表的第二份副本，同样要锁，
    否则改了代码只更新 README 时 SKILL 会静默漂移。"""
    with open(os.path.join(ROOT, filename), encoding="utf-8") as fh:
        text = fh.read()
    lines = [l.strip() for l in text.splitlines() if l.strip().startswith("|")]
    hi = next(i for i, l in enumerate(lines) if "AnyTLS" in l and "Hysteria2" in l)
    header = [c.strip() for c in lines[hi].strip("|").split("|")]
    label2proto = {v[0]: k for k, v in render_report.PROTO_META.items()}
    cols = [label2proto.get(h) for h in header[1:]]
    testcase.assertNotIn(None, cols, "%s 表头有未知协议：%s" % (filename, header))
    code = dict(render_report.CLIENT_SUPPORT)
    rows = 0
    for line in lines[hi + 2:]:
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) != len(header):
            break
        name, vals = cells[0], cells[1:]
        match = [k for k in code if name.split("（")[0].split(" ≥")[0][:6] in k]
        testcase.assertTrue(match, "%s 的客户端 %r 不在 CLIENT_SUPPORT" % (filename, name))
        for proto, got in zip(cols, vals):
            testcase.assertEqual(got, code[match[0]].get(proto),
                                 "%s %s/%s" % (filename, name, proto))
        rows += 1
    testcase.assertGreaterEqual(rows, 5)


class TestDocInvariants(unittest.TestCase):
    def test_skill_compat_table_matches_code(self):
        _compat_table_matches_code(self, "SKILL.md")

    def test_skill_version_is_semver(self):
        with open(os.path.join(ROOT, "SKILL.md"), encoding="utf-8") as fh:
            head = fh.read(2000)
        m = re.search(r"^  version: (\d+\.\d+\.\d+)$", head, re.M)
        self.assertIsNotNone(m, "SKILL.md frontmatter 缺 semver version")


if __name__ == "__main__":
    unittest.main(verbosity=2)
