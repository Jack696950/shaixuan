
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""优选新加坡住宅出口代理，生成 edgetunnel 可直接使用的 txt。

流程:
  1. 拉取上游住宅 ProxyIP 池 (Xiaobei09/proxyip 主源, PAzzxb/cf-residential-ips 快照备用)
  2. 筛选新加坡地区 + RES(住宅)标记
  3. ip-api.com 批量核验: 国家=SG 且 hosting=false
  4. TLS 穿透探测: 连接家宽盒子端口, 经盒子转发完成到 Cloudflare 边缘的 TLS 握手
  5. 综合"探测耗时 + 上游中国侧延迟"排序, 同 IP 只留最优端口, 同 /24 限量
  6. 输出 output/add.txt(优选入口), output/proxyip.txt(住宅出口), output/report.json

仅依赖 Python 标准库。
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures as futures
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
    "http://ip-api.com/batch?fields=countryCode,isp,as,hosting,query"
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
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
            )

            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")

        except Exception as exc:
            last_err = exc
            print(f"  拉取失败({attempt}/{retries}): {url} -> {exc}")
            time.sleep(3)

    raise RuntimeError(f"拉取失败: {url} ({last_err})")


def parse_line(line: str, source: str) -> dict | None:
    m = ADDR_RE.match(line.strip())

    if not m:
        return None

    host, port, note = m.group(1), int(m.group(2)), m.group(3)
    ip = host[1:-1] if host.startswith("[") else host

    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return None

    region = None

    fm = FLAG_REGION_RE.match(note)

    if fm:
        region = fm.group(1)
    else:
        pm = PLAIN_REGION_RE.match(note)

        if pm:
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
    """主源 + 快照源合并去重。主源挂了也能靠快照运行。"""

    rows: dict[str, dict] = {}
    sources = []

    try:
        text = fetch_text(PRIMARY_URL)
        n = 0

        for line in text.splitlines():
            row = parse_line(line, "xiaobei")

            if row:
                rows.setdefault(row["addr"], row)
                n += 1

        sources.append({
            "name": "Xiaobei09/proxyip",
            "url": PRIMARY_URL,
            "rows": n,
        })

        print(f"主源解析 {n} 行 (去重后 {len(rows)})")

    except Exception as exc:
        print(f"主源不可用: {exc}")

    try:
        text = fetch_text(SNAPSHOT_URL)
        n = 0

        for line in text.splitlines():
            row = parse_line(line, "snapshot")

            if row and row["addr"] not in rows:
                rows[row["addr"]] = row
                n += 1

        sources.append({
            "name": "PAzzxb/cf-residential-ips",
            "url": SNAPSHOT_URL,
            "rows": n,
        })

        print(f"快照源补充 {n} 行")

    except Exception as exc:
        print(f"快照源不可用: {exc}")

    if not rows:
        raise RuntimeError("两个数据源均不可用")

    return list(rows.values()), sources


def verify_residential(
    ips: list[str],
    batch_size: int = 100,
    pause: float = 1.5,
) -> dict:
    """ip-api.com 批量核验。

    返回:
    {ip: {country, isp, as, hosting}}
    查询失败的 IP 不在结果里。
    """

    out: dict[str, dict] = {}

    batches = [
        ips[i:i + batch_size]
        for i in range(0, len(ips), batch_size)
    ]

    for idx, batch in enumerate(batches, 1):
        payload = json.dumps(batch).encode()
        result = None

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
                with urllib.request.urlopen(req, timeout=30) as resp:
                    result = json.loads(resp.read().decode())

                break

            except Exception as exc:
                print(
                    f"  ip-api 批次 {idx}/{len(batches)} "
                    f"第 {attempt} 次失败: {exc}"
                )

                if attempt < 3:
                    time.sleep(5)

        if result is None:
            print(f"  ip-api 批次 {idx}/{len(batches)} 放弃")
            continue

        for ip, row in zip(batch, result):
            out[ip] = {
                "country": row.get("countryCode"),
                "isp": row.get("isp"),
                "as": row.get("as"),
                "hosting": row.get("hosting"),
            }

        print(f"  ip-api 批次 {idx}/{len(batches)} 完成")

        if idx < len(batches):
            time.sleep(pause)

    return out


def probe_once(
    entry: dict,
    sni: str,
    timeout: float,
    verify: bool,
) -> dict:
    """连接盒子端口，经其转发与 Cloudflare 边缘完成 TLS 握手。"""

    t0 = time.perf_counter()

    try:
        sock = socket.create_connection(
            (entry["ip"], entry["port"]),
            timeout=timeout,
        )

        tcp_ms = round((time.perf_counter() - t0) * 1000)

        if verify:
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
        }

    except Exception:
        return {"alive": False}


def probe_all(
    entries: list[dict],
    sni: str,
    timeout: float,
    workers: int,
    verify: bool,
) -> None:

    print(
        f"TLS 探测 {len(entries)} 个候选 "
        f"(SNI={sni}, 超时={timeout}s, 并发={workers})"
    )

    t0 = time.perf_counter()
    done = 0

    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        todo = {
            pool.submit(
                probe_once,
                e,
                sni,
                timeout,
                verify,
            ): e
            for e in entries
        }

        for fut in futures.as_completed(todo):
            entry = todo[fut]
            entry["probe"] = fut.result()
            done += 1

            if done % 200 == 0 or done == len(entries):
                alive = sum(
                    1 for e in entries
                    if e.get("probe", {}).get("alive")
                )

                print(
                    f"  进度 {done}/{len(entries)}, "
                    f"存活 {alive}, "
                    f"用时 {time.perf_counter() - t0:.0f}s"
                )


def score_entry(entry: dict) -> float:
    """排序分数(越小越好):
    探测耗时 + 0.5 * 上游中国侧延迟，快速档打 9 折。
    """

    probe_ms = entry.get("probe", {}).get("total_ms")

    if probe_ms is None:
        probe_ms = 9999

    upstream_ms = (
        entry.get("latency")
        if entry.get("latency") is not None
        else 100
    )

    score = probe_ms + 0.5 * upstream_ms

    if "RES-fast" in entry.get("note", ""):
        score *= 0.9

    return round(score, 1)


def select(
   
def select(
    entries: list[dict],
    limit: int,
    max_per_subnet: int,
) -> list[dict]:
    """严格筛选：只选择已确认非 Hosting 的新加坡 IP。"""

    alive = [
        e for e in entries
        if e.get("probe", {}).get("alive")
        and e.get("res_verified") is True
    ]

    # 排序：综合探测耗时、上游延迟、存活天数
    alive.sort(
        key=lambda e: (
            score_entry(e),
            -e.get("uptime", 0),
        )
    )

    picked = []
    subnet_count = collections.Counter()
    seen_ips = set()

    for e in alive:
        ip = e["ip"]

        # 同一个 IP 只保留一个最优端口
        if ip in seen_ips:
            continue

        prefix = 24 if ":" not in ip else 48

        subnet = str(
            ipaddress.ip_network(
                f"{ip}/{prefix}",
                strict=False,
            )
        )

        # 同一网段限制数量
        if subnet_count[subnet] >= max_per_subnet:
            continue

        seen_ips.add(ip)
        subnet_count[subnet] += 1
        picked.append(e)

        if len(picked) >= limit:
            break

    return picked


def remark(entry: dict) -> str:
    parts = ["SG 家宽"]

    ms = entry.get("probe", {}).get("total_ms")

    if ms is not None:
        parts.append(f"{ms}ms")

    if entry.get("speed"):
        parts.append(f"{entry['speed']:g}MB/s")

    return " ".join(str(p) for p in parts)


def write_outputs(
    entries: list[dict],
    out_dir: str,
    stats: dict,
) -> None:

    os.makedirs(out_dir, exist_ok=True)

    add_path = os.path.join(out_dir, "add.txt")

    with open(
        add_path,
        "w",
        encoding="utf-8",
        newline="\n",
    ) as f:

        for e in entries:
            f.write(
                f"{e['addr']}#{remark(e)}\n"
            )

    proxy_path = os.path.join(out_dir, "proxyip.txt")

    with open(
        proxy_path,
        "w",
        encoding="utf-8",
        newline="\n",
    ) as f:

        for e in entries:
            f.write(f"{e['addr']}\n")

    report = {
        "generated_at": dt.datetime.now(
            dt.timezone.utc
        ).isoformat(timespec="seconds"),

        "stats": stats,

        "entries": [
            {
                "addr": e["addr"],
                "ip": e["ip"],
                "port": e["port"],
                "region": e["region"],
                "res_tag": e["res_tag"],
                "res_verified": e.get("res_verified"),
                "isp": e.get("isp"),
                "as": e.get("as"),
                "upstream_latency_ms": e.get("latency"),
                "upstream_speed_mbps": e.get("speed"),
                "uptime_days": e.get("uptime"),
                "tcp_ms": e.get("probe", {}).get("tcp_ms"),
                "tls_ms": e.get("probe", {}).get("tls_ms"),
                "total_ms": e.get("probe", {}).get("total_ms"),
                "score": score_entry(e),
                "source": e["source"],
                "note": e["note"],
            }
            for e in entries
        ],
    }

    report_path = os.path.join(out_dir, "report.json")

    with open(
        report_path,
        "w",
        encoding="utf-8",
        newline="\n",
    ) as f:

        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print(f"已写出 {add_path} ({len(entries)} 行)")
    print(f"已写出 {proxy_path} ({len(entries)} 行)")
    print(f"已写出 {report_path}")


def main() -> None:

    parser = argparse.ArgumentParser(
        description="优选新加坡住宅出口代理 (edgetunnel 用)"
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=int(os.environ.get("SG_RES_LIMIT", 60)),
    )

    parser.add_argument(
        "--max-per-subnet",
        type=int,
        default=int(os.environ.get("MAX_PER_SUBNET", 2)),
    )

    parser.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("PROBE_WORKERS", 96)),
    )

    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("PROBE_TIMEOUT", 3.0)),
    )

    parser.add_argument(
        "--sni",
        default=os.environ.get(
            "PROBE_SNI",
            "www.cloudflare.com",
        ),
    )

    parser.add_argument(
        "--out-dir",
        default=os.environ.get("OUT_DIR", DEFAULT_OUT_DIR),
    )

    parser.add_argument(
        "--no-ipapi",
        action="store_true",
        help="跳过 ip-api 住宅核验",
    )

    parser.add_argument(
        "--no-probe",
        action="store_true",
        help="跳过 TLS 探测 (仅按上游数据排序)",
    )

    parser.add_argument(
        "--no-tls-verify",
        action="store_true",
        help="探测时不校验证书",
    )

    args = parser.parse_args()
    if args.no_ipapi:
    raise RuntimeError(
        "严格住宅筛选模式必须启用 ip-api 核验，不能使用 --no-ipapi"
    )

    print("=== 新加坡住宅出口优选 ===")

    candidates, sources = load_candidates()

    sg_rows = [
        e for e in candidates
        if e["region"] == "SG"
    ]

    pool = [
        e for e in sg_rows
        if e["res_tag"]
    ]

    print(
        f"新加坡候选 {len(sg_rows)} 个, "
        f"其中 RES(住宅)标记 {len(pool)} 个"
    )

    if not pool:
        raise RuntimeError(
            "上游没有可用的新加坡 RES 候选"
        )

    ipapi_checked = 0
    residential_confirmed = 0

    if not args.no_ipapi:

        print(
            f"ip-api 批量核验 "
            f"{len(pool)} 个 IP 的住宅属性..."
        )

        info = verify_residential(
            [e["ip"] for e in pool]
        )

        ipapi_checked = len(info)

        for e in pool:
            meta = info.get(e["ip"])

            if meta:
                e["res_verified"] = (
                    meta["country"] == "SG"
                    and meta["hosting"] is False
                )

                e["isp"] = meta["isp"]
                e["as"] = meta["as"]

            else:
                e["res_verified"] = None

        residential_confirmed = sum(
            1 for e in pool
            if e.get("res_verified") is True
        )

        print(
            f"核验完成: 查询成功 {ipapi_checked}, "
            f"确认住宅 {residential_confirmed}"
        )

    else:

        for e in pool:
            e["res_verified"] = None

    if not args.no_probe:

        probe_all(
            pool,
            args.sni,
            args.timeout,
            args.workers,
            verify=not args.no_tls_verify,
        )

    else:

        for e in pool:
            e["probe"] = {
                "alive": True,
                "tcp_ms": None,
                "tls_ms": None,
                "total_ms": e.get("latency") or 9999,
            }

    selected = select(
        pool,
        args.limit,
        args.max_per_subnet,
    )

    probe_alive = sum(
        1 for e in pool
        if e.get("probe", {}).get("alive")
    )

    stats = {
        "sources": sources,
        "sg_candidates": len(sg_rows),
        "sg_res_candidates": len(pool),
        "ipapi_checked": ipapi_checked,
        "residential_confirmed": residential_confirmed,
        "probe_alive": probe_alive,
        "selected": len(selected),
        "limit": args.limit,
        "max_per_subnet": args.max_per_subnet,
        "probe_sni": args.sni,
    }

    print(
        f"候选 {stats['sg_res_candidates']} "
        f"-> 住宅确认 {residential_confirmed} "
        f"-> 探测存活 {probe_alive} "
        f"-> 输出 {len(selected)}"
    )

    write_outputs(
        selected,
        args.out_dir,
        stats,
    )


if __name__ == "__main__":
    main()
