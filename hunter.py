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
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "data" / "state.json"
OFF_PATH = ROOT / "data" / "targets_off.json"     # 网页上关掉的检索目标
USER_PATH = ROOT / "data" / "user.json"           # 网页同步上来的隐藏 / 收藏
PAGE_PATH = ROOT / "docs" / "index.html"
TEMPLATE_PATH = ROOT / "page_template.html"
TZ = timezone(timedelta(hours=8))
NOW = time.time()
DAY = 86400

MAX_PHOTOS = 10          # 每件商品最多保存几张图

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
    def __init__(self, cfg, defect_groups, max_price=None, global_exclude=None):
        self.cfg = cfg
        self.id = cfg["id"]
        self.name = cfg["name"]
        self.group = cfg.get("group", "")
        self.queries = cfg["queries"]
        self.match = re.compile(cfg["match"], re.I)
        self.exclude = re.compile(cfg["exclude"], re.I) if cfg.get("exclude") else None
        self.require = re.compile(cfg["require"], re.I) if cfg.get("require") else None
        self.mount_required = re.compile(cfg["mount_required"], re.I) if cfg.get("mount_required") else None
        self.mount_free = re.compile(cfg["mount_free"], re.I) if cfg.get("mount_free") else None
        self.max_focal = cfg.get("max_focal")
        self.max_condition = cfg.get("max_condition", 6)
        self.price_min = cfg.get("price_min", 0)
        self.budget = cfg.get("budget")
        self.max_price = max_price        # 全局总价上限
        self.global_exclude = re.compile(global_exclude, re.I) if global_exclude else None
        self.defect_words = [w for g in cfg.get("defects", []) for w in defect_groups.get(g, [])]

    def title_reject(self, title, price, condition_id, low_price_ok=False, ignore_cap=False):
        """标题层面的筛选。返回 None 表示通过，否则返回排除原因。
        low_price_ok：雅虎低价起拍的拍卖，当前价低于 price_min 也先放行（另行排除配件）。"""
        t = norm(title)
        if not self.match.search(t) or (self.require and not self.require.search(t)):
            return "标题不匹配"
        if self.exclude and self.exclude.search(t):
            return "标题含排除词"
        if self.global_exclude and self.global_exclude.search(t):
            return "标题含排除词（书刊资料）"
        if self.mount_required and not self.mount_required.search(t) and not (
                self.mount_free and self.mount_free.search(t)):
            return "未标明 L39 螺口"
        if self.max_focal:
            fl = focal_lengths(title)
            if fl and max(fl) > self.max_focal:
                return f"焦段 {int(max(fl))}mm"
        if price is None or (price < self.price_min and not low_price_ok):
            return "价格过低（多为配件/说明书）"
        if self.max_price and price > self.max_price and not ignore_cap:
            return "超出总价上限"
        if condition_id and condition_id > self.max_condition:
            return f"成色：{CONDITION_CN.get(condition_id, condition_id)}"
        bad = find_defects(title, self.defect_words)
        if bad:
            return "标题提到：" + "、".join(bad)
        return None


def load_config():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    groups = cfg.get("defects", {})
    settings = cfg.get("settings", {})
    return settings, [Target(t, groups, settings.get("max_price"), settings.get("global_exclude")) for t in cfg["targets"]]


def load_off():
    """网页「检索目标」里关掉的目标 id。"""
    try:
        return set(json.loads(OFF_PATH.read_text(encoding="utf-8")).get("off", []))
    except Exception:  # noqa: BLE001
        return set()


def load_user():
    try:
        u = json.loads(USER_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        u = {}
    return {"hidden": u.get("hidden") or {}, "stars": u.get("stars") or [], "settings": u.get("settings") or {}}


def save_user(u):
    USER_PATH.parent.mkdir(parents=True, exist_ok=True)
    USER_PATH.write_text(json.dumps(u, ensure_ascii=False, indent=1), encoding="utf-8")


def cap(price_max, settings):
    """搜索时的价格上限：预算上浮范围和全局总价上限，取较小的。"""
    m = settings.get("max_price")
    vals = [v for v in (price_max, m) if v]
    return min(vals) if vals else None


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
                "price": it.price, "photos": (it.photos or [])[:MAX_PHOTOS]}

    async def product(self, product_id):
        """煤炉商店（Mercari Shops）商品的描述。"""
        await asyncio.sleep(1.2)
        p = await self.m.product(product_id)
        if p is None:
            return None
        pd = p.product_detail
        return {"description": (pd.description if pd else "") or "",
                "photos": list((pd.photos if pd else None) or [])[:MAX_PHOTOS]}


# ---------------------------------------------------------------- 雅虎日拍访问

# 雅虎成色 → 与煤炉相同的 1~6 等级
YAHOO_COND = {"NEW": 1, "USED10": 2, "USED20": 3, "USED40": 4, "USED60": 5, "USED80": 6, "JUNK": 6}
# 低价起拍的拍卖里，标题像配件的就排除
ACCESSORY = re.compile(r"[^使費利信]用|対応|(?<!ボディ)(?<!本体)(?<!レンズ)(?:のみ|単品)|ケース(?!付)|キャップ(?!付)|ストラップ(?!付)|"
                       r"フード(?!付)|フィルター(?!付)|アダプ|リング|説明書|書籍|ムック|カタログ|ポスター|ステッカー|"
                       r"の本|本『|特集|図鑑|雑誌|ブック|book|sharan|シャラン|ミニチュア|模型|フィギュア")


def iso_ts(s):
    try:
        return datetime.fromisoformat(s).timestamp() if s else None
    except ValueError:
        return None


def strip_html(s):
    import html
    s = re.sub(r"(?i)<br\s*/?>|</(div|p|tr|li)>", "\n", s or "")
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\n{3,}", "\n\n", s).strip()


class Yahoo:
    BASE = "https://auctions.yahoo.co.jp"
    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

    def _get(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": self.UA, "Accept-Language": "ja,en;q=0.8"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    @staticmethod
    def _state(page):
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
        if not m:
            raise ValueError("页面结构变化（找不到 __NEXT_DATA__）")
        return json.loads(m.group(1))["props"]["pageProps"]["initialState"]

    async def search(self, query, closed=False, price_min=None, price_max=None):
        await asyncio.sleep(1.5)
        params = {"p": query, "va": query, "n": 100, "s1": "end" if closed else "new", "o1": "d"}
        if price_min:
            params["aucminprice"] = price_min
        if price_max:
            params["aucmaxprice"] = price_max
        path = "closedsearch/closedsearch" if closed else "search/search"
        page = await asyncio.to_thread(self._get, f"{self.BASE}/{path}?" + urllib.parse.urlencode(params))
        listing = self._state(page)["search"]["items"]["listing"]
        out = []
        for x in listing.get("items") or []:
            if not x.get("auctionId") or x.get("price") is None:
                continue
            out.append({
                "id": x["auctionId"],
                "name": x.get("title") or "",
                "price": int(x["price"]),
                "buy_now": x.get("buyNowPrice"),
                "fixed": bool(x.get("isFixedPrice")),
                "bids": x.get("bidCount") or 0,
                "end": iso_ts(x.get("endTime")),
                "created": iso_ts(x.get("startTime")),
                "condition": YAHOO_COND.get(x.get("itemCondition")),
                "thumb": x.get("imageUrl"),
                "store": bool((x.get("seller") or {}).get("isStore")),
            })
        return out

    async def detail(self, auction_id):
        await asyncio.sleep(1.2)
        try:
            page = await asyncio.to_thread(self._get, f"{self.BASE}/jp/auction/{auction_id}")
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return None
            raise
        it = (self._state(page).get("item", {}).get("detail") or {}).get("item")
        if not it:
            return None
        desc = strip_html(it.get("descriptionHtml") or "\n".join(it.get("description") or []))
        return {"description": desc, "status": it.get("status") or "",
                "price": it.get("taxinPrice") or it.get("price"), "bids": it.get("bids"),
                "end": iso_ts(it.get("endTime")),
                "photos": [x.get("image") for x in (it.get("img") or []) if x.get("image")][:MAX_PHOTOS]}


# ---------------------------------------------------------------- 主流程

async def run(merc, settings, targets, state, log):
    items, rejected, medians = state["items"], state["rejected"], state["medians"]
    first_run = state.get("runs", 0) == 0
    errors, new_deals, price_drops = [], [], []
    detail_budget = settings.get("max_detail_checks", 40)
    recheck_budget = settings.get("max_rechecks", 60)     # 复查旧商品单独计数，免得挤掉新商品
    shop_budget = settings.get("max_shop_checks", 80)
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
                        if r["id"] in seen or tg.title_reject(r["name"], r["price"], None, ignore_cap=True):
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
        price_max = cap(int(tg.budget * over_show) if tg.budget else None, settings)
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
                photos = []
                if r["shop"] and shop_budget > 0:
                    shop_budget -= 1
                    try:
                        d = await merc.product(iid)
                        if d is not None:
                            desc, checked, photos = d["description"], True, d["photos"]
                    except Exception as e:  # noqa: BLE001
                        errors.append(f"读取商店商品 {iid} 失败：{type(e).__name__}")
                    if checked:
                        bad = find_defects(desc[:2000], tg.defect_words)
                        if bad:
                            rejected[rkey] = {"reason": "描述提到：" + "、".join(bad), "name": r["name"][:60], "ts": NOW}
                            continue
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
                    desc, checked, photos = d["description"], True, d["photos"]
                    bad = find_defects(desc, tg.defect_words)
                    if bad:
                        rejected[rkey] = {"reason": "描述提到：" + "、".join(bad), "name": r["name"][:60], "ts": NOW}
                        continue
                rec = {
                    "id": iid, "platform": "mercari", "target": tg.id, "group": tg.group, "name": r["name"],
                    "price": r["price"], "thumb": r["thumb"], "shop": r["shop"],
                    "condition": r["condition"], "url": item_url(iid, r["shop"]),
                    "first_seen": NOW, "listed": r["created"], "checked": checked,
                    "desc": desc[:600], "history": [[NOW, r["price"]]], "photos": photos,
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
            rec["soft"] = find_defects((rec.get("desc") or "")[:2000], settings.get("soft_defects") or [])
            judge(rec, tg, median, deal_threshold)
            if is_new and rec["deal"]:
                new_deals.append(rec)

        # 4) 本次没搜到的旧商品：确认是否已售出/下架
        if target_ok:
            for rec in items.values():
                if (rec["target"] != tg.id or rec.get("platform", "mercari") != "mercari"
                        or not rec.get("active") or rec["id"] in found):
                    continue
                if rec["shop"]:
                    if NOW - rec.get("last_seen", 0) > 3 * DAY:
                        rec["active"] = False
                    continue
                if recheck_budget <= 0 or NOW - rec.get("last_seen", 0) < 5 * 3600:
                    continue
                recheck_budget -= 1
                try:
                    d = await merc.detail(rec["id"])
                    if d is None or "on_sale" not in (d["status"] or "").lower():
                        rec["active"] = False
                        rec["ended"] = NOW
                    else:
                        rec["last_seen"] = NOW
                        if d.get("price") and d["price"] != rec["price"]:
                            rec["history"].append([NOW, d["price"]])
                            rec["price"] = d["price"]
                        if tg.max_price and rec["price"] > tg.max_price:
                            rec["active"], rec["ended"], rec["ended_reason"] = False, NOW, "超出总价上限"
                except Exception:  # noqa: BLE001
                    pass

    # 补读以前没读过描述 / 没存图片的商品（好货优先）
    tmap = {t.id: t for t in targets}
    photo_budget = settings.get("max_photo_checks", 120)
    for key, rec in sorted(items.items(), key=lambda kv: not kv[1].get("deal")):
        if not (rec.get("active") and rec.get("platform", "mercari") == "mercari" and rec.get("target") in tmap):
            continue
        if rec.get("shop"):
            if (rec.get("checked") and rec.get("photos")) or shop_budget <= 0:
                continue
            shop_budget -= 1
            try:
                d = await merc.product(rec["id"])
            except Exception:  # noqa: BLE001
                continue
            if d is None:
                continue
            rec["photos"] = d["photos"] or rec.get("photos") or []
            if not rec.get("checked"):
                rec["desc"], rec["checked"] = d["description"][:600], True
                bad = find_defects(d["description"][:2000], tmap[rec["target"]].defect_words)
                if bad:
                    rejected[f"{rec['target']}:{key}"] = {"reason": "描述提到：" + "、".join(bad), "name": rec["name"][:60], "ts": NOW}
                    del items[key]
        else:
            if rec.get("photos") or photo_budget <= 0:
                continue
            photo_budget -= 1
            try:
                d = await merc.detail(rec["id"])
            except Exception:  # noqa: BLE001
                continue
            if d is None or "on_sale" not in (d["status"] or "").lower():
                rec["active"], rec["ended"] = False, NOW
                continue
            rec["photos"] = d["photos"] or []

    # 雅虎日拍
    ctx = {"errors": errors, "new_deals": new_deals, "price_drops": price_drops, "ok_queries": ok_queries}
    if settings.get("yahoo", True):
        await run_yahoo(Yahoo(), settings, targets, state, log, ctx)
    ok_queries = ctx["ok_queries"]

    # 5) 清理过期记录
    keep = set(load_user()["stars"])
    for iid in [k for k, v in items.items() if not v.get("active") and NOW - v.get("last_seen", 0) > 30 * DAY and k not in keep]:
        del items[iid]
    for iid in [k for k, v in rejected.items() if NOW - v.get("ts", 0) > 30 * DAY]:
        del rejected[iid]

    state["runs"] = state.get("runs", 0) + 1
    state["last_run"] = {"ts": NOW, "errors": errors[:30], "ok_queries": ok_queries,
                         "new_deals": len(new_deals), "yahoo_intro": ctx.get("yahoo_intro")}
    return first_run, new_deals, price_drops, errors, ok_queries


def mark_soft(settings, state):
    """描述里写了「按现状出售 / 无保证」的：保留，但不算好货。"""
    words = settings.get("soft_defects") or []
    for rec in state["items"].values():
        rec["soft"] = find_defects((rec.get("desc") or "")[:2000], words) if words else []
        if rec["soft"]:
            rec["deal"] = False


def judge(rec, tg, median, deal_threshold):
    """有预算按预算判断；没预算按成交中位数判断。"""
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
    if rec.get("soft"):
        rec["deal"] = False


async def run_yahoo(yh, settings, targets, state, log, ctx):
    """雅虎日拍：流程与煤炉相同，记录的 id 前缀为 y:。"""
    items, rejected, medians = state["items"], state["rejected"], state["medians"]
    errors, new_deals, price_drops = ctx["errors"], ctx["new_deals"], ctx["price_drops"]
    first_yahoo = state.get("yahoo_runs", 0) == 0
    detail_budget = settings.get("max_detail_checks_yahoo", 40)
    recheck_budget = settings.get("max_rechecks_yahoo", 80)
    deal_threshold = settings.get("deal_threshold", 0.15)
    min_samples = settings.get("min_sold_samples", 5)
    over_show = settings.get("over_budget_show", 1.15)
    ok_before = ctx["ok_queries"]

    for tg in targets:
        # 1) 雅虎落札（成交）中位数，每 24 小时更新
        mk = "y:" + tg.id
        med = medians.get(mk)
        if not med or NOW - med.get("updated", 0) > DAY:
            prices, seen = [], set()
            for q in tg.queries[:3]:
                try:
                    for r in await yh.search(q, closed=True, price_min=tg.price_min):
                        if r["id"] in seen or tg.title_reject(r["name"], r["price"], None, ignore_cap=True):
                            continue
                        seen.add(r["id"])
                        prices.append(r["price"])
                except Exception as e:  # noqa: BLE001
                    errors.append(f"雅虎 {tg.name} 成交检索「{q}」失败：{type(e).__name__}")
            if prices or not med:
                medians[mk] = {"value": statistics.median(prices) if len(prices) >= min_samples else None,
                               "n": len(prices), "updated": NOW}
            med = medians[mk]
            log(f"[雅虎 {tg.name}] 成交样本 {med['n']}，中位数 {med['value']}")
        median = med.get("value")

        # 2) 在售（拍卖 + 一口价）。拍卖按当前价筛，所以低价起拍的也会被找到
        price_max = cap(int(tg.budget * over_show) if tg.budget else None, settings)
        found, target_ok = {}, True
        for q in tg.queries:
            try:
                for r in await yh.search(q, price_max=price_max):
                    found.setdefault("y:" + r["id"], r)
                ctx["ok_queries"] += 1
            except Exception as e:  # noqa: BLE001
                target_ok = False
                errors.append(f"雅虎 {tg.name} 检索「{q}」失败：{type(e).__name__}: {str(e)[:80]}")
        log(f"[雅虎 {tg.name}] 在售结果 {len(found)} 件")

        for key, r in found.items():
            aid = r["id"]
            rkey = f"y:{tg.id}:{aid}"
            mine = items.get(key, {}).get("target") == tg.id
            if rkey in rejected or (key in items and not mine):
                continue
            low_start = (not r["fixed"]) and r["price"] < tg.price_min
            reason = tg.title_reject(r["name"], r["price"], r["condition"], low_price_ok=low_start)
            if not reason and low_start and ACCESSORY.search(norm(r["name"])):
                reason = "价格过低（多为配件/说明书）"
            if reason:
                if mine:
                    items.pop(key, None)
                if reason != "标题不匹配":
                    rejected[rkey] = {"reason": reason, "name": r["name"][:60], "ts": NOW}
                continue

            rec = items.get(key)
            if rec is None:
                if detail_budget <= 0:
                    continue
                detail_budget -= 1
                try:
                    d = await yh.detail(aid)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"雅虎 读取详情 {aid} 失败：{type(e).__name__}")
                    continue
                if d is None:
                    continue
                desc = d["description"]
                bad = find_defects(desc[:2000], tg.defect_words)   # 只看正文前段，避开店铺免责模板
                if bad:
                    rejected[rkey] = {"reason": "描述提到：" + "、".join(bad), "name": r["name"][:60], "ts": NOW}
                    continue
                rec = {
                    "id": key, "platform": "yahoo", "target": tg.id, "group": tg.group, "name": r["name"],
                    "price": r["price"], "thumb": r["thumb"], "shop": r["store"],
                    "condition": r["condition"], "url": f"{Yahoo.BASE}/jp/auction/{aid}",
                    "first_seen": NOW, "listed": r["created"], "checked": True,
                    "desc": desc[:600], "history": [[NOW, r["price"]]], "photos": d.get("photos") or [],
                }
                items[key] = rec
                is_new = True
            else:
                is_new = False
                if r["price"] != rec["price"]:
                    if r["fixed"] and r["price"] <= rec["price"] * 0.95:
                        price_drops.append((rec, rec["price"], r["price"]))
                    rec["history"].append([NOW, r["price"]])
                rec["price"] = r["price"]
            rec.update({"kind": "fixed" if r["fixed"] else "auction", "buy_now": r["buy_now"],
                        "bids": r["bids"], "end": r["end"], "low_start": low_start,
                        "last_seen": NOW, "active": True})

            # 3) 判断是否「好货」：拍卖按刷新时的当前价判断
            rec["soft"] = find_defects((rec.get("desc") or "")[:2000], settings.get("soft_defects") or [])
            judge(rec, tg, median, deal_threshold)
            if is_new and rec["deal"] and not first_yahoo:
                new_deals.append(rec)

        # 4) 本次没搜到的：已结束，或价格涨出范围
        if target_ok:
            for rec in items.values():
                if (rec["target"] != tg.id or rec.get("platform") != "yahoo"
                        or not rec.get("active") or rec["id"] in found):
                    continue
                if rec.get("end") and rec["end"] < NOW:
                    rec["active"], rec["ended"] = False, NOW
                    continue
                if recheck_budget <= 0 or NOW - rec.get("last_seen", 0) < 5 * 3600:
                    continue
                recheck_budget -= 1
                try:
                    d = await yh.detail(rec["id"][2:])
                except Exception:  # noqa: BLE001
                    continue
                if d is None or d["status"] != "open":
                    rec["active"], rec["ended"] = False, NOW
                    continue
                rec["last_seen"] = NOW
                if d["price"] and d["price"] != rec["price"]:
                    rec["history"].append([NOW, d["price"]])
                    rec["price"] = d["price"]
                rec["bids"], rec["end"] = d.get("bids", rec.get("bids")), d.get("end") or rec.get("end")
                if (tg.budget and rec["price"] > tg.budget * over_show) or (tg.max_price and rec["price"] > tg.max_price):
                    rec["active"], rec["ended"], rec["ended_reason"] = False, NOW, "价格已超出预算"
                    continue
                judge(rec, tg, rec.get("median"), deal_threshold)

    # 补存以前没存图片的雅虎商品（好货优先）
    photo_budget = settings.get("max_photo_checks_yahoo", 80)
    for rec in sorted(items.values(), key=lambda r: not r.get("deal")):
        if photo_budget <= 0:
            break
        if rec.get("platform") != "yahoo" or not rec.get("active") or rec.get("photos"):
            continue
        photo_budget -= 1
        try:
            d = await yh.detail(rec["id"][2:])
        except Exception:  # noqa: BLE001
            continue
        if d is None:
            continue
        rec["photos"] = d.get("photos") or []

    if ctx["ok_queries"] > ok_before:
        state["yahoo_runs"] = state.get("yahoo_runs", 0) + 1
        if first_yahoo:
            ys = [v for v in items.values() if v.get("platform") == "yahoo" and v.get("active")]
            ctx["yahoo_intro"] = (len(ys), sum(1 for v in ys if v.get("deal")))


# ---------------------------------------------------------------- 推送

def page_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return ""


def bark(title, body, log, link=None, group="镜头猎手", level=None):
    key = os.environ.get("BARK_KEY", "").strip()
    if not key:
        log("未设置 BARK_KEY，跳过推送")
        return
    q = urllib.parse.quote
    url = f"https://api.day.app/{q(key, safe='')}/{q(title, safe='')}/{q(body, safe='')}"
    params = {"group": group}
    if level:
        params["level"] = level          # timeSensitive：专注模式下也会提醒
    link = link or page_url()
    if link:
        params["url"] = link
    url += "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            log(f"Bark 推送完成：{resp.status}")
    except Exception as e:  # noqa: BLE001
        log(f"Bark 推送失败：{e}")


def pushplus(title, body, log, link=None):
    """推送到微信（PushPlus 推送加公众号）。"""
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if not token:
        log("未设置 PUSHPLUS_TOKEN，跳过微信推送")
        return
    import html
    content = "<br>".join(html.escape(line) for line in body.split("\n"))
    link = link or page_url()
    if link:
        content += f'<br><br><a href="{link}">打开网页 ›</a>'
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


def left_text(end):
    if not end:
        return ""
    sec = end - NOW
    if sec <= 0:
        return "已结束"
    h = int(sec // 3600)
    return f"剩{h // 24}天{h % 24}小时" if h >= 24 else f"剩{h}小时{int(sec % 3600 // 60)}分"


def label(rec):
    parts = []
    if rec.get("platform") == "yahoo" and rec.get("kind") == "auction":
        parts.append("拍卖当前价")
        if rec.get("end"):
            parts.append(left_text(rec["end"]))
    if rec.get("budget"):
        parts.append("预算内")
    elif rec.get("discount") is not None:
        parts.append(f"比成交价低{round(rec['discount'] * 100)}%")
    return "·".join(parts)


def src(rec):
    return "【雅虎】" if rec.get("platform") == "yahoo" else "【煤炉】"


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
    lines = [f"{src(r)}{r['name'][:24]}  ¥{r['price']:,}（{label(r)}）" for r in new_deals[:6]]
    lines += [f"{src(r)}降价 {r['name'][:20]}  ¥{a:,}→¥{b:,}" for r, a, b in price_drops[:3]]
    intro = state.get("last_run", {}).get("yahoo_intro")
    if intro:
        lines.insert(0, f"雅虎日拍已加入：收录 {intro[0]} 件在售，其中 {intro[1]} 件符合条件")
    if not lines:
        return
    more = len(new_deals) + len(price_drops) - len(lines)
    if more > 0:
        lines.append(f"……还有 {more} 件")
    title = (f"镜头猎手：{len(new_deals)} 件新好货" if new_deals
             else "镜头猎手：有降价" if price_drops else "镜头猎手：雅虎日拍已加入")
    send(title, "\n".join(lines), log)


# ---------------------------------------------------------------- 网页

def purge_by_rules(targets, state, log):
    """规则改过后，把清单里已有、但按新规则不该出现的商品移除。"""
    tmap = {t.id: t for t in targets}
    drop = []
    for key, rec in state["items"].items():
        tg = tmap.get(rec.get("target"))
        if tg is None:
            drop.append(key)
            continue
        low = bool(rec.get("low_start"))
        bad = tg.title_reject(rec.get("name", ""), rec.get("price"), rec.get("condition"), low_price_ok=low)
        if not bad and low and ACCESSORY.search(norm(rec.get("name", ""))):
            bad = "配件"
        if bad and bad != "价格过低（多为配件/说明书）":
            drop.append(key)
    for key in drop:
        del state["items"][key]
    if drop:
        log(f"按新规则移除 {len(drop)} 件旧商品")


def clean_desc(t):
    t = re.sub(r"[ \t\u3000]+\n", "\n", t or "")
    return re.sub(r"\n{2,}", "\n", t).strip()


def translate_descs(settings, state, log):
    """把商品描述翻译成繁体中文（结果存起来，每件只翻一次）。好货优先。"""
    if not settings.get("translate", True):
        return
    tl = settings.get("translate_to", "zh-TW")
    budget = settings.get("max_translations", 250)
    todo = [r for r in state["items"].values()
            if r.get("active") and r.get("desc") and not r.get("desc_zh")]
    todo.sort(key=lambda r: (not r.get("deal"), -(r.get("first_seen") or 0)))
    done = fails = 0
    for rec in todo[:budget]:
        src = clean_desc(rec["desc"])
        if not src:
            continue
        url = ("https://translate.googleapis.com/translate_a/single?client=gtx&dt=t&sl=auto&tl="
               + urllib.parse.quote(tl) + "&q=" + urllib.parse.quote(src))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.loads(r.read().decode("utf-8"))
            zh = "".join(seg[0] for seg in res[0] if seg and seg[0])
            if zh.strip():
                rec["desc_zh"] = zh.strip()
                done += 1
                fails = 0
        except Exception as e:  # noqa: BLE001
            fails += 1
            if fails == 1:
                log(f"翻译失败：{type(e).__name__}: {str(e)[:80]}")
            if fails >= 5:
                log("连续翻译失败，本次先停止")
                break
        time.sleep(0.4)
    left = len(todo) - done
    log(f"翻译描述 {done} 件，还剩 {max(left, 0)} 件")


def fetch_fx(settings, state, log):
    """抓取当天汇率（以日元为基准），失败就沿用上次的。"""
    curs = settings.get("currencies", ["JPY", "USD", "TWD", "CNY", "HKD", "AUD"])
    old = state.get("fx")
    if old and NOW - old.get("ts", 0) < 6 * 3600:
        return
    try:
        req = urllib.request.Request("https://open.er-api.com/v6/latest/JPY",
                                     headers={"User-Agent": "lens-hunter"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read().decode("utf-8"))
        rates = res["rates"]
        state["fx"] = {"rates": {c: rates[c] for c in curs if c in rates}, "ts": NOW,
                       "updated": datetime.fromtimestamp(NOW, TZ).strftime("%m-%d %H:%M")}
        log(f"汇率已更新：{state['fx']['rates']}")
    except Exception as e:  # noqa: BLE001
        log(f"汇率获取失败，沿用上次：{e}")


def render(settings, targets, state, off=frozenset()):
    from datetime import datetime as _dt
    items = [v for v in state["items"].values()]
    items.sort(key=lambda v: v.get("first_seen", 0), reverse=True)
    data = {
        "title": settings.get("page_title", "镜头猎手"),
        "updated": _dt.fromtimestamp(state.get("last_run", {}).get("ts", NOW), TZ).strftime("%m-%d %H:%M"),
        "errors": state.get("last_run", {}).get("errors", []),
        "targets": [{"id": t.id, "name": t.name, "group": t.group, "budget": t.budget, "off": t.id in off,
                     "median": (state["medians"].get(t.id) or {}).get("value"),
                     "n": (state["medians"].get(t.id) or {}).get("n", 0),
                     "y_median": (state["medians"].get("y:" + t.id) or {}).get("value"),
                     "y_n": (state["medians"].get("y:" + t.id) or {}).get("n", 0)} for t in targets],
        "items": [dict({k: v.get(k) for k in ("id", "target", "group", "name", "price", "thumb", "shop",
                                              "condition", "url", "first_seen", "checked", "desc",
                                              "history", "active", "deal", "over_budget", "budget",
                                              "median", "discount", "kind", "buy_now", "bids", "end",
                                              "low_start", "ended_reason", "desc_zh", "photos", "soft")},
                       platform=v.get("platform", "mercari")) for v in items],
        "fx": state.get("fx"),
        "currencies": settings.get("currencies", ["JPY", "USD", "TWD", "CNY", "HKD", "AUD"]),
        "default_currency": settings.get("default_currency", "JPY"),
        "repo": os.environ.get("GITHUB_REPOSITORY") or settings.get("repo", ""),
        "user": load_user(),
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

    settings, all_targets = load_config()
    off = load_off()
    targets = [t for t in all_targets if t.id not in off]
    if off:
        log(f"网页上关掉了 {len(off)} 个检索目标，本次跳过")
    state = load_state()
    # 配置改过（比如放宽了规则），就清空排除缓存和成交中位数，按新规则重新判断
    import hashlib
    cfg_hash = hashlib.sha1((ROOT / "config.yaml").read_bytes()).hexdigest()[:12]
    if state.get("config_hash") != cfg_hash:
        # 「描述提到问题词」的排除只在问题词表变化时才重新判断（否则要重读几百件商品的描述）
        raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        dhash = hashlib.sha1(json.dumps(raw.get("defects", {}), ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
        keep_desc = state.get("defects_hash") in (None, dhash)
        state["rejected"] = {k: v for k, v in state["rejected"].items()
                             if keep_desc and str(v.get("reason", "")).startswith("描述提到")}
        state["medians"] = {}
        state["config_hash"], state["defects_hash"] = cfg_hash, dhash
    purge_by_rules(targets, state, log)
    mark_soft(settings, state)
    fetch_fx(settings, state, log)
    merc = Mercari()
    result = asyncio.run(run(merc, settings, targets, state, log))
    first_run, new_deals, price_drops, errors, ok_queries = result
    hidden = load_user()["hidden"]
    new_deals = [r for r in new_deals if r["id"] not in hidden]
    price_drops = [x for x in price_drops if x[0]["id"] not in hidden]
    for e in errors:
        log("⚠ " + e)
    notify(settings, state, first_run, new_deals, price_drops, errors, ok_queries, log)
    translate_descs(settings, state, log)
    save_state(state)
    render(settings, all_targets, state, off)
    log(f"完成：新好货 {len(new_deals)} 件，降价 {len(price_drops)} 件，成功检索 {ok_queries} 次")
    if ok_queries == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
