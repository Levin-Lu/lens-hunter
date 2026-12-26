#!/usr/bin/env python3
"""行情走势：每天读取雅虎日拍的真实成交（每笔都有成交时间），算出每个机型的走势。
- 快速上涨 / 下跌：最近 7 天的成交中位数，比之前 8–35 天变化 20% 以上
- 缓慢上涨 / 下跌：三个 30 天区间持续同方向变化，累计 8% 以上
结果写到 docs/trends.json（网页「行情」标签读取），新出现的信号推送 Bark / 微信。
"""
import json, os, re, statistics, sys, time, urllib.parse
from datetime import datetime
from pathlib import Path

import yaml

import hunter

ROOT = Path(__file__).parent
STORE = ROOT / "data" / "trends.json"        # 成交明细（只存时间和价格，保留 200 天）
OUT = ROOT / "docs" / "trends.json"
DAY = 86400
KEEP = 200
SURGE, SLOW, ZMIN = 0.20, 0.08, 1.8
PAGES = 5


def log(m):
    print(m, flush=True)


def closed(yh, query, price_min, since):
    """落札記録，按结束时间从新到旧，最多翻 PAGES 页或翻到 since 之前。"""
    for page in range(PAGES):
        time.sleep(1.5)
        p = {"p": query, "va": query, "n": 100, "b": page * 100 + 1, "s1": "end", "o1": "d"}
        if price_min:
            p["aucminprice"] = price_min
        html = yh._get(f"{yh.BASE}/closedsearch/closedsearch?" + urllib.parse.urlencode(p))
        rows = yh._state(html)["search"]["items"]["listing"].get("items") or []
        oldest = None
        for x in rows:
            end = hunter.iso_ts(x.get("endTime"))
            if not x.get("auctionId") or not x.get("price") or not end:
                continue
            oldest = min(oldest or end, end)
            yield x["auctionId"], x.get("title") or "", int(x["price"]), hunter.YAHOO_COND.get(x.get("itemCondition")), end
        if len(rows) < 100 or (oldest and oldest < since):
            return


def z_up(new, old):
    """秩和检验的 z 值：新成交整体高于旧成交为正。样本越少越难达标，用来挡掉偶然波动。"""
    n, m = len(new), len(old)
    pu = sum((a > b) + 0.5 * (a == b) for a in new for b in old) / (n * m)
    return (pu - 0.5) / ((n + m + 1) / (12 * n * m)) ** 0.5


def analyse(sales, now):
    """sales: [(end, price)] → 走势指标"""
    age = lambda a, b: [p for e, p in sales if a <= (now - e) / DAY < b]
    med = lambda v: statistics.median(v) if v else None
    d7, prev = age(0, 7), age(7, 35)
    m = [age(0, 30), age(30, 60), age(60, 90)]
    out = {"n30": len(m[0]), "now": med(m[0]), "chg7": None, "chg30": None, "chg90": None, "signal": None}
    if len(d7) >= 5 and len(prev) >= 8:
        out["chg7"] = med(d7) / med(prev) - 1
        z = z_up(d7, prev) * 0.86         # 急涨急跌样本少，要求更严（约等于 z ≥ 2.1）
        if out["chg7"] >= SURGE and z >= ZMIN:
            out["signal"] = "surge"
        elif out["chg7"] <= -SURGE and z <= -ZMIN:
            out["signal"] = "drop"
    if len(m[0]) >= 6 and len(m[1]) >= 6:
        out["chg30"] = med(m[0]) / med(m[1]) - 1
    if all(len(x) >= 6 for x in m):
        a, b, c = med(m[2]), med(m[1]), med(m[0])
        out["chg90"] = c / a - 1
        z = z_up(m[0], m[2])
        if not out["signal"]:
            if a * 0.98 <= b <= c * 1.01 and c >= a * (1 + SLOW) and z >= ZMIN:
                out["signal"] = "rise"
            elif a * 1.02 >= b >= c * 0.99 and c <= a * (1 - SLOW) and z <= -ZMIN:
                out["signal"] = "fall"
    # 每周中位数，画走势线
    weeks = []
    for w in range(17, -1, -1):
        v = age(w * 7, w * 7 + 7)
        weeks.append(round(med(v)) if len(v) >= 2 else None)
    out["weeks"] = weeks
    for k in ("chg7", "chg30", "chg90"):
        if out[k] is not None:
            out[k] = round(out[k], 3)
    return out


def specs():
    settings, targets = hunter.load_config()
    off = hunter.load_off()
    cfg = yaml.safe_load((ROOT / "trends.yaml").read_text(encoding="utf-8"))
    off = set(off) | set(cfg.get("skip") or [])
    for t in targets:
        if t.id not in off:
            yield (t.id, t.name, t.queries[:2], t.price_min, True,
                   lambda title, price, cond, t=t: t.title_reject(title, price, cond, ignore_cap=True) is None)
    com = re.compile(cfg["common_exclude"], re.I)
    for w in cfg["models"]:
        mt, ex = re.compile(w["m"], re.I), re.compile(w["x"], re.I) if w.get("x") else None

        def ok(title, price, cond, mt=mt, ex=ex, lo=w["min"]):
            t = hunter.norm(title)
            return bool(mt.search(t)) and not com.search(t) and not (ex and ex.search(t)) and price >= lo and (cond or 0) <= 4
        yield w["id"], w["name"], w["q"], w["min"], False, ok


def fmt(v):
    return f"¥{v:,.0f}"


def main():
    now = time.time()
    store = json.loads(STORE.read_text(encoding="utf-8")) if STORE.exists() else {"sales": {}, "sent": {}}
    first = not store["sent"]
    yh, rows, fails = hunter.Yahoo(), [], []
    alive = set()
    for sid, name, qs, lo, mine, ok in specs():
        alive.add(sid)
        cur = store["sales"].setdefault(sid, {})
        since = now - (125 if len(cur) < 5 else 12) * DAY      # 第一次回溯约 4 个月，之后只补最近的
        for q in qs:
            try:
                for aid, title, price, cond, end in closed(yh, q, lo, since):
                    if ok(title, price, cond):
                        cur[aid] = [int(end), price]
            except Exception as e:  # noqa: BLE001
                fails.append(f"{name}「{q}」{type(e).__name__}: {str(e)[:60]}")
        for k in [k for k, v in cur.items() if now - v[0] > KEEP * DAY]:
            del cur[k]
        a = analyse(sorted(map(tuple, cur.values())), now)
        rows.append({"id": sid, "name": name, "mine": mine, **a})
        log(f"[{name}] 成交 {len(cur)} 笔，近 30 天 {a['n30']} 笔 中位数 {a['now']}，7天 {a['chg7']} 30天 {a['chg30']} 90天 {a['chg90']} {a['signal'] or ''}")
    for sid in [s for s in store["sales"] if s not in alive]:
        del store["sales"][sid]
    for f in fails:
        log("失败：" + f)
    if len(fails) > len(rows):
        log("大部分检索失败，本次不更新")
        sys.exit(1)

    # ---- 推送：同一机型同一信号，急涨急跌 7 天内、缓慢变化 21 天内不重复 ----
    LABEL = {"surge": "快速上涨", "drop": "快速下跌", "rise": "缓慢上涨", "fall": "缓慢下跌"}
    fresh, quiet = [], bool(os.environ.get("QUIET"))
    for r in rows:
        s = r["signal"]
        if not s or quiet:
            continue
        key = f"{r['id']}:{s}"
        if now - store["sent"].get(key, 0) < (7 if s in ("surge", "drop") else 21) * DAY:
            continue
        store["sent"][key] = int(now)
        if s != "fall":
            fresh.append(r)
    if fresh:
        def line(r):
            c, d = (r["chg7"], "近 7 天") if r["signal"] in ("surge", "drop") else (r["chg90"], "近 3 个月")
            return f"{r['name']}：{LABEL[r['signal']]} {d} {c:+.0%}，现约 {fmt(r['now'])}"
        order = {"surge": 0, "drop": 1, "rise": 2}
        fresh.sort(key=lambda r: (order[r["signal"]], -abs(r["chg7"] or 0)))
        title = "📈 相机行情" + ("首次分析" if first else "") + f"：{len(fresh)} 款有变化"
        body = "\n".join(line(r) for r in fresh[:8]) + (f"\n还有 {len(fresh) - 8} 款，点开网页查看" if len(fresh) > 8 else "")
        link = (hunter.page_url() or "").rstrip("/") + "/#market"
        hunter.bark(title, body, log, link=link, group="行情")
        hunter.pushplus(title, body, log, link=link)
    log(f"完成：{len(rows)} 款，有信号 {sum(1 for r in rows if r['signal'])} 款，推送 {len(fresh)} 款，失败 {len(fails)}")
    STORE.write_text(json.dumps(store, separators=(",", ":")), encoding="utf-8")
    OUT.write_text(json.dumps({"updated": datetime.fromtimestamp(now, hunter.TZ).strftime("%m-%d %H:%M"), "rows": rows},
                              ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
