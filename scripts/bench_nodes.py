#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本机真机拨测：把订阅里的每个节点都跑一遍，量延迟和**持续**吞吐。

为什么不用 6 秒窗口：TCP 慢启动前几秒还没爬满窗口，6 秒窗口会把带宽
低估 3~4 倍（实测 25 Mbps vs 真实 78 Mbps），据此选节点会得出完全相反的结论。
所以默认拉 100MB 整包。

用法：
    # 1. 先准备一个 mihomo 可执行文件（任何版本都行）
    # 2. 直接拿 Clash 订阅地址开跑
    python scripts/bench_nodes.py \
        --sub "https://<域名>:2096/<subPath>/<subId>?format=clash" \
        --mihomo /path/to/mihomo

    # 只测延迟，不跑吞吐（快）
    python scripts/bench_nodes.py --sub ... --mihomo ... --size 0

    # 指定输出
    python scripts/bench_nodes.py ... --out measured.json --rounds 5

原理：不解析 YAML，直接让 mihomo 以 proxy-provider 方式加载订阅，
再通过它的 RESTful API（/proxies/GLOBAL）逐个切换出口 —— 这样节点名、
凭据、协议参数全都由 mihomo 自己处理，脚本不需要认识任何协议。

⚠️ 本脚本必须**直连**跑：如果本机设了 HTTP_PROXY/HTTPS_PROXY，
   mihomo 拉订阅会走代理，测出来的就不是这条线路了。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

LAT_URL = "http://www.gstatic.com/generate_204"
DEFAULT_TP_URL = "https://speed.cloudflare.com/__down?bytes={bytes}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
NULL = os.devnull
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _free_port() -> int:
    """申请一个本机空闲 TCP 端口，避免与本机已运行的代理冲突。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def format_tp_url(tpl: str, size_mb: int) -> str:
    """把吞吐测速 URL 模板展开为实际下载链接。

    ⚠️ Cloudflare 的 `__down` 端点对 `bytes` >= 100000000 直接回 **403 + 1 字节**，
    而 104857600（正好 100MiB）就在这条线以上 —— 于是 `speed_download` 恒为 0，
    脚本把吞吐记成 0/None，看起来像"节点不通"（2026-11-28 实测）。
    取 99999999 字节（≈95.4 MiB）绕过这个上限，量级上仍是「跑满大文件」。
    """
    nbytes = size_mb * 1024 * 1024
    if "{bytes}" in tpl or "{mb}" in tpl:
        if "speed.cloudflare.com" in tpl:
            nbytes = min(nbytes, 99_999_999)
        return tpl.format(bytes=nbytes, mb=size_mb)
    if "%d" in tpl:
        return tpl % size_mb
    return tpl


def _api(ctrl_url: str, path: str, data=None, method="GET", timeout=10):
    req = urllib.request.Request(ctrl_url + path,
                                 data=json.dumps(data).encode() if data else None,
                                 method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    with _OPENER.open(req, timeout=timeout) as r:
        body = r.read().decode()
    return json.loads(body) if body else {}


def _curl(proxy_url: str, args: list[str], timeout: int = 60) -> str:
    # ⚠️ 必须带 UA：speed.cloudflare.com 对无 UA 的请求直接回 403，
    #    下载 1 字节 → speed_download≈0 → 吞吐全被记成 0（看起来像"节点不通"）。
    p = subprocess.run(["curl", "-s", "--noproxy", "", "-x", proxy_url,
                        "-A", UA] + args,
                       capture_output=True, text=True, timeout=timeout)
    return p.stdout.strip()


def latency(proxy_url: str) -> int | None:
    out = _curl(proxy_url, ["-o", NULL, "-w", "%{time_total}", "--max-time", "10", LAT_URL], 20)
    try:
        return round(float(out) * 1000)
    except ValueError:
        return None


def throughput(proxy_url: str, size_mb: int, tp_url: str = DEFAULT_TP_URL) -> float | None:
    url = format_tp_url(tp_url, size_mb)
    out = _curl(proxy_url, ["-o", NULL, "-w", "%{speed_download}",
                            "--max-time", str(max(30, size_mb * 3)), url],
                timeout=max(40, size_mb * 3))
    try:
        return round(float(out) * 8 / 1e6, 1)
    except ValueError:
        return None


def make_config_head(mixed_port: int, ctrl_port: int) -> str:
    return (
        f"mixed-port: {mixed_port}\n"
        "allow-lan: false\n"
        "mode: global\n"
        "log-level: error\n"
        "ipv6: false\n"
        f"external-controller: 127.0.0.1:{ctrl_port}\n"
    )


def fetch_proxies(sub_url: str) -> str:
    """下载 Clash 订阅，只抽出 `proxies:` 那一段。

    不引 PyYAML：订阅是 mihomo 生成的完整配置，只要顶层 `proxies:` 块即可，
    按行切比解析整个 YAML 稳（也更少依赖）。缩进 4 空格是 mihomo 的输出约定。
    """
    req = urllib.request.Request(sub_url, headers={"User-Agent": "clash.meta"})
    with _OPENER.open(req, timeout=30) as r:
        text = r.read().decode("utf-8", "replace")
    out, inside = [], False
    for line in text.splitlines():
        if not inside:
            if line.strip() == "proxies:":
                inside = True
                out.append("proxies:")
            continue
        if line and not line[0].isspace():   # 下一个顶层键，结束
            break
        out.append(line)
    if len(out) <= 1:
        raise RuntimeError("订阅里没找到 proxies: 段（确认地址带 ?format=clash）")
    return "\n".join(out) + "\n"


def wait_api(ctrl_url: str, proc, seconds=25) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            _api(ctrl_url, "/version", timeout=2)
            return True
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sub", required=True, help="Clash 格式订阅地址")
    ap.add_argument("--mihomo", required=True, help="mihomo 可执行文件路径")
    ap.add_argument("--rounds", type=int, default=3, help="延迟采样轮次（默认 3）")
    ap.add_argument("--size", type=int, default=100, help="吞吐测试文件大小 MB，0=跳过")
    ap.add_argument("--tp-url", default=DEFAULT_TP_URL,
                    help="吞吐测试 URL 模板（支持 {bytes} / {mb} / %%d，默认 Cloudflare 测速源）")
    ap.add_argument("--out", default="", help="结果写入的 JSON 路径")
    args = ap.parse_args()

    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
              "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(k, None)

    mixed_port = _free_port()
    ctrl_port = _free_port()
    while ctrl_port == mixed_port:
        ctrl_port = _free_port()
    ctrl_url = f"http://127.0.0.1:{ctrl_port}"
    proxy_url = f"http://127.0.0.1:{mixed_port}"

    work = tempfile.mkdtemp(prefix="bench-")
    try:
        body = fetch_proxies(args.sub)
    except Exception as e:  # noqa: BLE001
        print("拉订阅失败：%s" % e, file=sys.stderr)
        shutil.rmtree(work, ignore_errors=True)
        return 1
    with open(os.path.join(work, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(make_config_head(mixed_port, ctrl_port) + body + "rules:\n  - MATCH,GLOBAL\n")

    proc = subprocess.Popen([args.mihomo, "-d", work, "-f",
                             os.path.join(work, "config.yaml")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not wait_api(ctrl_url, proc):
            print("mihomo 起不来（检查 --mihomo 路径，或订阅地址是否可达）", file=sys.stderr)
            return 1
        nodes = [n for n in (_api(ctrl_url, "/proxies/GLOBAL").get("all") or [])
                 if n not in ("DIRECT", "REJECT", "COMPATIBLE", "PASS", "GLOBAL")]
        if not nodes:
            print("订阅里没解析出节点", file=sys.stderr)
            return 1
        print("节点：%s\n" % ", ".join(nodes))

        res = {}
        for n in nodes:
            _api(ctrl_url, "/proxies/GLOBAL", {"name": n}, "PUT")
            latency(proxy_url)  # 预热，丢掉
            lat = []
            for _ in range(args.rounds):
                lat.append(latency(proxy_url))
            mb = throughput(proxy_url, args.size, args.tp_url) if args.size else None
            res[n] = {"latency_ms": lat, "mbps": mb}
            print("  %-28s 延迟 %-22s 吞吐 %s"
                  % (n, "/".join(str(x) for x in lat),
                     ("%.1f Mbps" % mb) if mb else "—"), flush=True)

        print()
        print("%-28s %-10s %-12s %s" % ("节点", "延迟中位", "持续吞吐", "延迟样本"))
        for n, r in res.items():
            lat = [x for x in r["latency_ms"] if x]
            med = sorted(lat)[len(lat) // 2] if lat else None
            print("%-28s %-10s %-12s %s"
                  % (n, ("%d ms" % med) if med else "—",
                     ("%.1f Mbps" % r["mbps"]) if r["mbps"] else "—",
                     "/".join(str(x) for x in lat)))

        if args.out:
            # ⚠️ 落盘格式必须和 render_report.load_measured 对得上：
            #    latency_ms / throughput_mbps_sustained_100mb 都是「tag → 列表」的字典。
            #    之前这里直接 dump 了按节点嵌套的 res，render_report 读不到任何一行，
            #    报告里整节「实测记录」被静默省略（踩过一次）。
            import datetime
            out = {
                "measured_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M (UTC+8)"),
                "client": "mihomo（GLOBAL 组经 RESTful API 逐个切换）",
                "latency_ms": {n: r["latency_ms"] for n, r in res.items()},
                "throughput_mbps_sustained_100mb": {
                    n: [r["mbps"]] for n, r in res.items() if r["mbps"]
                },
            }
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(out, fh, ensure_ascii=False, indent=2)
            print("\n已写入 %s" % args.out)
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
