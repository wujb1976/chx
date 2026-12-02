#!/usr/bin/env python3
"""
从 iptv-org 公开列表生成 chx 项目可直接使用的 tvlist.txt

用法：
  python3 fetch_tvlist.py                    # 拉取并测速（默认）
  python3 fetch_tvlist.py --no-test          # 不测速，直接生成列表（快）
  python3 fetch_tvlist.py --limit 30         # 只处理前 30 个频道（调试用）
  python3 fetch_tvlist.py --workers 16       # 并发测速线程数
  python3 fetch_tvlist.py --url <m3u地址>    # 换其他 iptv-org 列表
  python3 fetch_tvlist.py -o /path/tvlist.txt

说明：只处理公开可访问的直播流；请遵守原站点的使用条款和当地法规。
"""

import argparse
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import requests
except ImportError:
    sys.exit("缺少依赖，请先执行: pip install requests")

DEFAULT_URL = "https://iptv-org.github.io/iptv/countries/cn.m3u"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36"}

# 常见省级卫视英文名 -> 中文台名
SATELLITE_MAP = {
    "Beijing": "北京", "Tianjin": "天津", "Hebei": "河北", "Shanxi": "山西",
    "Inner Mongolia": "内蒙古", "Liaoning": "辽宁", "Jilin": "吉林",
    "Heilongjiang": "黑龙江", "Shanghai": "上海", "Jiangsu": "江苏",
    "Zhejiang": "浙江", "Anhui": "安徽", "Fujian": "福建", "Jiangxi": "江西",
    "Shandong": "山东", "Henan": "河南", "Hubei": "湖北", "Hunan": "湖南",
    "Guangdong": "广东", "Guangxi": "广西", "Hainan": "海南", "Chongqing": "重庆",
    "Sichuan": "四川", "Guizhou": "贵州", "Yunnan": "云南", "Tibet": "西藏",
    "Shaanxi": "陕西", "Gansu": "甘肃", "Qinghai": "青海", "Ningxia": "宁夏",
    "Xinjiang": "新疆", "Bingtuan": "兵团",
}


def clean_name(raw_name: str) -> str:
    """清理分辨率标记、[Geo-blocked] 等后缀"""
    name = re.sub(r"\s*\([^)]*\)$", "", raw_name).strip()
    name = re.sub(r"\s*\[[^\]]*\]$", "", name).strip()
    return name


def normalize_name(raw_name: str, tvg_id: str) -> str:
    """把 iptv-org 的英文台名归一化成 chx 脚本能分类的名字"""
    name = clean_name(raw_name)

    # CCTV-1 HD / CCTV1 / CCTV 5+ / CCTV+ 1 -> CCTV1 / CCTV5+ / CCTV+1
    m = re.match(r"CCTV\s*(\+)\s*(\d+)", name, re.I)
    if m:
        return f"CCTV+{m.group(2)}"
    m = re.match(r"CCTV[-\s]?(\d+)\s*(\+)?", name, re.I)
    if m:
        return f"CCTV{m.group(1)}{m.group(2) or ''}"

    # 省级卫视: "Beijing Satellite TV" / "Anhui TV" -> 北京卫视 / 安徽卫视
    for en, cn in SATELLITE_MAP.items():
        if re.search(rf"\b{re.escape(en)}\b", name, re.I) and ("Satellite" in name or re.search(r"\bTV\b", name)):
            return f"{cn}卫视"

    if re.search(r"Satellite\s*TV", name, re.I):
        return "其他卫视"

    # 带 .cn 的本地台 -> 保留英文名，后面按 tvg-id 归类
    return name


def categorize(name: str, tvg_id: str, group: str) -> str:
    if name.upper().startswith("CCTV"):
        return "央视"
    if "卫视" in name:
        return "卫视"
    if ".cn" in tvg_id or group in ("General", "News", "Documentary", "Kids"):
        return "地方"
    return "其他"


def parse_m3u(text: str):
    channels = []
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    pending = None
    for line in lines:
        if line.startswith("#EXTINF"):
            # 取最后一个逗号后的显示名（tvg-logo 等属性里也可能含逗号）
            display = re.split(r",\s*", line)[-1].strip()
            tvg_id = re.search(r'tvg-id="([^"]*)"', line)
            group = re.search(r'group-title="([^"]*)"', line)
            pending = {
                "raw": display,
                "tvg_id": tvg_id.group(1) if tvg_id else "",
                "group": group.group(1) if group else "Undefined",
            }
        elif pending and not line.startswith("#"):
            pending["url"] = line
            pending["name"] = normalize_name(pending["raw"], pending["tvg_id"])
            pending["category"] = categorize(pending["name"], pending["tvg_id"], pending["group"])
            channels.append(pending)
            pending = None
    return channels


def test_stream(url: str, timeout: int = 3):
    """测速：拉 m3u8 + 第一个分片，返回 (可用, 速度MB/s, 错误信息)"""
    to = (timeout, timeout)  # (连接超时, 读取超时)，避免 stream 读取阶段无限等待
    try:
        t0 = time.time()
        r = requests.get(url, headers=HEADERS, timeout=to)
        r.raise_for_status()
        body = r.text.strip()
        if "#EXTM3U" not in body:
            # 不是 m3u8，可能是直链，只读前 64KB
            head = requests.get(url, headers=HEADERS, timeout=to, stream=True)
            head.raise_for_status()
            chunk = head.raw.read(65536, decode_content=True)
            if not chunk:
                return False, 0.0, "空内容"
            dt = max(time.time() - t0, 0.001)
            return True, len(chunk) / dt / 1024 / 1024, None

        segs = [l.strip() for l in body.splitlines() if l.strip() and not l.startswith("#")]
        if not segs:
            return False, 0.0, "m3u8 无分片"

        from urllib.parse import urljoin
        seg_url = urljoin(url, segs[0])
        r2 = requests.get(seg_url, headers=HEADERS, timeout=to, stream=True)
        r2.raise_for_status()
        first = r2.raw.read(65536, decode_content=True)
        if not first:
            return False, 0.0, "分片为空"
        dt = max(time.time() - t0, 0.001)
        return True, len(first) / dt / 1024 / 1024, None
    except Exception as e:
        return False, 0.0, str(e)[:60]


def main():
    ap = argparse.ArgumentParser(description="从 iptv-org 生成 chx 用的 tvlist.txt")
    ap.add_argument("--url", default=DEFAULT_URL, help="m3u 地址")
    ap.add_argument("-o", "--output", default="tvlist.txt", help="输出文件")
    ap.add_argument("--no-test", action="store_true", help="跳过测速")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个频道，0=全部")
    ap.add_argument("--workers", type=int, default=12, help="并发测速线程数")
    ap.add_argument("--timeout", type=int, default=3, help="单次请求超时秒数")
    ap.add_argument("--budget", type=int, default=180, help="测速总时间预算秒数，到点未完成的直接跳过")
    args = ap.parse_args()

    print(f"拉取列表: {args.url}")
    resp = requests.get(args.url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    channels = parse_m3u(resp.text)
    print(f"解析到 {len(channels)} 个频道")
    if args.limit:
        channels = channels[:args.limit]

    if not args.no_test:
        print(f"开始测速（并发 {args.workers}，单次超时 {args.timeout}s，总预算 {args.budget}s）...")
        ok = []
        futures = {}
        ex = ThreadPoolExecutor(max_workers=args.workers)
        try:
            for c in channels:
                futures[ex.submit(test_stream, c["url"], args.timeout)] = c
            from concurrent.futures import wait, FIRST_COMPLETED
            pending = set(futures)
            done_count = 0
            deadline = time.time() + args.budget
            while pending:
                budget_left = max(deadline - time.time(), 0.1)
                done_set, pending = wait(pending, timeout=budget_left, return_when=FIRST_COMPLETED)
                if not done_set:
                    print(f"  总预算耗尽，放弃剩余 {len(pending)} 个卡住的频道", flush=True)
                    for f in pending:
                        f.cancel()
                    break
                for f in done_set:
                    c = futures[f]
                    try:
                        available, speed, err = f.result(timeout=1)
                    except Exception:
                        continue
                    done_count += 1
                    c["speed"] = speed
                    if available:
                        ok.append(c)
                    if done_count % 20 == 0 or done_count == len(channels):
                        print(f"  已测 {done_count}/{len(channels)}，可用 {len(ok)}", flush=True)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        channels = sorted(ok, key=lambda c: (c["category"], -c.get("speed", 0)))

    # 去重：同名同地址只留一个
    seen = set()
    lines = []
    report_lines = ["# 频道名,分类,速度,地址"]
    for c in channels:
        key = (c["name"], c["url"])
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"{c['name']},{c['url']}")
        report_lines.append(f"{c['name']},{c['category']},{c.get('speed', 0):.3f} MB/s,{c['url']}")

    with open(args.output, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))

    report_path = args.output + ".report.txt"
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(report_lines) + "\n")

    cats = {}
    for c in channels:
        cats[c["category"]] = cats.get(c["category"], 0) + 1
    print(f"写入 {args.output}: {len(lines)} 行，分类统计: {cats}")
    print(f"详细报告（含分类/测速）: {report_path}")


if __name__ == "__main__":
    main()
