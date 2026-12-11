#!/usr/bin/env python3
"""镜头猎手：定时检索煤炉（Mercari JP），按 config.yaml 筛选，
生成网页清单 docs/index.html，并把新发现的好货推送到 Bark。"""

import asyncio
import json
import os
import re
import statistics
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "data" / "state.json"
PAGE_PATH = ROOT / "docs" / "index.html"
TEMPLATE_PATH = ROOT / "page_template.html"
TZ = timezone(timedelta(hours=8))
NOW = time.time()
DAY = 86400

CONDITION_CN = {1: "全新未使用", 2: "近乎未使用", 3: "无明显划痕污渍",
                4: "略有划痕污渍", 5: "有划痕污渍", 6: "整体状态差"}

# ---------------------------------------------------------------- 文本工具

def norm(s):
    """全角转半角、Ⅲ→III、统一小写。"""
    return unicodedata.normalize("NFKC", s or "").lower()


NEG = re.compile(r"なし|無し|ナシ|無い|ない|なく|ありません|ございません|見当たりません|見当たらない|"
                 r"見られません|見受けられません|確認できません|皆無|[:：]?\s*無(?![料名理事])")
POS = re.compile(r"あり(?!ませ)|有り|有(?![無名])|ある|見られます|見受けられます|発生|出て|"
                 r"未確認|不明|分かりません|わかりません")
HEDGE = re.compile(r"ほぼ|殆ど|ほとんど|わずか|僅か|微|少し|少々|少な|若干|薄い|薄く|薄っすら|うっすら|"
                   r"軽い|軽微|小さ|多少|some|slight|minor|little|light")
EN_NEG_BEFORE = re.compile(r"(no|non|without|free of)\W{0,3}$", re.I)


def find_defects(text, words):
    """返回文本中「真的存在」的问题词。会跳过「カビなし」「no fungus」这类否定说法。"""
    hits = []
    t = norm(text)
    for w in words:
        wn = norm(w)
        pat = r"\b" + re.escape(wn) + r"\b" if wn.isascii() else re.escape(wn)
        for m in re.finditer(pat, t):
            pre = t[max(0, m.start() - 12):m.start()]
            win = re.split(r"[。\n!?]", t[m.end():m.end() + 25])[0]
            neg, pos = NEG.search(win), POS.search(win)
            negated = bool(neg) and not (pos and pos.start() < neg.start())
            if negated and HEDGE.search(win[:neg.start()] + pre[-5:]):
                negated = False          # 「ほぼなし」「わずかに」按有问题处理
            if wn.isascii() and EN_NEG_BEFORE.search(pre) and not HEDGE.search(pre[-10:]):
                negated = True           # no fungus / without haze
            if not negated:
                hits.append(w)
                break
    return hits


def focal_lengths(title):
    vals = []
    for num, unit in re.findall(r"(\d{1,3}(?:\.\d)?)\s*(mm|cm)", norm(title)):
        v = float(num) * (10 if unit == "cm" else 1)
        if 10 <= v <= 1000:
            vals.append(v)
    return vals


def item_url(item_id, shop):
    return (f"https://jp.mercari.com/shops/product/{item_id}" if shop
            else f"https://jp.mercari.com/item/{item_id}")


# ---------------------------------------------------------------- 筛选

class Target:
    def __init__(self, cfg, defect_groups):
        self.cfg = cfg
        self.id = cfg["id"]
        self.name = cfg["name"]
        self.group = cfg.get("group", "")
        self.queries = cfg["queries"]
        self.match = re.compile(cfg["match"], re.I)
        self.exclude = re.compile(cfg["exclude"], re.I) if cfg.get("exclude") else None
        self.mount_required = re.compile(cfg["mount_required"], re.I) if cfg.get("mount_required") else None
        self.mount_free = re.compile(cfg["mount_free"], re.I) if cfg.get("mount_free") else None
        self.max_focal = cfg.get("max_focal")
        self.max_condition = cfg.get("max_condition", 6)
        self.price_min = cfg.get("price_min", 0)
        self.budget = cfg.get("budget")
        self.defect_words = [w for g in cfg.get("defects", []) for w in defect_groups.get(g, [])]

    def title_reject(self, title, price, condition_id):
        """标题层面的筛选。返回 None 表示通过，否则返回排除原因。"""
        t = norm(title)
        if not self.match.search(t):
            return "标题不匹配"
        if self.exclude and self.exclude.search(t):
            return "标题含排除词"
        if self.mount_required and not self.mount_required.search(t) and not (
                self.mount_free and self.mount_free.search(t)):
            return "未标明 L39 螺口"
        if self.max_focal:
            fl = focal_lengths(title)
            if fl and max(fl) > self.max_focal:
                return f"焦段 {int(max(fl))}mm"
        if price is None or price < self.price_min:
            return "价格过低（多为配件/说明书）"
        if condition_id and condition_id > self.max_condition:
            return f"成色：{CONDITION_CN.get(condition_id, condition_id)}"
        bad = find_defects(title, self.defect_words)
        if bad:
            return "标题提到：" + "、".join(bad)
        return None


def load_config():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    groups = cfg.get("defects", {})
    return cfg.get("settings", {}), [Target(t, groups) for t in cfg["targets"]]


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"items": {}, "medians": {}, "rejected": {}, "runs": 0}


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- 煤炉访问

class Mercari:
    def __init__(self):
        from mercapi import Mercapi
        from mercapi.requests import SearchRequestData
        self.m = Mercapi()
        self.S = SearchRequestData

    async def search(self, query, sold=False, price_min=None, price_max=None):
        await asyncio.sleep(1.5)
        res = await self.m.search(
            query,
            sort_by=self.S.SortBy.SORT_CREATED_TIME,
            sort_order=self.S.SortOrder.ORDER_DESC,
            status=[self.S.Status.STATUS_SOLD_OUT if sold else self.S.Status.STATUS_ON_SALE],
            price_min=price_min or None,
            price_max=price_max or None,
        )
        out = []
        for it in res.items:
            out.append({
                "id": it.id_,
                "name": it.name,
                "price": it.real_price,
                "condition": it.item_condition_id,
                "thumb": (it.thumbnails or [None])[0],
                "shop": "BEYOND" in (it.item_type or "").upper(),
                "created": it.created.timestamp() if it.created else None,
                "status": it.status,
            })
        return out

    async def detail(self, item_id):
        await asyncio.sleep(1.2)
        it = await self.m.item(item_id)
        if it is None:
            return None
        return {"description": it.description or "", "status": it.status or "",
                "price": it.price, "photos": (it.photos or [])[:4]}


# ---------------------------------------------------------------- 主流程

async def run(merc, settings, targets, state, log):
    items, rejected, medians = state["items"], state["rejected"], state["medians"]
    first_run = state.get("runs", 0) == 0
    errors, new_deals, price_drops = [], [], []
    detail_budget = settings.get("max_detail_checks", 40)
    deal_threshold = settings.get("deal_threshold", 0.15)
    min_samples = settings.get("min_sold_samples", 5)
    over_show = settings.get("over_budget_show", 1.15)
    ok_queries = 0

    for tg in targets:
        # 1) 近期成交中位数（每 24 小时更新一次）
        med = medians.get(tg.id)
        if not med or NOW - med.get("updated", 0) > DAY:
            prices, seen = [], set()
            for q in tg.queries[:3]:
                try:
                    for r in await merc.search(q, sold=True, price_min=tg.price_min):
                        if r["id"] in seen or tg.title_reject(r["name"], r["price"], None):
                            continue
                        seen.add(r["id"])
                        prices.append(r["price"])
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{tg.name} 成交检索「{q}」失败：{type(e).__name__}")
            if prices or not med:
                medians[tg.id] = {"value": statistics.median(prices) if len(prices) >= min_samples else None,
                                  "n": len(prices), "updated": NOW}
            med = medians[tg.id]
            log(f"[{tg.name}] 成交样本 {med['n']}，中位数 {med['value']}")
        median = med.get("value")

        # 2) 在售商品
        price_max = int(tg.budget * over_show) if tg.budget else None
        found, target_ok = {}, True
        for q in tg.queries:
            try:
                for r in await merc.search(q, price_min=tg.price_min, price_max=price_max):
                    found.setdefault(r["id"], r)
                ok_queries += 1
            except Exception as e:  # noqa: BLE001
                target_ok = False
                errors.append(f"{tg.name} 检索「{q}」失败：{type(e).__name__}: {str(e)[:80]}")
        log(f"[{tg.name}] 在售结果 {len(found)} 件")

        for iid, r in found.items():
            rkey = f"{tg.id}:{iid}"
            mine = items.get(iid, {}).get("target") == tg.id
            if rkey in rejected or (iid in items and not mine):
                continue
            reason = tg.title_reject(r["name"], r["price"], r["condition"])
            if reason:
                if mine:
                    items.pop(iid, None)  # 规则改严后，旧记录也一并移除
                if reason not in ("标题不匹配",):
                    rejected[rkey] = {"reason": reason, "name": r["name"][:60], "ts": NOW}
                continue

            rec = items.get(iid)
            if rec is None:
                # 新商品：读取详细描述，检查霉/雾/划痕/快门等问题
                checked = False
                desc = ""
                if not r["shop"]:
                    if detail_budget <= 0:
                        continue          # 本次额度用完，下次再看
                    detail_budget -= 1
                    try:
                        d = await merc.detail(iid)
                    except Exception as e:  # noqa: BLE001
                        errors.append(f"读取详情 {iid} 失败：{type(e).__name__}")
                        continue
                    if d is None:
                        continue
                    desc, checked = d["description"], True
                    bad = find_defects(desc, tg.defect_words)
                    if bad:
                        rejected[rkey] = {"reason": "描述提到：" + "、".join(bad), "name": r["name"][:60], "ts": NOW}
                        continue
                rec = {
                    "id": iid, "target": tg.id, "group": tg.group, "name": r["name"],
                    "price": r["price"], "thumb": r["thumb"], "shop": r["shop"],
                    "condition": r["condition"], "url": item_url(iid, r["shop"]),
                    "first_seen": NOW, "listed": r["created"], "checked": checked,
                    "desc": desc[:600], "history": [[NOW, r["price"]]],
                }
                items[iid] = rec
                is_new = True
            else:
                is_new = False
                if r["price"] and r["price"] < rec["price"]:
                    if r["price"] <= rec["price"] * 0.95:
                        price_drops.append((rec, rec["price"], r["price"]))
                    rec["history"].append([NOW, r["price"]])
                elif r["price"] and r["price"] > rec["price"]:
                    rec["history"].append([NOW, r["price"]])
                rec["price"] = r["price"]
            rec["last_seen"], rec["active"] = NOW, True

            # 3) 判断是否「好货」
            rec["median"] = median
            rec["discount"] = round(1 - rec["price"] / median, 3) if median else None
            if tg.budget:
                rec["budget"] = tg.budget
                rec["deal"] = rec["price"] <= tg.budget
                rec["over_budget"] = rec["price"] > tg.budget
            else:
                rec["budget"] = None
                rec["over_budget"] = False
                rec["deal"] = rec["discount"] is not None and rec["discount"] >= deal_threshold
            if is_new and rec["deal"]:
                new_deals.append(rec)

        # 4) 本次没搜到的旧商品：确认是否已售出/下架
        if target_ok:
            for rec in items.values():
                if rec["target"] != tg.id or not rec.get("active") or rec["id"] in found:
                    continue
                if rec["shop"]:
                    if NOW - rec.get("last_seen", 0) > 3 * DAY:
                        rec["active"] = False
                    continue
                if detail_budget <= 0:
                    continue
                detail_budget -= 1
                try:
                    d = await merc.detail(rec["id"])
                    if d is None or "on_sale" not in (d["status"] or "").lower():
                        rec["active"] = False
                        rec["ended"] = NOW
                    else:
                        rec["last_seen"] = NOW
                except Exception:  # noqa: BLE001
                    pass

    # 5) 清理过期记录
    for iid in [k for k, v in items.items() if not v.get("active") and NOW - v.get("last_seen", 0) > 30 * DAY]:
        del items[iid]
    for iid in [k for k, v in rejected.items() if NOW - v.get("ts", 0) > 30 * DAY]:
        del rejected[iid]

    state["runs"] = state.get("runs", 0) + 1
    state["last_run"] = {"ts": NOW, "errors": errors[:30], "ok_queries": ok_queries,
                         "new_deals": len(new_deals)}
    return first_run, new_deals, price_drops, errors, ok_queries


# ---------------------------------------------------------------- 推送

def page_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return ""


def bark(title, body, log):
    key = os.environ.get("BARK_KEY", "").strip()
    if not key:
        log("未设置 BARK_KEY，跳过推送")
        return
    q = urllib.parse.quote
    url = f"https://api.day.app/{q(key, safe='')}/{q(title, safe='')}/{q(body, safe='')}"
    params = {"group": "镜头猎手"}
    if page_url():
        params["url"] = page_url()
    url += "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            log(f"Bark 推送完成：{resp.status}")
    except Exception as e:  # noqa: BLE001
        log(f"Bark 推送失败：{e}")


def pushplus(title, body, log):
    """推送到微信（PushPlus 推送加公众号）。"""
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if not token:
        log("未设置 PUSHPLUS_TOKEN，跳过微信推送")
        return
    import html
    content = "<br>".join(html.escape(line) for line in body.split("\n"))
    if page_url():
        content += f'<br><br><a href="{page_url()}">打开清单 ›</a>'
    payload = json.dumps({"token": token, "title": title, "content": content,
                          "template": "html"}).encode("utf-8")
    req = urllib.request.Request("https://www.pushplus.plus/send", data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8") or "{}")
        if res.get("code") == 200:
            log("微信推送完成")
        else:
            log(f"微信推送失败：{res.get('code')} {res.get('msg')}")
    except Exception as e:  # noqa: BLE001
        log(f"微信推送失败：{e}")


def send(title, body, log):
    """同时推送到 Bark 和微信；哪个没设置就跳过哪个。"""
    bark(title, body, log)
    pushplus(title, body, log)


def label(rec):
    if rec.get("budget"):
        return "预算内"
    if rec.get("discount") is not None:
        return f"比成交价低{round(rec['discount'] * 100)}%"
    return ""


def notify(settings, state, first_run, new_deals, price_drops, errors, ok_queries, log):
    if not settings.get("push", True):
        return
    if ok_queries == 0 and errors:
        last = state.get("last_fail_push", 0)
        if NOW - last > DAY:
            state["last_fail_push"] = NOW
            send("镜头猎手：抓取失败", "煤炉检索全部失败，可能被拦截。打开 GitHub Actions 日志查看。", log)
        return
    if first_run:
        total = sum(1 for v in state["items"].values() if v.get("active"))
        deals = sum(1 for v in state["items"].values() if v.get("active") and v.get("deal"))
        send("镜头猎手已启动", f"首次收录 {total} 件在售商品，其中 {deals} 件符合条件。点开看清单。", log)
        return
    lines = [f"{r['name'][:28]}  ¥{r['price']:,}（{label(r)}）" for r in new_deals[:6]]
    lines += [f"降价 {r['name'][:24]}  ¥{a:,}→¥{b:,}" for r, a, b in price_drops[:3]]
    if not lines:
        return
    more = len(new_deals) + len(price_drops) - len(lines)
    if more > 0:
        lines.append(f"……还有 {more} 件")
    title = f"镜头猎手：{len(new_deals)} 件新好货" if new_deals else "镜头猎手：有降价"
    send(title, "\n".join(lines), log)


# ---------------------------------------------------------------- 网页

def render(settings, targets, state):
    from datetime import datetime as _dt
    items = [v for v in state["items"].values()]
    items.sort(key=lambda v: v.get("first_seen", 0), reverse=True)
    data = {
        "title": settings.get("page_title", "镜头猎手"),
        "updated": _dt.fromtimestamp(state.get("last_run", {}).get("ts", NOW), TZ).strftime("%m-%d %H:%M"),
        "errors": state.get("last_run", {}).get("errors", []),
        "targets": [{"id": t.id, "name": t.name, "group": t.group, "budget": t.budget,
                     "median": (state["medians"].get(t.id) or {}).get("value"),
                     "n": (state["medians"].get(t.id) or {}).get("n", 0)} for t in targets],
        "items": [{k: v.get(k) for k in ("id", "target", "group", "name", "price", "thumb", "shop",
                                         "condition", "url", "first_seen", "checked", "desc",
                                         "history", "active", "deal", "over_budget", "budget",
                                         "median", "discount")} for v in items],
        "conditions": CONDITION_CN,
        "rejected": len(state["rejected"]),
    }
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    page = TEMPLATE_PATH.read_text(encoding="utf-8").replace("/*__DATA__*/null", blob)
    PAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PAGE_PATH.write_text(page, encoding="utf-8")


def main():
    def log(msg):
        print(msg, flush=True)

    settings, targets = load_config()
    state = load_state()
    # 配置改过（比如放宽了规则），就清空排除缓存和成交中位数，按新规则重新判断
    import hashlib
    cfg_hash = hashlib.sha1((ROOT / "config.yaml").read_bytes()).hexdigest()[:12]
    if state.get("config_hash") != cfg_hash:
        state["rejected"], state["medians"] = {}, {}
        state["config_hash"] = cfg_hash
    merc = Mercari()
    result = asyncio.run(run(merc, settings, targets, state, log))
    first_run, new_deals, price_drops, errors, ok_queries = result
    for e in errors:
        log("⚠ " + e)
    notify(settings, state, first_run, new_deals, price_drops, errors, ok_queries, log)
    save_state(state)
    render(settings, targets, state)
    log(f"完成：新好货 {len(new_deals)} 件，降价 {len(price_drops)} 件，成功检索 {ok_queries} 次")
    if ok_queries == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
