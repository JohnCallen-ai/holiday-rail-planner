#!/usr/bin/env python3
"""假期铁路串线规划（chain）：给一个假期窗口 + 想去的几个城市 → 找出窗口内能串起来
（并可选地回到出发地）的铁路链，在可行链里随机抽一条。

零第三方依赖，只用标准库，直连 12306 官方查询接口。

用法：
    python chain.py chain --from 南昌 --to 大连,青岛,北京 \
        --start "2027-01-01 08:00" --end "2027-01-03 22:00" --return --stay-hours 4
    python chain.py chain --from 南昌 --to 杭州,苏州,上海 \
        --start "2027-01-01 08:00" --end "2027-01-03 22:00" --oneway --stay-hours 4 --seed 42
    python chain.py chain --from 南昌 --any 3 --start 2027-01-01 --end 2027-01-03 --return
"""

from __future__ import annotations

import argparse
import http.cookiejar
import itertools
import json
import os
import random
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = "https://kyfw.12306.cn"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
CACHE = Path(os.environ.get("RAIL_CACHE_DIR") or Path.home() / ".cache" / "12306-rail")
QUERY_TTL_DAYS = 7  # 时刻/经停/票价缓存有效期；--refresh 可强制重查

SEATS = [
    ("商务座", 32),
    ("一等座", 31),
    ("二等座", 30),
    ("动卧", 33),
    ("软卧", 23),
    ("硬卧", 28),
    ("软座", 24),
    ("硬座", 29),
    ("无座", 26),
]

# 不给城市时「随便看看」的城市池（省会/直辖市/计划单列市 + 常见旅游城市）
ANY_POOL = [
    "北京", "上海", "天津", "重庆", "广州", "深圳", "杭州", "南京", "苏州", "成都",
    "武汉", "西安", "长沙", "郑州", "济南", "青岛", "大连", "沈阳", "哈尔滨", "长春",
    "福州", "厦门", "昆明", "贵阳", "南宁", "兰州", "太原", "石家庄", "合肥", "南昌",
    "宁波", "无锡", "常州", "徐州", "洛阳", "桂林", "海口", "三亚", "丽江", "大理",
    "西宁", "银川", "乌鲁木齐", "呼和浩特", "烟台", "威海", "秦皇岛", "承德", "黄山", "武夷山",
]

MAX_CITIES = 6  # 完整枚举上限：6 城 = 720 种顺序；再往上不保证穷尽


class Client:
    def __init__(self, timeout: int = 15) -> None:
        self.timeout = timeout
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self._inited = False

    def get(self, path: str, referer: str | None = None) -> str:
        req = urllib.request.Request(
            BASE + path,
            headers={
                "User-Agent": UA,
                "Referer": referer or f"{BASE}/otn/leftTicket/init",
                "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )
        with self.opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read()
        # 12306 常返回带 BOM 的 UTF-8
        return raw.decode("utf-8-sig", errors="replace")

    def init(self) -> None:
        if not self._inited:
            self.get("/otn/leftTicket/init")
            self._inited = True


def load_stations(client: Client, refresh: bool = False) -> list[dict]:
    CACHE.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE / "stations.json"
    if cache_file.exists() and not refresh:
        return json.loads(cache_file.read_text("utf-8"))

    txt = client.get("/otn/resources/js/framework/station_name.js")
    stations = []
    for seg in txt.split("@"):
        parts = seg.split("|")
        if len(parts) >= 3 and parts[1] and parts[2]:
            stations.append({"name": parts[1], "code": parts[2],
                             "pinyin": parts[3] if len(parts) > 3 else ""})
    if not stations:
        raise SystemExit("站名表解析失败，12306 可能改版")
    cache_file.write_text(json.dumps(stations, ensure_ascii=False), "utf-8")
    return stations


def resolve_station(stations: list[dict], name: str) -> dict:
    key = name.strip()
    if not key:
        raise SystemExit("站名不能为空")
    for s in stations:
        if s["code"].upper() == key.upper():
            return s
    exact = [s for s in stations if s["name"] == key]
    if exact:
        return exact[0]
    fuzzy = [s for s in stations if key in s["name"]]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if fuzzy:
        shown = "、".join(f"{s['name']}({s['code']})" for s in fuzzy[:12])
        raise SystemExit(f"站名不唯一，请写全：{shown}")
    raise SystemExit(f"未找到车站：{key}")


def query_trains(client: Client, date_s: str, from_code: str, to_code: str) -> list[str]:
    """按城市对查询，返回体含该城市全部车站。"""
    query = urllib.parse.urlencode({
        "leftTicketDTO.train_date": date_s,
        "leftTicketDTO.from_station": from_code,
        "leftTicketDTO.to_station": to_code,
        "purpose_codes": "ADULT",
    })
    last = ""
    for ep in ("/otn/leftTicket/query", "/otn/leftTicket/queryA", "/otn/leftTicket/queryZ"):
        txt = client.get(f"{ep}?{query}")
        last = txt
        if txt.lstrip().startswith("{"):
            payload = json.loads(txt)
            if payload.get("status"):
                return payload.get("data", {}).get("result", []) or []
    raise SystemExit(
        "12306 未返回有效余票数据（常见原因：超出预售期、车次未开行、触发风控）。原始返回：\n"
        + last[:400]
    )


def seat_text(raw: str) -> str:
    raw = raw.strip()
    if not raw or raw in ("--", "*"):
        return "—"
    return raw


def parse_row(row: str, code2name: dict[str, str]) -> dict:
    f = row.split("|")
    get = lambda i: f[i] if i < len(f) else ""  # noqa: E731
    seats = {}
    for label, idx in SEATS:
        val = seat_text(get(idx))
        if val != "—":
            seats[label] = val
    return {
        "train": get(3),
        "train_no": get(2),
        "from_code": get(6),
        "to_code": get(7),
        "from_station": code2name.get(get(6), get(6)),
        "to_station": code2name.get(get(7), get(7)),
        "depart": get(8),
        "arrive": get(9),
        "arrive_next_day": bool(get(9)) and bool(get(8)) and get(9) < get(8),
        "duration": get(10),
        "seats": seats,
    }


def _cache_path(kind: str, *parts: str) -> Path:
    d = CACHE / "queries"
    d.mkdir(parents=True, exist_ok=True)
    return d / ("_".join([kind, *parts]) + ".json")


def cache_read(kind: str, *parts: str):
    f = _cache_path(kind, *parts)
    if not f.exists():
        return None
    try:
        obj = json.loads(f.read_text("utf-8"))
    except Exception:
        return None
    if time.time() - obj.get("ts", 0) > QUERY_TTL_DAYS * 86400:
        return None
    return obj


def cache_write(kind: str, *parts: str, data) -> None:
    obj = {"ts": time.time(), "fetched_at": time.strftime("%Y-%m-%d %H:%M"), "data": data}
    _cache_path(kind, *parts).write_text(json.dumps(obj, ensure_ascii=False), "utf-8")


def get_trains(client, date_s: str, frm_code: str, to_code: str, refresh=False, no_cache=False):
    """返回 (原始行列表, 缓存取数时间或 None)。同一 (日期, 出发, 到达) 7 天内直接读盘。"""
    if not no_cache and not refresh:
        c = cache_read("trains", date_s, frm_code, to_code)
        if c is not None:
            return c["data"], c["fetched_at"]
    rows = query_trains(client, date_s, frm_code, to_code)
    if not no_cache:
        cache_write("trains", date_s, frm_code, to_code, data=rows)
    return rows, None


# --------------------------------------------------------------------------- #
# 时间与解析
# --------------------------------------------------------------------------- #

def parse_dt(s: str, is_end: bool = False) -> datetime:
    s = s.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    try:
        d = datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise SystemExit(f"时间格式看不懂：{s}（要 YYYY-MM-DD 或 YYYY-MM-DD HH:MM）")
    return d.replace(hour=23, minute=59) if is_end else d


def combine(d: str, hhmm: str) -> datetime:
    return datetime.strptime(f"{d} {hhmm}", "%Y-%m-%d %H:%M")


def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%m-%d %H:%M")


def fmt_h(mins: float) -> str:
    mins = int(round(mins))
    return f"{mins // 60}h{mins % 60:02d}" if mins >= 60 else f"{mins}分"


def dates_between(start: datetime, end: datetime) -> list[str]:
    d0, d1 = start.date(), end.date()
    out = []
    while d0 <= d1:
        out.append(d0.isoformat())
        d0 += timedelta(days=1)
    return out


# --------------------------------------------------------------------------- #
# 取边：所有城市对 × 窗口内每一天
# --------------------------------------------------------------------------- #

def load_edges(client, nodes, dates, code2name, refresh=False, no_cache=False):
    edges: dict[tuple[int, int], list[dict]] = {}
    stats = {"pairs": 0, "queries": 0, "cached": 0, "failed": 0, "trains": 0}
    for i, a in enumerate(nodes):
        for j, b in enumerate(nodes):
            if i == j:
                continue
            stats["pairs"] += 1
            lst: list[dict] = []
            for d in dates:
                try:
                    raw, cached_at = get_trains(client, d, a["code"], b["code"],
                                                refresh=refresh, no_cache=no_cache)
                except SystemExit:
                    stats["failed"] += 1
                    continue
                stats["queries"] += 1
                if cached_at:
                    stats["cached"] += 1
                for r in raw:
                    row = parse_row(r, code2name)
                    if not row["depart"] or not row["arrive"]:
                        continue
                    if row["arrive"] == "24:00" or row["duration"] == "99:59":
                        continue  # 停售 / 未开行
                    if not row["train"]:
                        continue
                    dep = combine(d, row["depart"])
                    arr = combine(d, row["arrive"]) + timedelta(days=1 if row["arrive_next_day"] else 0)
                    lst.append({
                        "train": row["train"], "from_station": row["from_station"],
                        "to_station": row["to_station"], "dep": dep, "arr": arr,
                        "duration": row["duration"], "seats": row["seats"],
                    })
            lst.sort(key=lambda x: (x["dep"], x["arr"]))
            edges[(i, j)] = lst
            stats["trains"] += len(lst)
    return edges, stats


# --------------------------------------------------------------------------- #
# 枚举城市顺序 + 最早到达贪心
# --------------------------------------------------------------------------- #

def find_next(edges, i, j, ready, prev_station, stay_td, xfer_td):
    """在 i→j 的车次里挑「满足起行条件、到达最早」的那一趟。"""
    best = None
    for leg in edges.get((i, j), []):
        need = ready
        if prev_station is not None:
            need = ready + stay_td + (xfer_td if leg["from_station"] != prev_station else timedelta(0))
        if leg["dep"] < need:
            continue
        if best is None or leg["arr"] < best["arr"] or (leg["arr"] == best["arr"] and leg["dep"] < best["dep"]):
            best = leg
    return best


def build_chain(edges, seq, start_dt, end_dt, stay_td, xfer_td):
    legs: list[dict] = []
    ready = start_dt
    prev_station = None
    for k in range(len(seq) - 1):
        i, j = seq[k], seq[k + 1]
        leg = find_next(edges, i, j, ready, prev_station, stay_td, xfer_td)
        if leg is None or leg["arr"] > end_dt:
            return None
        legs.append(leg)
        ready = leg["arr"]
        prev_station = leg["to_station"]
    return legs


def relax_chain(edges, seq, start_dt, end_dt, stay_td, xfer_td):
    """在可行的前提下把行程铺匀：第一段尽早走，之后每一城按剩余时间均分停留，最后一段落回窗口末。
    返回 legs 或 None（不可行）；铺不开时退回最早到达方案。"""
    legs_e = build_chain(edges, seq, start_dt, end_dt, stay_td, xfer_td)  # 最早到达：判可行
    if legs_e is None:
        return None
    n = len(seq)
    m = n - 1
    if m == 1:  # 单段（单城 + 不回）
        return legs_e
    ret = (n >= 3 and seq[-1] == seq[0])
    k_stays = m - 1 if ret else m          # 要停留的城市数
    cur = start_dt
    prev = None
    legs: list = []
    for k in range(m):
        i, j = seq[k], seq[k + 1]
        if k == 0:
            c = [l for l in edges.get((i, j), []) if l["dep"] >= start_dt and l["arr"] <= end_dt]
            if not c:
                return None
            leg = min(c, key=lambda l: (l["arr"], l["dep"]))
        else:
            rem_ride = sum((le["arr"] - le["dep"]).total_seconds() for le in legs_e[k:])
            rem_stays = k_stays - (k - 1)
            avail = (end_dt - cur).total_seconds() - rem_ride
            stay_target = max(avail / max(1, rem_stays), stay_td.total_seconds())
            want = cur + timedelta(seconds=stay_target)
            c = []
            for l in edges.get((i, j), []):
                extra = xfer_td if l["from_station"] != prev else timedelta(0)
                if l["dep"] >= cur + stay_td + extra and l["arr"] <= end_dt:
                    c.append(l)
            if not c:
                return None
            after = [l for l in c if l["dep"] >= want]
            leg = min(after, key=lambda l: (l["dep"], l["arr"])) if after else max(c, key=lambda l: (l["dep"], l["arr"]))
        legs.append(leg)
        cur = leg["arr"]
        prev = leg["to_station"]
    if legs[-1]["arr"] > end_dt:
        return legs_e
    return legs


def enumerate_chains(edges, n_nodes, start_dt, end_dt, stay_td, xfer_td, return_to_start):
    """返回 [(seq, legs)]，seq 为节点下标序列；legs 已按“铺满窗口”的方式排好。"""
    targets = list(range(1, n_nodes))
    out = []
    for perm in itertools.permutations(targets):
        seq = [0] + list(perm) + ([0] if return_to_start else [])
        legs = relax_chain(edges, seq, start_dt, end_dt, stay_td, xfer_td)
        if legs is not None:
            out.append((seq, legs))
    return out


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #

def seat_brief(seats: dict) -> str:
    order = ["商务座", "一等座", "二等座", "软卧", "硬卧", "硬座", "无座", "动卧", "软座"]
    parts = [f"{k}{seats[k]}" for k in order if k in seats]
    return " ".join(parts[:3]) if parts else "—"


def print_chain(nodes, names, seq, legs, start_dt, end_dt, stay_td, ret):
    print(f"假期铁路串线：{' → '.join(names[i] for i in seq)}")
    print(f"窗口：{start_dt:%Y-%m-%d %H:%M} → {end_dt:%Y-%m-%d %H:%M}    每城最少停留：{stay_td.seconds // 3600} 小时"
          f"    {'回到出发地' if ret else '不回出发地（单程收尾）'}")
    print()
    print(f"{'日期':<12}{'时间':<17}{'行程':<24}{'车次':<9}{'席别'}")
    print("-" * 92)
    for k, leg in enumerate(legs):
        a, b = seq[k], seq[k + 1]
        t = f"{leg['dep']:%H:%M}→{leg['arr']:%H:%M}" + ("+1" if leg["arr"].date() != leg["dep"].date() else "")
        print(f"{leg['dep']:%Y-%m-%d}  {t:<17}{leg['from_station'] + ' → ' + leg['to_station']:<24}"
              f"{leg['train']:<9}{seat_brief(leg['seats'])}")
    # 每城停留 = 到站时刻 → 离开时刻（不回的最后一城算到窗口末）
    k_stays = len(seq) - (2 if ret else 1)
    stays = []
    for j in range(1, k_stays + 1):
        arr = legs[j - 1]["arr"]
        dep = legs[j]["dep"] if j < len(legs) else end_dt
        stays.append((names[seq[j]], dep - arr))
    total_ride = sum((l["arr"] - l["dep"]).total_seconds() / 60 for l in legs)
    print()
    seg = "；".join(f"{nm} {fmt_h(dur.total_seconds() / 60)}" for nm, dur in stays)
    if seg:
        print(f"各地停留：{seg}")
    print(f"在途合计：{fmt_h(total_ride)}    全程 {fmt_dt(legs[0]['dep'])} → {fmt_dt(legs[-1]['arr'])}")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="假期铁路串线规划（玩票小工具：只认直达车、不做中转；给假期窗口 + 想去的一堆城市，串出可行铁路链并随机抽一条）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("chain", help="串线规划")

    p.add_argument("--from", dest="frm", required=True, help="出发地，如 南昌")
    p.add_argument("--to", help="想去的城市，逗号分隔，1—6 个，如 大连,青岛,北京")
    p.add_argument("--any", type=int, help="不给城市：从热门城市池随机丢 K 个（2—4 推荐）")
    p.add_argument("--start", required=True, help="假期开始：2027-01-01 或 2027-01-01 08:00")
    p.add_argument("--end", required=True, help="假期结束：2027-01-03 或 2027-01-03 22:00")
    p.add_argument("--return", dest="return_", action="store_true", help="最后回到出发地（与 --oneway 二选一，必选）")
    p.add_argument("--oneway", action="store_true", help="不回出发地，最后一城收尾（与 --return 二选一，必选）")
    p.add_argument("--stay-hours", dest="stay_hours", type=float, default=4.0,
                   help="每城最少停留小时数，默认 4；可选 0 / 2 / 4 / 6 / 8 / 12 等")
    p.add_argument("--xfer-min", dest="xfer_min", type=int, default=60,
                   help="同城异站转场余量（分钟），默认 60；同站不加")
    p.add_argument("--seed", type=int, help="随机种子（可复现）；不给则随机并打印")
    p.add_argument("--top", type=int, default=1, help="展示几条（默认 1 条随机）")
    p.add_argument("--json", action="store_true")
    p.add_argument("--refresh", action="store_true", help="忽略本地缓存，强制重查 12306")
    p.add_argument("--no-cache", dest="no_cache", action="store_true", help="不读不写本地缓存")

    args = ap.parse_args()

    if args.return_ == args.oneway:
        raise SystemExit("请二选一：--return（最后回到出发地）或 --oneway（不回出发地）")
    if not args.to and not args.any:
        raise SystemExit("请给 --to 大连,青岛,北京（1—6 城），或 --any 3（随机丢 3 个城市）")

    start_dt = parse_dt(args.start)
    end_dt = parse_dt(args.end, is_end=True)
    if end_dt <= start_dt:
        raise SystemExit("假期结束时间要晚于开始时间")

    client = Client()
    client.init()
    stations = load_stations(client)
    code2name = {s["code"]: s["name"] for s in stations}

    frm = resolve_station(stations, args.frm)
    seed_used = args.seed if args.seed is not None else random.randrange(1, 10 ** 6)
    rng = random.Random(seed_used)

    if args.to:
        raw_names = [x.strip() for x in args.to.replace("，", ",").split(",") if x.strip()]
        seen, city_names = set(), []
        for nm in raw_names:
            if nm not in seen:
                seen.add(nm)
                city_names.append(nm)
    else:
        pool = []
        for c in ANY_POOL:
            if c == frm["name"]:
                continue
            try:
                resolve_station(stations, c)
                pool.append(c)
            except SystemExit:
                pass
        city_names = rng.sample(pool, min(int(args.any), len(pool)))
    if len(city_names) > MAX_CITIES:
        raise SystemExit(f"城市最多 {MAX_CITIES} 个（再多顺序枚举爆炸，结果就不再是穷尽的了）")
    if not city_names:
        raise SystemExit("没有给出想去的城市")

    nodes = [{"name": frm["name"], "code": frm["code"]}]
    for nm in city_names:
        st = resolve_station(stations, nm)
        nodes.append({"name": st["name"], "code": st["code"]})
    names = [nd["name"] for nd in nodes]
    city_names = names[1:]

    dates = dates_between(start_dt, end_dt)
    t0 = time.time()
    edges, st = load_edges(client, nodes, dates, code2name, refresh=args.refresh, no_cache=args.no_cache)
    elapsed = time.time() - t0

    stay_td = timedelta(hours=args.stay_hours)
    xfer_td = timedelta(minutes=args.xfer_min)
    feasible = enumerate_chains(edges, len(nodes), start_dt, end_dt, stay_td, xfer_td, args.return_)

    stats_line = (f"节点 {len(nodes)} 个（有向段 {st['pairs']} 个 × {len(dates)} 天 → 查询 {st['queries']} 次，"
                  f"其中缓存命中 {st['cached']} 次、失败 {st['failed']} 次；窗口内车次 {st['trains']} 趟；用时 {elapsed:.0f}s）")

    if not feasible:
        print(f"✗ 没有可行链：在 {start_dt:%m-%d %H:%M} → {end_dt:%m-%d %H:%M} 内，"
              f"按每城至少停留 {fmt_h(args.stay_hours * 60)}，把 「{'、'.join(city_names)}」 串起来"
              f"{'并回到 ' + frm['name'] if args.return_ else ''} —— 做不到。")
        print(f"  已穷尽 {len(list(itertools.permutations(range(len(nodes) - 1))))} 种城市顺序，0 种可行。")
        print("  诊断（窗口内各城市对直达车次数）：")
        for i in range(len(nodes)):
            for j in range(len(nodes)):
                if i == j:
                    continue
                c = len(edges.get((i, j), []))
                if c == 0:
                    print(f"    ✗ {names[i]} → {names[j]}：0 趟")
        print(f"  {stats_line}")
        print("  可以试试：缩短 --stay-hours、放宽窗口、去掉某个城市，或换 --return / --oneway。")
        print("  注意：本工具只认直达车、不做中转（某段 0 趟 = 两市间没直达）；要排中转请改用 12306-rail-planner。")
        return

    k = min(max(1, args.top), len(feasible))
    picks = rng.sample(range(len(feasible)), k)

    if args.json:
        out = [{
            "seq": [names[i] for i in feasible[idx][0]],
            "legs": [{"train": l["train"], "from": l["from_station"], "to": l["to_station"],
                      "dep": l["dep"].strftime("%Y-%m-%d %H:%M"), "arr": l["arr"].strftime("%Y-%m-%d %H:%M"),
                      "seats": l["seats"]} for l in feasible[idx][1]],
        } for idx in picks]
        print(json.dumps({"feasible": len(feasible), "shown": out}, ensure_ascii=False, indent=2))
    else:
        print(f"可行链 {len(feasible)} 条（已穷尽 {len(list(itertools.permutations(range(len(nodes) - 1))))} 种顺序）；"
              f"随机抽 {k} 条展示，seed={seed_used}")
        print(stats_line)
        print()
        for n, idx in enumerate(picks, 1):
            print(f"===== 第 {n} 条 =====")
            print_chain(nodes, names, feasible[idx][0], feasible[idx][1], start_dt, end_dt, stay_td, args.return_)
            print()

    outdir = CACHE / "chain"
    outdir.mkdir(parents=True, exist_ok=True)
    fp = outdir / f"chain_{start_dt:%Y%m%d}_{end_dt:%Y%m%d}_{seed_used}.json"
    fp.write_text(json.dumps({
        "meta": {"from": frm["name"], "cities": city_names, "start": start_dt.isoformat(),
                 "end": end_dt.isoformat(), "return": args.return_, "stay_hours": args.stay_hours,
                 "xfer_min": args.xfer_min, "seed": seed_used},
        "stats": {**st, "dates": dates, "feasible": len(feasible), "elapsed_s": round(elapsed, 1)},
        "picks": [{"seq": [names[i] for i in feasible[idx][0]],
                   "legs": [{"train": l["train"], "from": l["from_station"], "to": l["to_station"],
                             "dep": l["dep"].strftime("%Y-%m-%d %H:%M"),
                             "arr": l["arr"].strftime("%Y-%m-%d %H:%M"),
                             "seats": l["seats"]} for l in feasible[idx][1]]} for idx in picks],
    }, ensure_ascii=False), "utf-8")
    print(f"（结果已落盘：{fp}）")


if __name__ == "__main__":
    main()
