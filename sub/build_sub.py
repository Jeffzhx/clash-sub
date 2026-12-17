#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_sub.py —— 每日从 GitLab 仓库 free9999/ipupdate（master）的
backup/img/1/2/ipp/ 下 5 个目录（clash.meta2 / hysteria / hysteria2 / quick / shadowquic）
抓取全部配置，统一转成 mihomo 节点，按国家过滤、两级去重后整合成一份
**不带分流规则**的 Clash / mihomo 订阅。

同一份抓取、同一个脚本，用 --mode 产出两种订阅：
    --mode only    --country US   只保留 server 位于美国（US）的节点（us 分支）
    --mode exclude --country US   排除美国节点、保留其余全部（non-us 分支）
exclude 模式下节点名前缀用各节点自己的国家码（FR-hy2-1），国家未知用 XX-。

和旧订阅（Jeffzhx/clash-sub@main，全国家、带 CN 分流、每 2 天）的区别：
    1. 只抓 ipp 那套目录下的 5 个文件夹（多了 shadowquic）；
    2. 按国家过滤（离线 GeoLite2-Country 判定，域名节点先 DNS 解析再判定）；
    3. 不带分流规则 —— 没有 GEOSITE/GEOIP/private 等规则，只有一条 MATCH 兜底，
       所有流量走「节点选择」里选中的节点；
    4. 每天跑一次。

关键设计（都是旧项目踩过坑换来的，改动前先读）：
    1. **按内容判协议，不按目录名**。上游会轮换目录里的内容（quick/ 里曾出现
       anytls、mieru），一律读 type 字段 / JSON 结构。
    2. **字段白名单**。上游 clash.meta2 给 hysteria2 写过 hysteria v1 的
       `protocol: udp`；shadowquic 原生配置的字段名与 mihomo 不同（见下）。
       只放行核实过的字段，裁剪留痕在 node_report.json。
    3. **shadowquic 必须改名**（写错会被 mihomo 静默忽略，节点看着在、永远连不上）：
           addr              -> server + port
           server-name       -> sni
           congestion-control-> congestion-controller
           over-stream       -> udp-over-stream
           initial-mtu       -> 无对应字段，丢弃
       ⚠ 已知事实：mihomo 的 shadowquic 出站强制 JLS，与这批 0.2.x 代服务端
       握手不兼容（旧项目实测报 tls: jls authentication failed）。节点仍照收，
       能不能通交给运行时 url-test 自己淘汰。
    4. **两级去重**：先按规范化内容 sha256 去纯拷贝，再按
       (type, server, port, username, 凭据) 做语义去重（跨格式同节点）。
    5. **节点名按源目录槽位**（US-hy-1 / FR-hy2-1 / XX-qk-2 ...），某个节点掉了
       不会让其它节点的名字整体漂移。
    6. **必须 ipv6: true**：只要收了 IPv6 节点，mihomo 的 ipv6:false 会让内核
       拒绝直连 IPv6 节点。

国家判定口径（only / exclude 共用）：
    - IP 字面量：直接查 GeoLite2-Country 的 country / registered_country。
    - 域名：DNS 解析（跳过私有/保留地址）后逐个查库，得到国家码集合；
      **任一解析 IP 在美国即视为美国**（exclude 时保守丢弃）；解析不到 -> 空集。
    - exclude 模式下国家码为空集的节点照收，名字前缀 XX，报告 country=null。

抓取方式：
    --src-dir DIR   从本地目录读（workflow 里用 git 稀疏检出上游，一次请求拿全，
                    避开 GitLab raw 的 429 限流）；给定时不做任何网络抓取。
    不带 --src-dir  远程模式：GitLab API 递归枚举 + raw 下载（429 退避重试，
                    单文件失败自动改用 files API）。

用法：
    python sub/build_sub.py --src-dir /path/to/ipupdate --mode only    --country US --out us.yaml
    python sub/build_sub.py --src-dir /path/to/ipupdate --mode exclude --country US --out nonus.yaml
    python sub/build_sub.py                 # 远程模式，默认 --mode only --country US
    python sub/build_sub.py --dry-run       # 只打印，不写文件
"""

from __future__ import annotations

import argparse
import atexit
import datetime
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

# --------------------------------------------------------------------------- #
# 上游地址与抓取范围
# --------------------------------------------------------------------------- #

PROJECT_ENC = "free9999%2Fipupdate"
BRANCH = "master"                     # GitLab 上该项目默认分支是 master（已确认）
RAW_BASE = f"https://gitlab.com/free9999/ipupdate/-/raw/{BRANCH}/"
API_TREE = f"https://gitlab.com/api/v4/projects/{PROJECT_ENC}/repository/tree"
FILES_API = f"https://gitlab.com/api/v4/projects/{PROJECT_ENC}/repository/files"

# 该仓库存在三套同名目录（root / backup/.../ip / backup/.../ipp），内容并不相同。
# 本订阅只要 ipp 这一套。
PREFIX = "backup/img/1/2/ipp/"

# 抓取顺序 = 去重时的优先级：同一个节点在多处出现时，先出现的那个保留其字段。
WANT_DIRS = ["clash.meta2", "hysteria", "hysteria2", "quick", "shadowquic"]

# 目录缩写 -> 节点名前缀
DIR_ABBR = {
    "clash.meta2": "cm2",
    "hysteria": "hy",
    "hysteria2": "hy2",
    "quick": "qk",
    "shadowquic": "sq",
}

# 各目录在 ipp 里的「文件名 + 编号上限」，API 枚举失败时的兜底清单用它生成
_DIR_SPEC = {
    "clash.meta2": ("config.yaml", 6),
    "hysteria": ("config.json", 4),
    "hysteria2": ("config.json", 4),
    "quick": ("config.yaml", 4),
    "shadowquic": ("client.yaml", 2),
}
FALLBACK_FILES = [
    f"{PREFIX}{d}/{i}/{_DIR_SPEC[d][0]}"
    for d in WANT_DIRS
    for i in range(1, _DIR_SPEC[d][1] + 1)
]

CFG_RE = re.compile(r"\.(ya?ml|json)$", re.I)
USER_AGENT = "clash-us-sub-builder/1.0 (+github-actions)"

# --------------------------------------------------------------------------- #
# 过滤条件与协议支持
# --------------------------------------------------------------------------- #

TARGET_COUNTRY = "US"                 # 默认过滤依据的国家码（--country 可覆盖）

# 本订阅收这些（都能被 mihomo 原生解析）。
SUPPORTED_TYPES = {"hysteria", "hysteria2", "anytls", "mieru", "shadowquic"}

# 每种协议**允许出现**的字段白名单（字段名以 mihomo 为准）。
ALLOWED_FIELDS = {
    "hysteria": {
        "type", "server", "port", "ports", "protocol",
        "up", "down", "auth-str", "obfs", "alpn",
        "sni", "skip-cert-verify", "fingerprint", "ca", "ca-str",
        "recv-window-conn", "recv-window", "disable-mtu-discovery",
        "fast-open", "hop-interval",
    },
    "hysteria2": {
        "type", "server", "port", "ports", "password",
        "up", "down", "sni", "skip-cert-verify", "fingerprint",
        "alpn", "ca", "ca-str", "obfs", "obfs-password", "hop-interval",
        "initial-stream-receive-window", "max-stream-receive-window",
        "initial-connection-receive-window", "max-connection-receive-window",
    },
    "anytls": {
        "type", "server", "port", "password", "sni",
        "skip-cert-verify", "fingerprint", "client-fingerprint",
        "alpn", "ca", "ca-str", "udp",
        "idle-session-check-interval", "idle-session-timeout", "min-idle-session",
    },
    "mieru": {
        "type", "server", "port", "port-range", "transport",
        "username", "password", "multiplexing", "handshake-mode",
        "traffic-pattern", "udp",
    },
    # 字段名以 mihomo 官方文档 /config/proxies/shadowquic 为准
    "shadowquic": {
        "type", "server", "port", "username", "password",
        "sni", "alpn", "quic-versions", "udp-over-stream", "zero-rtt",
        "keep-alive-interval", "congestion-controller",
        "up", "down", "cwnd", "bbr-profile",
        "max-datagram-frame-size", "max-open-streams",
        "recv-window-conn", "recv-window", "disable-mtu-discovery", "udp",
    },
}

# 策略组名（rules 里会引用，改名要同步改 rules）
G_MANUAL = "节点选择"
G_AUTO = "自动选择"

# 离线 GeoIP 国家库（拿不到就无法按国家过滤 -> 直接中止，不覆盖现有订阅）。
# 必须用 GeoLite2-Country 这类返回真实 ISO 国家码的库：
#   ⚠ Loyalsoldier/geoip 的 Country.mmdb 会把 8.8.8.8 / 1.1.1.1 这类 IP 标成
#     GOOGLE / CLOUDFLARE / PRIVATE 等「分类码」而不是国家码，拿它判国家会误杀。
# 环境变量 MMDB_URL 可用逗号分隔多个地址覆盖此列表；GEOIP_MMDB 可指向本地文件。
MMDB_URLS = [
    "https://raw.githubusercontent.com/P3TERX/GeoLite.mmdb/download/GeoLite2-Country.mmdb",
    "https://github.com/P3TERX/GeoLite.mmdb/raw/download/GeoLite2-Country.mmdb",
    "https://cdn.jsdelivr.net/gh/P3TERX/GeoLite.mmdb@download/GeoLite2-Country.mmdb",
]


# --------------------------------------------------------------------------- #
# 网络
# --------------------------------------------------------------------------- #

def http_get(url: str, timeout: int = 30, retries: int = 4) -> bytes:
    """GET 一个 URL。对 429 尊重 Retry-After 退避；4xx（除 429）不重试。"""
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                # GitLab / GitHub 都会拒绝没有 UA 的请求
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 401, 403, 404, 410):
                break                     # 文件不存在之类，重试没意义
            if i == retries - 1:
                break
            if e.code == 429:
                ra = (e.headers.get("Retry-After") or "").strip()
                wait = float(ra) if ra.isdigit() else 5.0 * (i + 1)
                wait = min(wait, 60.0)
            else:
                wait = 2.0 * (i + 1)
            time.sleep(wait)
        except Exception as e:            # noqa: BLE001 - 网络异常种类多，统一重试
            last = e
            if i < retries - 1:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET 失败: {url} ({last!r})")


def decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_text_remote(path: str, timeout: int = 30) -> str:
    """远程取一个源文件：先 raw，失败再试 GitLab files API。"""
    urls = [
        RAW_BASE + urllib.parse.quote(path),
        f"{FILES_API}/{urllib.parse.quote(path, safe='')}/raw?ref={BRANCH}",
    ]
    last = None
    for url in urls:
        try:
            return decode_text(http_get(url, timeout=timeout))
        except Exception as e:            # noqa: BLE001
            last = e
    raise RuntimeError(f"下载失败: {last}")


def dir_of(path: str) -> str:
    """取仓库相对路径属于 WANT_DIRS 里的哪个目录（必须先剥掉 PREFIX）。"""
    rel = path[len(PREFIX):] if path.startswith(PREFIX) else path
    first = rel.split("/", 1)[0]
    return first if first in WANT_DIRS else ""


def wanted_path(path: str) -> bool:
    if not path.startswith(PREFIX) or not CFG_RE.search(os.path.basename(path)):
        return False
    return dir_of(path) in WANT_DIRS


def natural_key(s: str):
    """让 .../quick/2 排在 .../quick/10 前面。"""
    parts = re.split(r"(\d+)", s)
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts]


def _path_sort_key(p: str):
    order = {d: i for i, d in enumerate(WANT_DIRS)}
    return (order.get(dir_of(p), 99), natural_key(p))


def list_local_files(src_dir: str) -> list[str]:
    """从本地稀疏检出的仓库目录里列出目标文件（仓库相对路径）。"""
    base = os.path.join(src_dir, *PREFIX.strip("/").split("/"))
    out: list[str] = []
    for d in WANT_DIRS:
        dd = os.path.join(base, d)
        if not os.path.isdir(dd):
            continue
        for root, _dirs, files in os.walk(dd):
            for fn in files:
                if CFG_RE.search(fn):
                    rel = os.path.relpath(os.path.join(root, fn), src_dir)
                    out.append(rel.replace(os.sep, "/"))
    out.sort(key=_path_sort_key)
    return out


def list_remote_files(timeout: int = 30) -> tuple[list[str], str]:
    """用 GitLab API 递归枚举目标文件；API 不可用时退回兜底清单。"""
    try:
        found: list[str] = []
        for page in range(1, 11):         # 全仓库约 400 条，每页 100，10 页足够
            url = f"{API_TREE}?recursive=true&per_page=100&page={page}"
            data = json.loads(http_get(url, timeout=timeout).decode("utf-8"))
            if not data:
                break
            for e in data:
                p = e.get("path") or ""
                if e.get("type") == "blob" and wanted_path(p):
                    found.append(p)
            if len(data) < 100:
                break
        if found:
            found.sort(key=_path_sort_key)
            return found, "GitLab API 枚举"
    except Exception as e:                # noqa: BLE001
        print(f"[提示] GitLab API 枚举失败（{type(e).__name__}: {e}），改用兜底清单")
    fb = sorted([p for p in FALLBACK_FILES if wanted_path(p)], key=_path_sort_key)
    return fb, "兜底清单"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #

def _load_any(text: str):
    s = text.lstrip()
    if s.startswith("{") or s.startswith("["):
        return json.loads(text)
    return yaml.safe_load(text)


def _mbps(value):
    """'11 Mbps' / '11 mbps' / 11 -> 11"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"(\d+)", str(value))
    return int(m.group(1)) if m else None


def _seconds(value):
    """'300s' / 120 -> 300 / 120"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"(\d+)", str(value))
    return int(m.group(1)) if m else None


def _as_list(value):
    """源里 alpn 有时是 'h3' 字符串、有时是 ['h3']，mihomo 只认列表。"""
    if value is None:
        return None
    if isinstance(value, list):
        return value
    return [value]


def _drop_empty(d: dict) -> dict:
    """删掉 None / '' / {}。注意不能误伤 0 和 False。"""
    return {k: v for k, v in d.items() if v is not None and v != "" and v != {}}


def normalize_host(h) -> str:
    """统一 host：去空白、去方括号、转小写。"""
    return str(h).strip().strip("[]").lower()


def is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def is_ipv6(host: str) -> bool:
    return ":" in host


def split_host_port(addr, default_port=None):
    """拆 '1.2.3.4:443' / '[2001:db8::1]:443' / 'host' / 裸 IPv6"""
    addr = str(addr or "").strip()
    if addr.startswith("["):
        host, _, rest = addr[1:].partition("]")
        port = rest.lstrip(":") or default_port
        return host, int(port) if port else None
    if addr.count(":") == 1:
        host, _, port = addr.partition(":")
        return host, int(port) if port else default_port
    if ":" in addr:                       # 裸 IPv6，无端口
        return addr, default_port
    return addr, default_port


def fmt_addr(host: str, port) -> str:
    """打印用：IPv6 加方括号，否则 host:port 看着像两段。"""
    return f"[{host}]:{port}" if ":" in str(host) else f"{host}:{port}"


# --------------------------------------------------------------------------- #
# 解析：各种输入格式 -> mihomo 原生节点
# --------------------------------------------------------------------------- #

def normalize_proxy(p: dict, src: str) -> dict:
    """收一个「看起来已经是 mihomo 节点」的 dict，做字段清洗。只清不造。"""
    n = {k: v for k, v in p.items() if k != "name" and not str(k).startswith("_")}
    n["type"] = str(n.get("type", "")).strip().lower()
    n["server"] = normalize_host(n.get("server", ""))
    if "port" in n:
        try:
            n["port"] = int(n["port"])
        except (TypeError, ValueError):
            pass
    for k in ("up", "down"):
        if k in n:
            n[k] = _mbps(n[k])
    if "alpn" in n:
        n["alpn"] = _as_list(n["alpn"])
    n["_src"] = src
    return _drop_empty(n)


def parse_hysteria1(d: dict, src: str) -> dict:
    """hysteria1 原生 JSON（顶层 server / auth_str / server_name）-> mihomo hysteria。"""
    host, port = split_host_port(d.get("server", ""))
    node = {
        "type": "hysteria",
        "server": normalize_host(host),
        "port": port,
        "protocol": d.get("protocol") or "udp",
        "up": _mbps(d.get("up_mbps")),
        "down": _mbps(d.get("down_mbps")),
        "auth-str": d.get("auth_str"),
        "sni": d.get("server_name"),
        # 源默认就是宽松模式；显式写出来，免得客户端默认值不同导致连不上
        "skip-cert-verify": bool(d.get("insecure", True)),
        "alpn": _as_list(d.get("alpn")),
    }
    if d.get("obfs"):
        node["obfs"] = d["obfs"]
    if d.get("hop_interval"):
        node["hop-interval"] = _seconds(d["hop_interval"])
    node["_src"] = src
    return _drop_empty(node)


def parse_hysteria2(d: dict, src: str) -> dict:
    """hysteria2 原生 JSON（tls.sni / auth / bandwidth）-> mihomo hysteria2。"""
    host, port = split_host_port(d.get("server", ""))
    bw = d.get("bandwidth") or {}
    tls = d.get("tls") or {}
    udp = (d.get("transport") or {}).get("udp") or {}
    node = {
        "type": "hysteria2",
        "server": normalize_host(host),
        "port": port,
        "password": d.get("auth"),
        "up": _mbps(bw.get("up")),
        "down": _mbps(bw.get("down")),
        "sni": tls.get("sni"),
        "skip-cert-verify": (bool(tls.get("insecure", True))
                             if "insecure" in tls else None),
        "alpn": _as_list(tls.get("alpn")),
        "hop-interval": _seconds(udp.get("hopInterval")),
    }
    node["_src"] = src
    return _drop_empty(node)


def parse_shadowquic(d: dict, src: str) -> dict:
    """shadowquic 原生 client.yaml（outbound 段）-> mihomo shadowquic。

    字段改名（写错会被 mihomo 静默忽略，节点看似存在但永远连不上）：
        addr               -> server + port
        server-name        -> sni
        congestion-control -> congestion-controller
        over-stream        -> udp-over-stream
        initial-mtu        -> 无对应字段，丢弃
    """
    ob = d.get("outbound") or {}
    host, port = split_host_port(ob.get("addr", ""))
    node = {
        "type": "shadowquic",
        "server": normalize_host(host),
        "port": port,
        "username": ob.get("username"),
        "password": ob.get("password"),
        "sni": ob.get("server-name") if ob.get("server-name") is not None
               else ob.get("sni"),
        "alpn": _as_list(ob.get("alpn")),
        "zero-rtt": (ob.get("zero-rtt")
                     if isinstance(ob.get("zero-rtt"), bool) else None),
        "congestion-controller": ob.get("congestion-control")
                                 or ob.get("congestion-controller"),
        "udp-over-stream": (ob.get("over-stream")
                            if isinstance(ob.get("over-stream"), bool) else None),
    }
    node["_src"] = src
    return _drop_empty(node)


def unsupported_reason(t) -> str:
    return f"不支持的节点类型 -> {str(t or '').strip().lower() or '(空)'}"


def parse_file(text: str, src: str):
    """按**内容**判格式 —— 上游目录里的协议会轮换，不能按目录名判。

    返回 (节点列表, 备注列表)。备注解释「为什么这个文件没贡献/少贡献了节点」。
    """
    try:
        data = _load_any(text)
    except Exception as e:                # noqa: BLE001
        return [], [f"解析失败({type(e).__name__}: {e})"]

    if not isinstance(data, dict):
        return [], ["顶层不是对象"]

    # --- Clash / mihomo YAML：只取 proxies，它自带的端口/组/规则/DNS 全丢 ---
    if isinstance(data.get("proxies"), list):
        out, notes = [], []
        for p in data["proxies"]:
            if not isinstance(p, dict):
                notes.append("proxies 里有一项不是对象，已跳过")
                continue
            n = normalize_proxy(p, src)
            if n.get("type") in SUPPORTED_TYPES and n.get("server") and n.get("port"):
                out.append(n)
            else:
                note = unsupported_reason(n.get("type"))
                notes.append(note)
                print(f"  [跳过] {src}: {note}")
        if not out and not notes:
            notes.append("proxies 为空")
        return out, notes

    # --- shadowquic 原生 client.yaml（outbound 段）---
    ob = data.get("outbound")
    if isinstance(ob, dict) and (
        str(ob.get("type", "")).strip().lower() == "shadowquic"
        or "server-name" in ob or "addr" in ob
    ):
        n = parse_shadowquic(data, src)
        if n.get("server") and n.get("port"):
            return [n], []
        return [], ["缺少 outbound.addr"]

    # --- hysteria1 原生 JSON ---
    if "auth_str" in data and "server" in data:
        n = parse_hysteria1(data, src)
        return ([n] if n.get("server") and n.get("port") else []), \
               ([] if n.get("server") and n.get("port") else ["缺少 server/port"])

    # --- hysteria2 原生 JSON ---
    if "auth" in data and ("tls" in data or "bandwidth" in data) and "server" in data:
        n = parse_hysteria2(data, src)
        return ([n] if n.get("server") and n.get("port") else []), \
               ([] if n.get("server") and n.get("port") else ["缺少 server/port"])

    # --- 其它格式：本订阅不收，但要说清是哪种 ---
    for k in ("outbounds", "profiles", "inbounds"):
        if k in data:
            return [], [f"是 {k} 结构（sing-box/mieru 等），不在收录范围"]
    return [], ["无法识别的格式"]


# --------------------------------------------------------------------------- #
# 去重
# --------------------------------------------------------------------------- #

def _payload(n: dict) -> dict:
    return {k: v for k, v in n.items() if not str(k).startswith("_")}


def sha_of(n: dict) -> str:
    """第一级：内容完全相同（与字段顺序无关）的纯拷贝。"""
    return hashlib.sha256(
        json.dumps(_payload(n), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def semantic_key(n: dict) -> str:
    """第二级：同一节点的不同格式写法。

    同一台服务器可能在 clash.meta2 里是 YAML、在 hysteria2 里是原生 JSON，
    两边字段名不同（auth-str vs password）、字段集也不同，sha 对不上。
    所以再用 (type, server, port, 用户名, 凭据) 做一次语义去重。
    ⚠ 不能只用 (type, server, port)：同一 host:port 上可能有不同密码的节点。
    """
    cred = (n.get("password") or n.get("auth-str") or n.get("uuid") or "")
    return "|".join([
        str(n.get("type", "")).lower(),
        normalize_host(n.get("server", "")),
        str(n.get("port", "")),
        str(n.get("username") or ""),
        str(cred),
    ]).lower()


def dedup(nodes: list):
    """返回 (唯一节点列表, sha 重复, 语义重复)。"""
    seen_sha, seen_sem = set(), {}
    uniq, dup_sha, dup_sem = [], [], []
    for n in nodes:
        h = sha_of(n)
        if h in seen_sha:
            dup_sha.append({"src": n.get("_src"), "type": n.get("type"),
                            "server": n.get("server"), "port": n.get("port")})
            continue
        seen_sha.add(h)
        k = semantic_key(n)
        if k in seen_sem:
            dup_sem.append({"src": n.get("_src"), "dup_of": seen_sem[k],
                            "type": n.get("type"), "server": n.get("server"),
                            "port": n.get("port")})
            continue
        seen_sem[k] = n.get("_src")
        uniq.append(n)
    return uniq, dup_sha, dup_sem


def sanitize(nodes: list) -> list:
    """按白名单裁字段。返回被丢弃的 (来源, 字段名, 值) 列表，供报告留痕。"""
    dropped = []
    for n in nodes:
        allowed = ALLOWED_FIELDS.get(str(n.get("type", "")).lower(), set())
        for k in [k for k in n if not str(k).startswith("_") and k not in allowed]:
            dropped.append({"src": n.get("_src"), "field": k, "value": n[k]})
            n.pop(k, None)
    return dropped


# --------------------------------------------------------------------------- #
# 国家判定（离线 Country.mmdb）
# --------------------------------------------------------------------------- #

def _cleanup_tmp(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _lookup_ip(db, ip: str):
    try:
        rec = db.get(ip) or {}
    except Exception:                     # noqa: BLE001
        return None
    cc = ((rec.get("country") or {}).get("iso_code")
          or (rec.get("registered_country") or {}).get("iso_code"))
    cc = str(cc).upper() if cc else ""
    # 只要真实 ISO 国家码（两位字母）；分类码（GOOGLE/CLOUDFLARE/PRIVATE）与
    # 匿名代理码（A1/A2/O1）一律当「未知」，避免误判
    return cc if (len(cc) == 2 and cc.isalpha()) else None


def open_mmdb(explicit_path: str | None, timeout: int = 45):
    """拿到一个可用的 maxminddb Reader；拿不到直接抛异常（按国家过滤是硬需求）。"""
    import maxminddb

    candidates = []
    if explicit_path:
        candidates.append(("参数 --mmdb", explicit_path, True))
    env_path = os.environ.get("GEOIP_MMDB", "").strip()
    if env_path and env_path != explicit_path:
        candidates.append(("环境变量 GEOIP_MMDB", env_path, True))
    env_urls = [u.strip() for u in os.environ.get("MMDB_URL", "").split(",") if u.strip()]
    for u in (env_urls or MMDB_URLS):
        candidates.append(("下载", u, False))

    errors = []
    for kind, target, is_local in candidates:
        try:
            if is_local:
                if not os.path.isfile(target):
                    raise FileNotFoundError(target)
                path = target
                label = target
            else:
                blob = http_get(target, timeout=timeout, retries=2)
                # maxminddb 3.x 的 open_database 只接受文件路径，先落临时文件
                fd, path = tempfile.mkstemp(prefix="Country-", suffix=".mmdb")
                with os.fdopen(fd, "wb") as f:
                    f.write(blob)
                atexit.register(_cleanup_tmp, path)
                label = target
            db = maxminddb.open_database(path)
            # 冒烟：8.8.8.8 必须查到两位 ISO 国家码（US），否则这不是国家库
            smoke = _lookup_ip(db, "8.8.8.8")
            if not smoke:
                raise ValueError("不是 ISO 国家码库（疑似分类库），无法用于国家过滤")
            print(f"[GeoIP] 已加载国家库（{kind}）: {label}")
            return db
        except Exception as e:            # noqa: BLE001
            errors.append(f"{target}: {type(e).__name__}: {e}")
            print(f"[提示] 国家库不可用（{kind}）{target}: {type(e).__name__}: {e}")
    raise RuntimeError("没有可用的国家库（Country.mmdb）：" + "; ".join(errors))


def country_of(host: str, db, cache: dict):
    """判定 server 涉及的国家。

    返回 (国家码列表, 解析到的全部 IP 列表)：
    - IP 字面量：直接查库，国家码列表 0 或 1 个元素。
    - 域名：DNS 解析（A/AAAA，跳过私有/保留地址）后逐个查库，按出现顺序去重。
      解析不到 -> ([], [])。
    """
    h = normalize_host(host)
    if h in cache:
        return cache[h]
    ips: list[str] = []
    if is_ip_literal(h):
        ips = [h]
    else:
        try:
            infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
            seen = set()
            for info in infos:
                ip = str(info[4][0]).split("%")[0]
                if ip in seen:
                    continue
                seen.add(ip)
                # 跳过私有/保留地址（本机若开着 fake-ip 代理，解析域名会拿到
                # 198.18.x.x 这类假地址；这种结果不能用来判国家）
                try:
                    if not ipaddress.ip_address(ip).is_global:
                        continue
                except ValueError:
                    continue
                ips.append(ip)
        except Exception:                 # noqa: BLE001 - 解析失败按未知处理
            ips = []
    ccs: list[str] = []
    for ip in ips:
        cc = _lookup_ip(db, ip)
        if cc and cc not in ccs:
            ccs.append(cc)
    res = (ccs, ips)
    cache[h] = res
    return res


# --------------------------------------------------------------------------- #
# 命名
# --------------------------------------------------------------------------- #

def source_slot(src: str):
    """从仓库相对路径里取出 (目录缩写, 槽位)。

    'backup/img/1/2/ipp/hysteria/1/config.json' -> ('hy', '1')
    """
    parts = str(src).split("/")
    for i, seg in enumerate(parts):
        if seg in WANT_DIRS:
            return DIR_ABBR[seg], ("/".join(parts[i + 1:-1]) or "0")
    return (parts[0] if parts else "node"), ""


def assign_names(nodes: list, labels: list) -> None:
    """按**源目录槽位**命名：US-hy-1 / FR-hy2-1 / XX-qk-2 ...

    labels 与 nodes 一一对应：only 模式统一是目标国家码（US）；
    exclude 模式是各节点自己的国家码（未知用 XX）。

    为什么不用「按协议计数」：那样一旦某个节点掉了，后面所有节点的编号都会
    整体前移，用户手动钉死的选择就串位了。按源槽位命名则一个萝卜一个坑。

    重名会让整个配置加载失败，所以同一槽位解析出多个节点时加 -a/-b 后缀。
    """
    from collections import Counter

    bases = []
    for n in nodes:
        abbr, sub = source_slot(n.get("_src", ""))
        bases.append(f"{abbr}-{sub}" if sub else abbr)

    total = Counter(bases)
    used: dict = {}
    for n, base, label in zip(nodes, bases, labels):
        if total[base] == 1:
            core = base
        else:
            k = used.get(base, 0)
            used[base] = k + 1
            core = f"{base}-{chr(ord('a') + k)}"
        name = f"{label}-{core}"

        ordered = {"name": name}
        for k, v in n.items():
            if k != "name" and not str(k).startswith("_"):
                ordered[k] = v
        n.clear()
        n.update(ordered)


# --------------------------------------------------------------------------- #
# 组装订阅（不带分流规则）
# --------------------------------------------------------------------------- #

def build_dns() -> dict:
    """DNS 只负责解析，不承担分流。与旧订阅保持一致（已在 Verge 上跑通）。"""
    return {
        "enable": True,
        # ★ 必须 true：收了 IPv6 节点，dns.ipv6=false 会让它们解析/直连失败
        "ipv6": True,
        "enhanced-mode": "fake-ip",
        "fake-ip-range": "198.18.0.1/16",
        "respect-rules": True,
        "default-nameserver": ["223.5.5.5", "119.29.29.29"],
        "nameserver": ["https://dns.alidns.com/dns-query", "https://doh.pub/dns-query"],
        "proxy-server-nameserver": ["https://dns.alidns.com/dns-query",
                                    "https://doh.pub/dns-query"],
        "fallback": ["https://1.1.1.1/dns-query", "https://8.8.8.8/dns-query"],
        "fallback-filter": {
            "geoip": True,
            "geoip-code": "CN",
            "ipcidr": ["240.0.0.0/4", "0.0.0.0/32"],
        },
    }


def build_config(nodes: list) -> dict:
    names = [n["name"] for n in nodes]

    groups = [
        {
            "name": G_MANUAL,
            "type": "select",
            # 第一项就是默认值 -> 默认走自动择优；也能手动切到某个具体节点
            "proxies": [G_AUTO] + list(names),
        },
        {
            "name": G_AUTO,
            "type": "url-test",
            "url": "https://www.gstatic.com/generate_204",
            "interval": 300,
            "tolerance": 50,
            # 默认 true 表示「没用到就不体检」，会让首次请求撞上一个没测过的节点
            "lazy": False,
            # ★ 必须 list(names) 复制一份：同一个 list 对象会被 PyYAML 输出
            #   &id001 / *id001 锚点别名。
            "proxies": list(names),
        },
    ]

    # 不带分流规则：没有 GEOSITE/GEOIP/private 之类的规则，只有一条 MATCH 兜底，
    # 所有流量都走「节点选择」里选中的节点（默认 自动选择 -> 延迟最低的节点）。
    rules = [f"MATCH,{G_MANUAL}"]

    return {
        "log-level": "info",
        "mode": "rule",
        # ★ 只要收了 IPv6 节点就必须打开
        "ipv6": True,
        "unified-delay": True,
        "tcp-concurrent": True,
        "dns": build_dns(),
        "proxies": [dict(n) for n in nodes],
        "proxy-groups": groups,
        "rules": rules,
    }


def dump_yaml(obj) -> str:
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False,
                          default_flow_style=False, width=4096)


def header_comment(nodes: list, origins: list, labels: list, counts: dict,
                   source_desc: str, commit: str | None,
                   mode: str, country: str) -> str:
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if mode == "only":
        filt = f"仅保留 server 位于 {country} 的节点"
    else:
        filt = (f"排除 server 位于 {country} 的节点，保留其余全部"
                f"（节点名前缀 = 国家码，XX = 未知）")
    dist: dict = {}
    for lb in labels:
        dist[lb] = dist.get(lb, 0) + 1
    dist_str = " / ".join(f"{k} {v}" for k, v in dist.items())
    lines = [
        "# " + "=" * 72,
        "# 本文件由 GitHub Actions 自动生成 —— 请勿手工修改，下次运行会被覆盖。",
        "#",
        f"# 生成时间 : {now}",
        f"# 数据源   : https://gitlab.com/free9999/ipupdate @ {BRANCH}"
        + (f"（{commit}）" if commit else ""),
        f"# 抓取范围 : {PREFIX}{' / '.join(WANT_DIRS)}",
        f"# 抓取方式 : {source_desc}",
        f"# 过滤条件 : {filt}",
        f"# 节点数   : {len(nodes)} 个（解析 {counts['解析出节点']}，去重后 "
        f"{counts['去重后节点']}，纯拷贝重复 {counts['sha重复']}，跨格式重复 "
        f"{counts['语义重复']}，丢弃 {counts['丢弃节点']}）",
        f"# 国家分布 : {dist_str or '（无）'}",
        "# 分流规则 : 无（只有一条 MATCH 兜底，全部流量走「节点选择」）",
        "#",
        "# 节点来源（源文件 -> 节点名）:",
    ]
    for n, src in zip(nodes, origins):
        lines.append(
            f"#   {n['name']:<14} {n['type']:<11} "
            f"{fmt_addr(n['server'], n['port']):<24} <- {src or '?'}"
        )
    lines.append("#")
    lines.append("# 这些是公开的免费节点，随时可能失效或变慢 —— 自动选择组会自己挑活的。")
    lines.append("# " + "=" * 72)
    return "\n".join(lines) + "\n"


def git_commit_of(src_dir: str) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", src_dir, "log", "-1", "--format=%h %cI"],
            stderr=subprocess.DEVNULL, timeout=15,
        ).decode("utf-8", "replace").strip()
        return out or None
    except Exception:                     # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)          # 仓库根（脚本在 sub/ 下）

    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(root, "main.yaml"))
    ap.add_argument("--report", default=os.path.join(root, "node_report.json"))
    ap.add_argument("--mode", choices=["only", "exclude"], default="only",
                    help="only=只保留 --country 的节点（默认）；"
                         "exclude=排除 --country 的节点，保留其余全部")
    ap.add_argument("--country", default=TARGET_COUNTRY,
                    help=f"过滤依据的国家码（ISO 两位，默认 {TARGET_COUNTRY}）")
    ap.add_argument("--src-dir", default="",
                    help="本地稀疏检出的上游仓库目录；给了就不走网络抓取")
    ap.add_argument("--mmdb", default="",
                    help="本地 Country.mmdb 路径；不给自己下载")
    ap.add_argument("--timeout", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    country = args.country.strip().upper()
    if len(country) != 2 or not country.isalpha():
        print(f"[致命] --country 必须是两位 ISO 国家码，收到 {args.country!r}", file=sys.stderr)
        return 2

    # ---- 1. 枚举要抓的文件 ----
    commit = None
    if args.src_dir:
        src_dir = os.path.abspath(args.src_dir)
        files = list_local_files(src_dir)
        source_desc = f"本地稀疏检出（--src-dir）"
        commit = git_commit_of(src_dir)
        print(f"[1/6] 来源 {PREFIX}，本地目录待抓取 {len(files)} 个文件")
    else:
        files, source_desc = list_remote_files(args.timeout)
        print(f"[1/6] 来源 {PREFIX}，远程待抓取 {len(files)} 个文件（{source_desc}）")
    for f in files:
        print(f"        {f}")
    if not files:
        print("\n[致命] 没有找到任何源文件 —— 中止，不覆盖现有订阅。", file=sys.stderr)
        return 2

    # ---- 2. 抓取 + 解析 ----
    raw, errors, skipped, node_notes = [], [], [], []
    for idx, path in enumerate(files):
        try:
            if args.src_dir:
                fp = os.path.join(src_dir, *path.split("/"))
                with open(fp, "rb") as fh:
                    text = decode_text(fh.read())
            else:
                if idx:
                    time.sleep(0.7)       # 放慢节奏，降低 GitLab raw 429 概率
                text = fetch_text_remote(path, args.timeout)
        except Exception as e:            # noqa: BLE001
            errors.append({"file": path, "error": f"读取失败: {e}"})
            print(f"  [失败] {path}: 读取失败")
            continue
        nodes, notes = parse_file(text, path)
        if not nodes:
            reason = "; ".join(notes) or "无节点"
            skipped.append({"file": path, "reason": reason})
            print(f"  [跳过] {path}: {reason}")
            continue
        if notes:
            node_notes.append({"file": path, "notes": notes})
        for n in nodes:
            print(f"  [ok]   {path}: {n['type']} {fmt_addr(n['server'], n['port'])}")
        raw.extend(nodes)

    if not raw:
        print("\n[致命] 一个节点都没解析出来 —— 中止，不覆盖现有订阅。", file=sys.stderr)
        return 2

    # ---- 3. 两级去重 ----
    uniq, dup_sha, dup_sem = dedup(raw)
    print(f"[2/6] 解析出 {len(raw)} 个节点 -> 去重后 {len(uniq)} 个"
          f"（纯拷贝 {len(dup_sha)}，跨格式 {len(dup_sem)}）")
    for d in dup_sha:
        print(f"        重复(拷贝): {d['src']}")
    for d in dup_sem:
        print(f"        重复(跨格式): {d['src']}  ==  {d['dup_of']}")

    # ---- 4. 按国家过滤（only=只留 target / exclude=排除 target）----
    db = open_mmdb(args.mmdb or None, timeout=min(args.timeout, 60))
    cache: dict = {}
    kept, labels, dropped_out = [], [], []
    for n in uniq:
        ccs, all_ips = country_of(n["server"], db, cache)
        is_target = country in ccs
        keep = is_target if args.mode == "only" else not is_target
        if keep:
            label = country if args.mode == "only" else (ccs[0] if ccs else "XX")
            kept.append(n)
            labels.append(label)
            extra = ""
            if not is_ip_literal(n["server"]):
                extra = (f"（域名解析到 {','.join(all_ips)} -> {','.join(ccs) or '未知'}）"
                         if all_ips else "（域名未解析）")
            print(f"  [保留 {label}] {n['type']:<11} {fmt_addr(n['server'], n['port'])}{extra}")
        else:
            if args.mode == "only":
                why = ccs[0] if ccs else (
                    "域名未解析" if not is_ip_literal(n["server"]) and not all_ips else "国家未知")
            else:
                why = f"位于 {country}（exclude 排除）"
            dropped_out.append({"src": n.get("_src"), "type": n.get("type"),
                                "server": n.get("server"), "port": n.get("port"),
                                "country": ccs[0] if ccs else None, "countries": ccs,
                                "reason": why, "resolved_ips": all_ips})
            print(f"  [丢弃 {why}] {n['type']} {fmt_addr(n['server'], n['port'])} <- {n.get('_src')}")
    print(f"[3/6] 保留 {len(kept)} 个（mode={args.mode} country={country}） / 丢弃 {len(dropped_out)} 个")

    if not kept:
        print("\n[致命] 过滤后没有可保留的节点 —— 中止，不覆盖现有订阅。", file=sys.stderr)
        return 2

    # ---- 5. 裁字段 + 命名 + 组装 ----
    dropped = sanitize(kept)
    if dropped:
        print(f"        裁掉白名单外的字段 {len(dropped)} 处:")
        for d in dropped:
            print(f"          - {d['src']}: {d['field']} = {d['value']!r}")

    # assign_names() 会把 `_` 前缀的内部键清掉，源文件信息要**先**存下来
    origins = [n.get("_src") for n in kept]
    assign_names(kept, labels)
    cfg = build_config(kept)
    body = dump_yaml(cfg)

    counts = {
        "枚举文件": len(files),
        "解析出节点": len(raw),
        "去重后节点": len(uniq),
        "保留节点": len(kept),
        "丢弃节点": len(dropped_out),
        "sha重复": len(dup_sha),
        "语义重复": len(dup_sem),
        "裁掉字段": len(dropped),
        "解析失败": len(errors),
        "整文件跳过": len(skipped),
        "部分跳过": len(node_notes),
    }
    text_out = header_comment(kept, origins, labels, counts, source_desc, commit,
                              args.mode, country) + body

    print(f"[4/6] 节点清单:")
    for n in kept:
        print(f"        {n['name']:<14} {n['type']:<11} "
              f"{fmt_addr(n['server'], n['port'])}")
    ipv6_cnt = sum(1 for n in kept if is_ipv6(n["server"]))
    print(f"[5/6] IPv4 {len(kept) - ipv6_cnt} 个 / IPv6 {ipv6_cnt} 个（配置已强制 ipv6: true）")
    if errors or skipped or node_notes:
        print(f"[6/6] 未收录: 读取/解析失败 {len(errors)}，整文件跳过 {len(skipped)}，"
              f"文件内部分跳过 {len(node_notes)}")
        for e in errors:
            print(f"        ✗ {e['file']}: {e['error']}")
        for s in skipped:
            print(f"        - {s['file']}: {s['reason']}")
        for p in node_notes:
            print(f"        - {p['file']}: {'; '.join(p['notes'])}")

    # ---- 6. 落盘 ----
    by_type: dict = {}
    by_country: dict = {}
    for n, lb in zip(kept, labels):
        by_type[n["type"]] = by_type.get(n["type"], 0) + 1
        by_country[lb] = by_country.get(lb, 0) + 1

    report = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc)
                        .isoformat(timespec="seconds"),
        "upstream": f"https://gitlab.com/free9999/ipupdate @ {BRANCH}",
        "upstream_commit": commit,
        "fetch_mode": "local-src-dir" if args.src_dir else "remote",
        "enumerate": source_desc,
        "source_prefix": PREFIX,
        "dirs": WANT_DIRS,
        "filter": {"mode": args.mode, "country": country},
        "counts": counts,
        "by_type": by_type,
        "by_country": by_country,
        # 用 origins 而不是 n["_src"]：assign_names() 已经把 `_` 前缀的键清掉了
        "nodes": [{"name": n["name"], "type": n["type"], "server": n["server"],
                   "port": n["port"],
                   "country": None if labels[i] == "XX" else labels[i],
                   "src": origins[i]}
                  for i, n in enumerate(kept)],
        "filtered_out": dropped_out,
        "duplicates_sha": dup_sha,
        "duplicates_semantic": dup_sem,
        "dropped_fields": dropped,
        "errors": errors,
        "skipped": skipped,
        "partial_skips": node_notes,
    }

    if args.dry_run:
        print("\n[dry-run] 不写文件。生成的配置预览：\n")
        print(text_out)
        return 0

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text_out)
    with open(args.report, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n已生成: {args.out}")
    print(f"已生成: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
