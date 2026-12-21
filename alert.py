#!/usr/bin/env python3
"""拍卖结束提醒：收藏（已同步到服务器）的雅虎拍卖，在结束前 60 分钟、30 分钟各用 Bark 提醒一次。

GitHub 的定时任务常会晚几分钟到十几分钟才启动，所以这里不是「到点才查」：
每次运行时，把接下来 LOOKAHEAD 分钟内要发的提醒排好，在任务里等到准点再发。
发之前会重新读一次商品页，拿最新的结束时间（雅虎有自动延长）、当前价和出价次数。"""

import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import hunter  # noqa: E402

SENT_PATH = ROOT / "data" / "alerts.json"
MARKS = [60, 30]           # 结束前几分钟提醒
LOOKAHEAD = 25 * 60        # 本次运行最多等多久（秒）
REFRESH_WITHIN = 3 * 3600  # 结束前 3 小时内，每次都重新读商品页


def log(msg):
    print(msg, flush=True)


def load_sent():
    try:
        return json.loads(SENT_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_sent(sent):
    # 只留最近 3 天的记录
    now = time.time()
    sent = {k: v for k, v in sent.items() if now - v.get("end", now) < 3 * 86400}
    SENT_PATH.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")


async def detail(yh, rec):
    try:
        return await yh.detail(rec["id"][2:])
    except Exception as e:  # noqa: BLE001
        log(f"读取商品页失败：{type(e).__name__}")
        return None


def fmt_end(ts):
    return datetime.fromtimestamp(ts, hunter.TZ).strftime("%m/%d %H:%M")


def message(rec, mark, d):
    price = (d or {}).get("price") or rec["price"]
    bids = (d or {}).get("bids")
    bids = rec.get("bids") if bids is None else bids
    end = (d or {}).get("end") or rec["end"]
    budget = rec.get("budget")
    tag = ""
    if budget:
        tag = "，在预算内" if price <= budget else f"，超预算 ¥{price - budget:,}"
    left = max(0, int((end - time.time()) // 60))
    title = f"⏰ 拍卖还剩 {left} 分钟" if abs(left - mark) > 3 else f"⏰ 拍卖还剩 {mark} 分钟"
    body = (f"{rec['name'][:40]}\n当前价 ¥{price:,}（{bids or 0} 次出价{tag}）\n结束时间 {fmt_end(end)}（台北）")
    return title, body


async def main():
    user = hunter.load_user()
    stars = set(user.get("stars") or [])
    state = hunter.load_state()
    sent = load_sent()
    yh = hunter.Yahoo()
    now = time.time()

    # 收藏里还在进行的雅虎拍卖
    recs = [r for k, r in state["items"].items()
            if k in stars and r.get("platform") == "yahoo" and r.get("kind") == "auction"
            and r.get("active") and r.get("end")]
    log(f"收藏的进行中拍卖：{len(recs)} 件")

    queue = []   # (发送时刻, 提醒点, 商品)
    for rec in recs:
        if rec["end"] - now < REFRESH_WITHIN:
            d = await detail(yh, rec)
            if d is None or d.get("status") != "open":
                log("有一件已结束或下架，跳过")
                continue
            rec["end"], rec["price"] = d.get("end") or rec["end"], d.get("price") or rec["price"]
            rec["bids"] = d.get("bids", rec.get("bids"))
        for m in MARKS:
            key = f"{rec['id']}:{m}"
            if key in sent and abs(sent[key].get("end", 0) - rec["end"]) < 6 * 3600:
                continue          # 这一档已经提醒过（自动延长不会重复提醒）
            t = rec["end"] - m * 60
            if rec["end"] <= now:
                continue
            if t <= now + LOOKAHEAD:
                queue.append((max(t, now), m, rec))
    queue.sort(key=lambda x: x[0])
    log(f"本次要发的提醒：{len(queue)} 条")

    for t, m, rec in queue:
        wait = t - time.time()
        if wait > 0:
            log(f"等待 {int(wait)} 秒后发送「{m} 分钟」提醒")
            await asyncio.sleep(wait)
        d = await detail(yh, rec)
        if d is not None and d.get("status") != "open":
            log("拍卖已结束，取消提醒")
            continue
        new_end = (d or {}).get("end") or rec["end"]
        if new_end - time.time() > m * 60 + 300:
            log("结束时间延后了，留到下次再提醒")
            continue
        smaller = [x for x in MARKS if x < m]
        if smaller and new_end - max(smaller) * 60 <= time.time():
            sent[f"{rec['id']}:{m}"] = {"end": new_end, "at": int(time.time()), "skipped": True}
            continue          # 已经过了更晚的提醒点，只发那一条，避免连发两条
        title, body = message(rec, m, d)
        hunter.bark(title, body, log, link=rec["url"], group="拍卖提醒", level="timeSensitive")
        sent[f"{rec['id']}:{m}"] = {"end": new_end, "at": int(time.time())}
        save_sent(sent)

    if not SENT_PATH.exists():
        save_sent(sent)


if __name__ == "__main__":
    asyncio.run(main())
