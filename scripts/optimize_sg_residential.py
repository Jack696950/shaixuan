#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新加坡住宅出口平衡筛选器（edgetunnel）

筛选原则：
1. 上游地区 SG 且带 RES 标记；
2. ip-api 必须确认 countryCode=SG、hosting=false、proxy=false；
3. A 类：ISP 命中新加坡住宅宽带运营商关键词；
   B 类：未命中 A 类，但也未命中明显机房/云服务关键词；
4. mobile=true 的地址不作为固定住宅宽带候选；
5. 只对通过属性核验的候选进行 TLS 探测；
6. A 类优先，B 类补充；最多 60 个，不为凑数放行可疑 IP；
7. 输出 add.txt、proxyip.txt、report.json、audit.csv。

注意：
- A/B 分类是启发式判断，不是对 IP 实际家庭用途的绝对证明。
- ip-api 的 hosting/proxy 字段也不是住宅身份认证。
- 仅使用 Python 标准库。
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import csv
import datetime as dt
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.request
from collections import Counter
from urllib.parse import quote

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT_DIR = os.path.join(os.path.dirname(HERE), "output")

PRIMARY_URL = os.environ.get(
    "PRIMARY_SOURCE",
    "https://raw.githubusercontent.com/Xiaobei09/proxyip/main/data/valid/all.txt",
)
SNAPSHOT_URL = os.environ.get(
    "SNAPSHOT_SOURCE",
    "https://raw.githubusercontent.com/PAzzxb/cf-residential-ips/main/"
    + quote("RES候选池_六地区.txt"),
)
IPAPI_BATCH_URL = (
    "http://ip-api.com/batch?"
    "fields=status,message,countryCode,isp,org,as,hosting,proxy,mobile,query"
)

# 明确属于新加坡本地接入/住宅宽带运营商品牌的关键词。
# 不在这里的 ISP 不会自动成为 A 类；符合其他条件时可进入 B 类观察池。
SG_RESIDENTIAL_ISP_KEYWORDS = (
    "singtel",
    "singapore telecommunications",
    "starhub",
    "myrepublic",
    "viewqwest",
    "whizcomms",
    "m1 limited",
    "m1 singapore",
)

# 明显的云、托管、机房、CDN 或数据中心特征。命中即剔除。
DATACENTER_KEYWORDS = (
    "datacenter",
    "data center",
    "datawave",
    "hosting",
    "hosted",
    "cloud",
    "cloud service",
    "server",
    "vps",
    "dedicated",
    "colocation",
    "colo ",
    "cdn",
    "g-core",
    "gcore",
    "byteplus",
    "bytevirt",
    "dromatics",
    "wap.ac",
    "fdcservers",
    # 以下名称出现在用户此前的 report.json 中；先列为人工复核项，
    # 避免仅凭 hosting=false 就自动放入住宅候选池。
    "webhorizon",
    "siberfy",
    "akari networks",
    "sakura ltd",
    "sakura link",
    "cyberjet",
    "coaxial cable",
    "vayne network",
    "aleksei fedorov",
)

ADDR_RE = re.compile(
    r"^(\d{1,3}(?:\.\d{1,3}){3}|\[[0-9A-Fa-f:]+\]):(\d{2,5})#(.+)$"
)
FLAG_REGION_RE = re.compile(r"^[\U0001F1E6-\U0001F1FF]{2}([A-Z]{2})")
PLAIN_REGION_RE = re.compile(r"^([A-Z]{2})(?:\s|←|-)")


def fetch_text(url: str, retries: int = 3, timeout: int = 60) -> str:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:
            last_err = exc
            print(f"  拉取失败({attempt}/{retries}): {url} -> {exc}")
            if attempt < retries:
                time.sleep(3)
    raise RuntimeError(f"拉取失败: {url} ({last_err})")


def parse_line(line: str, source: str) -> dict | None:
    m = ADDR_RE.match(line.strip())
    if not m:
        return None

    host, port_text, note = m.groups()
    port = int(port_text)
    ip = host[1:-1] if host.startswith("[") else host

    try:
        ip_obj = ipaddress.ip_address(ip)
    except ValueError:
        return None

    if not (1 <= port <= 65535) or ip_obj.is_private or ip_obj.is_loopback:
        return None

    region = None
    fm = FLAG_REGION_RE.match(note)
    pm = PLAIN_REGION_RE.match(note)
    if fm:
        region = fm.group(1)
    elif pm:
        region = pm.group(1)

    lat = re.search(r"-(\d+)ms", note)
    spd = re.search(r"([\d.]+)MB/s", note)
    up = re.search(r"-U(\d+)", note)

    return {
        "addr": f"{host}:{port}",
        "ip": ip,
        "port": port,
        "note": note.strip(),
        "region": region,
        "res_tag": "RES" in note.split("-"),
        "latency": int(lat.group(1)) if lat else None,
        "speed": float(spd.group(1)) if spd else None,
        "uptime": int(up.group(1)) if up else 0,
        "source": source,
    }


def load_candidates() -> tuple[list[dict], list[dict]]:
    rows: dict[str, dict] = {}
    sources = []

    for name, url, source in (
        ("Xiaobei09/proxyip", PRIMARY_URL, "xiaobei"),
        ("PAzzxb/cf-residential-ips", SNAPSHOT_URL, "snapshot"),
    ):
        try:
            text = fetch_text(url)
            parsed = 0
            added = 0
            for line in text.splitlines():
                row = parse_line(line, source)
                if row:
                    parsed += 1
                    if row["addr"] not in rows:
                        rows[row["addr"]] = row
                        added += 1
            sources.append({"name": name, "url": url, "rows": parsed, "added": added})
            print(f"{name}: 解析 {parsed} 行，新增 {added} 行")
        except Exception as exc:
            print(f"{name} 不可用: {exc}")

    if not rows:
        raise RuntimeError("两个上游数据源均不可用或没有可解析记录")
    return list(rows.values()), sources


def verify_ipapi(ips: list[str], batch_size: int = 100, pause: float = 1.5) -> dict:
    """按唯一 IP 批量核验；查询失败的 IP 不会被当作通过。"""
    result_by_ip: dict[str, dict] = {}
    unique_ips = list(dict.fromkeys(ips))
    batches = [
        unique_ips[i:i + batch_size]
        for i in range(0, len(unique_ips), batch_size)
    ]

    for batch_no, batch in enumerate(batches, 1):
        payload = json.dumps(batch).encode("utf-8")
        batch_result = None

        for attempt in range(1, 4):
            req = urllib.request.Request(
                IPAPI_BATCH_URL,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=35) as resp:
                    batch_result = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:
                print(
                    f"  ip-api 批次 {batch_no}/{len(batches)} "
                    f"第 {attempt} 次失败: {exc}"
                )
                if attempt < 3:
                    time.sleep(5)

        if not isinstance(batch_result, list):
            print(f"  ip-api 批次 {batch_no} 放弃；该批 IP 将按核验失败处理")
            continue

        # 不依赖返回数组顺序，以 query 字段对应 IP。
        for row in batch_result:
            if not isinstance(row, dict):
                continue
            ip = row.get("query")
            if ip:
                result_by_ip[ip] = row

        print(f"  ip-api 批次 {batch_no}/{len(batches)} 完成")
        if batch_no < len(batches):
            time.sleep(pause)

    return result_by_ip


def classify_ip(meta: dict | None) -> tuple[str, str]:
    """返回 (tier, reason)。tier 为 A、B 或 REJECT。"""
    if not meta:
        return "REJECT", "ip-api 查询失败/无结果"

    if meta.get("status") != "success":
        return "REJECT", f"ip-api 状态异常: {meta.get('message', 'unknown')}"

    if meta.get("countryCode") != "SG":
        return "REJECT", f"国家不符: {meta.get('countryCode')}"

    # 必须是明确的 False；True 或 None 均不放行。
    if meta.get("hosting") is not False:
        return "REJECT", f"hosting 非 false: {meta.get('hosting')}"

    if meta.get("proxy") is not False:
        return "REJECT", f"proxy 非 false: {meta.get('proxy')}"

    # 移动网络单独标记，不混入固定住宅宽带池。
    if meta.get("mobile") is True:
        return "REJECT", "ip-api 标记为 mobile 网络，非固定宽带候选"

    isp = str(meta.get("isp") or "").strip()
    org = str(meta.get("org") or "").strip()
    asn = str(meta.get("as") or "").strip()
    identity = " ".join((isp, org, asn)).lower()

    if not identity.strip():
        return "REJECT", "ISP/ORG/ASN 信息为空"

    for keyword in DATACENTER_KEYWORDS:
        if keyword in identity:
            return "REJECT", f"命中数据中心/托管特征: {keyword}"

    for keyword in SG_RESIDENTIAL_ISP_KEYWORDS:
        if keyword in identity:
            return "A", f"匹配新加坡住宅运营商关键词: {keyword}"

    return "B", "hosting=false、proxy=false；ISP 未列入已知住宅运营商，列为观察候选"


def probe_once(entry: dict, sni: str, timeout: float, verify_tls: bool) -> dict:
    t0 = time.perf_counter()
    sock = None
    try:
        sock = socket.create_connection((entry["ip"], entry["port"]), timeout=timeout)
        tcp_ms = round((time.perf_counter() - t0) * 1000)

        if verify_tls:
            ctx = ssl.create_default_context()
        else:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

        t1 = time.perf_counter()
        with ctx.wrap_socket(sock, server_hostname=sni):
            tls_ms = round((time.perf_counter() - t1) * 1000)

        total_ms = round((time.perf_counter() - t0) * 1000)
        return {
            "alive": True,
            "tcp_ms": tcp_ms,
            "tls_ms": tls_ms,
            "total_ms": total_ms,
            "error": None,
        }
    except Exception as exc:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        return {"alive": False, "error": str(exc)[:240]}


def probe_all(
    entries: list[dict],
    sni: str,
    timeout: float,
    workers: int,
    verify_tls: bool,
) -> None:
    print(
        f"TLS 探测 {len(entries)} 个已通过属性核验的入口 "
        f"(SNI={sni}, timeout={timeout}s, workers={workers})"
    )
    started = time.perf_counter()
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {
            pool.submit(probe_once, entry, sni, timeout, verify_tls): entry
            for entry in entries
        }
        done = 0
        alive = 0
        for future in futures.as_completed(jobs):
            entry = jobs[future]
            try:
                entry["probe"] = future.result()
            except Exception as exc:
                entry["probe"] = {"alive": False, "error": str(exc)[:240]}
            done += 1
            if entry["probe"].get("alive"):
                alive += 1
            if done % 100 == 0 or done == len(entries):
                print(
                    f"  进度 {done}/{len(entries)}，存活 {alive}，"
                    f"用时 {time.perf_counter() - started:.0f}s"
                )


def score_entry(entry: dict) -> float:
    probe_ms = entry.get("probe", {}).get("total_ms")
    if probe_ms is None:
        probe_ms = 9999
    upstream_ms = entry.get("latency")
    if upstream_ms is None:
        upstream_ms = 100
    score = float(probe_ms) + 0.5 * float(upstream_ms)
    if "RES-fast" in entry.get("note", ""):
        score *= 0.9
    return round(score, 1)


def select_entries(entries: list[dict], limit: int, max_per_subnet: int) -> list[dict]:
    alive = [
        e for e in entries
        if e.get("probe", {}).get("alive")
        and e.get("tier") in ("A", "B")
    ]
    alive.sort(
        key=lambda e: (
            0 if e["tier"] == "A" else 1,
            score_entry(e),
            -e.get("uptime", 0),
        )
    )

    picked = []
    seen_ips = set()
    subnet_count = Counter()

    for entry in alive:
        ip = entry["ip"]
        if ip in seen_ips:
            continue

        ip_obj = ipaddress.ip_address(ip)
        prefix = 24 if ip_obj.version == 4 else 48
        subnet = str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))

        if subnet_count[subnet] >= max_per_subnet:
            continue

        seen_ips.add(ip)
        subnet_count[subnet] += 1
        picked.append(entry)

        if len(picked) >= limit:
            break

    return picked


def make_remark(entry: dict) -> str:
    tier_label = "SG住宅优先" if entry["tier"] == "A" else "SG住宅观察"
    ms = entry.get("probe", {}).get("total_ms")
    parts = [tier_label]
    if ms is not None:
        parts.append(f"{ms}ms")
    if entry.get("speed"):
        parts.append(f"{entry['speed']:g}MB/s")
    return " ".join(parts)


def write_outputs(
    all_entries: list[dict],
    selected: list[dict],
    out_dir: str,
    stats: dict,
) -> None:
    os.makedirs(out_dir, exist_ok=True)

    add_path = os.path.join(out_dir, "add.txt")
    with open(add_path, "w", encoding="utf-8", newline="\n") as f:
        for entry in selected:
            f.write(f"{entry['addr']}#{make_remark(entry)}\n")

    proxy_path = os.path.join(out_dir, "proxyip.txt")
    with open(proxy_path, "w", encoding="utf-8", newline="\n") as f:
        for entry in selected:
            f.write(f"{entry['addr']}\n")

    report_entries = []
    for entry in all_entries:
        meta = entry.get("ipapi") or {}
        report_entries.append({
            "addr": entry["addr"],
            "ip": entry["ip"],
            "port": entry["port"],
            "region": entry.get("region"),
            "res_tag": entry.get("res_tag"),
            "source": entry.get("source"),
            "note": entry.get("note"),
            "ipapi_status": meta.get("status"),
            "country": meta.get("countryCode"),
            "hosting": meta.get("hosting"),
            "proxy": meta.get("proxy"),
            "mobile": meta.get("mobile"),
            "isp": meta.get("isp"),
            "org": meta.get("org"),
            "as": meta.get("as"),
            "tier": entry.get("tier", "REJECT"),
            "decision": entry.get("decision"),
            "tcp_ms": entry.get("probe", {}).get("tcp_ms"),
            "tls_ms": entry.get("probe", {}).get("tls_ms"),
            "total_ms": entry.get("probe", {}).get("total_ms"),
            "probe_alive": entry.get("probe", {}).get("alive"),
            "probe_error": entry.get("probe", {}).get("error"),
            "upstream_latency_ms": entry.get("latency"),
            "upstream_speed_mbps": entry.get("speed"),
            "uptime_days": entry.get("uptime"),
            "score": score_entry(entry) if entry.get("probe") else None,
            "selected": entry.get("selected", False),
        })

    report = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "policy": {
            "name": "Singapore residential balanced",
            "max_selected": stats["limit"],
            "tier_A": "known Singapore residential ISP keyword match",
            "tier_B": "hosting=false and proxy=false, no obvious datacenter keyword; unverified ISP",
            "important": "Tier B is an observation candidate, not proof of residential ownership.",
        },
        "stats": stats,
        "entries": report_entries,
    }

    report_path = os.path.join(out_dir, "report.json")
    with open(report_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    audit_path = os.path.join(out_dir, "audit.csv")
    columns = [
        "addr", "ip", "port", "region", "res_tag", "source",
        "country", "hosting", "proxy", "mobile", "isp", "org", "as",
        "tier", "decision", "probe_alive", "tcp_ms", "tls_ms",
        "total_ms", "score", "selected", "note",
    ]
    with open(audit_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in report_entries:
            writer.writerow(row)

    print(f"已写出 {add_path} ({len(selected)} 行)")
    print(f"已写出 {proxy_path} ({len(selected)} 行)")
    print(f"已写出 {report_path}")
    print(f"已写出 {audit_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="新加坡住宅出口平衡筛选器 (edgetunnel)"
    )
    parser.add_argument("--limit", type=int, default=int(os.environ.get("SG_RES_LIMIT", "60")))
    parser.add_argument(
        "--max-per-subnet",
        type=int,
        default=int(os.environ.get("MAX_PER_SUBNET", "2")),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("PROBE_WORKERS", "64")),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("PROBE_TIMEOUT", "4")),
    )
    parser.add_argument(
        "--sni",
        default=os.environ.get("PROBE_SNI", "www.cloudflare.com"),
    )
    parser.add_argument(
        "--out-dir",
        default=os.environ.get("OUT_DIR", DEFAULT_OUT_DIR),
    )
    parser.add_argument(
        "--no-tls-verify",
        action="store_true",
        help="不校验 TLS 证书；默认校验",
    )
    args = parser.parse_args()

    if not 1 <= args.limit <= 200:
        raise SystemExit("--limit 必须在 1 到 200 之间")
    if args.max_per_subnet < 1:
        raise SystemExit("--max-per-subnet 必须大于等于 1")

    print("=== 新加坡住宅出口平衡筛选 ===")
    candidates, sources = load_candidates()

    sg_rows = [e for e in candidates if e.get("region") == "SG"]
    pool = [e for e in sg_rows if e.get("res_tag")]
    print(f"新加坡候选 {len(sg_rows)} 个；其中 RES 标记 {len(pool)} 个")
    if not pool:
        raise RuntimeError("没有新加坡 RES 候选")

    ipapi = verify_ipapi([e["ip"] for e in pool])
    ipapi_checked = len(ipapi)

    eligible_for_probe = []
    tier_counts = Counter()
    reject_counts = Counter()

    for entry in pool:
        meta = ipapi.get(entry["ip"])
        entry["ipapi"] = meta
        tier, reason = classify_ip(meta)
        entry["tier"] = tier
        entry["decision"] = reason

        if tier in ("A", "B"):
            eligible_for_probe.append(entry)
            tier_counts[tier] += 1
        else:
            reject_counts[reason] += 1
            entry["probe"] = {"alive": False, "error": "属性核验阶段已剔除"}

    print(
        f"ip-api 查询成功 {ipapi_checked}/{len(set(e['ip'] for e in pool))}；"
        f"A 类 {tier_counts['A']}；B 类 {tier_counts['B']}；"
        f"属性核验剔除 {sum(reject_counts.values())}"
    )

    if eligible_for_probe:
        probe_all(
            eligible_for_probe,
            args.sni,
            args.timeout,
            args.workers,
            verify_tls=not args.no_tls_verify,
        )

    selected = select_entries(
        eligible_for_probe,
        args.limit,
        args.max_per_subnet,
    )
    selected_addrs = {e["addr"] for e in selected}
    for entry in pool:
        entry["selected"] = entry["addr"] in selected_addrs

    alive_count = sum(
        1 for e in eligible_for_probe
        if e.get("probe", {}).get("alive")
    )
    selected_tiers = Counter(e["tier"] for e in selected)

    stats = {
        "sources": sources,
        "sg_candidates": len(sg_rows),
        "sg_res_candidates": len(pool),
        "ipapi_unique_ips": len(set(e["ip"] for e in pool)),
        "ipapi_checked": ipapi_checked,
        "tier_A_candidates": tier_counts["A"],
        "tier_B_candidates": tier_counts["B"],
        "attribute_rejected": sum(reject_counts.values()),
        "probe_attempted": len(eligible_for_probe),
        "probe_alive": alive_count,
        "selected": len(selected),
        "selected_tier_A": selected_tiers["A"],
        "selected_tier_B": selected_tiers["B"],
        "limit": args.limit,
        "max_per_subnet": args.max_per_subnet,
        "probe_sni": args.sni,
    }

    print(
        f"探测候选 {len(eligible_for_probe)} -> TLS 存活 {alive_count} "
        f"-> 最终输出 {len(selected)} "
        f"(A={selected_tiers['A']}, B={selected_tiers['B']})"
    )
    if len(selected) < 30:
        print(
            "提示：符合当前平衡筛选条件的节点不足 30 个；"
            "程序不会为了凑数放行未核验或明显可疑的 IP。"
        )

    write_outputs(pool, selected, args.out_dir, stats)


if __name__ == "__main__":
    main()
