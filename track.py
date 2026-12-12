#!/usr/bin/env python3
"""物流跟踪：每小时查询日本邮政国际包裹（EMS / 国际小包 / e 包裹等），有新动态就推送。

单号放在 GitHub Secrets 的 TRACKING 里（一行一个，后面可以空格加备注），
轨迹用 TRACK_PASSWORD 加密后存进 docs/track.enc.json，网页输入密码才能查看。
为了不泄露单号，日志里只用「包裹 1」或备注指代，绝不打印单号。"""

import base64
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "docs" / "track.enc.json"
TZ = timezone(timedelta(hours=8))
NOW = time.time()
KDF_ITER = 200_000
KEEP_DELIVERED_DAYS = 14

# 日本邮政英文状态 → 中文
STATUS_CN = [
    (r"posting|collection|acceptance", "已收寄"),
    (r"arrival at outward office of exchange", "到达日本出口互换局"),
    (r"dispatch from outward office of exchange", "已从日本发出"),
    (r"arrival at transit office", "到达中转局"),
    (r"dispatch from transit office", "已从中转局发出"),
    (r"arrival at inward office of exchange", "到达目的地互换局"),
    (r"customs|held by", "海关处理中"),
    (r"returned from customs|clearance completed|released from customs", "已清关"),
    (r"dispatch from inward office of exchange", "已从目的地互换局发出"),
    (r"arrival at (delivery|destination) office|arrived at delivery", "到达投递局"),
    (r"out for delivery|in transit for delivery", "派送中"),
    (r"final delivery|delivered", "已签收"),
    (r"attempted delivery|unsuccessful delivery|notice of arrival|absence", "投递未成功，待再次投递或领取"),
    (r"retention|held at|awaiting collection", "在邮局保管，待领取"),
    (r"return(ed)? to sender|returned", "退回寄件人"),
    (r"in transit", "运输中"),
]
# 进度条用的阶段
STAGES = ["已收寄", "已离开日本", "到达目的地", "清关", "派送中", "已签收"]


def status_cn(s):
    t = (s or "").lower()
    if "returned from customs" in t or "clearance completed" in t or "released from customs" in t:
        return "已清关"
    for pat, cn in STATUS_CN:
        if re.search(pat, t):
            return cn
    return s or "—"


def stage_of(events):
    """根据全部轨迹判断进行到哪个阶段（0~5），-1 表示还没有记录。"""
    st = -1
    for e in events:
        t = e["status"].lower()
        if re.search(r"final delivery|delivered", t):
            st = max(st, 5)
        elif re.search(r"out for delivery|arrival at (delivery|destination) office|attempted|notice of arrival|retention", t):
            st = max(st, 4)
        elif re.search(r"customs|dispatch from inward", t):
            st = max(st, 3)
        elif "arrival at inward" in t:
            st = max(st, 2)
        elif re.search(r"dispatch from outward|transit", t):
            st = max(st, 1)
        elif re.search(r"posting|collection|acceptance|arrival at outward", t):
            st = max(st, 0)
    return st


def mask(num):
    return num[:4] + "****" + num[-4:] if len(num) > 8 else "****"


def label(p, i):
    return p.get("note") or f"包裹 {i + 1}"


# ---------------------------------------------------------------- 日本邮政页面解析

class Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self._stack = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._stack[-1].append([])
        elif tag in ("td", "th") and self._stack and self._stack[-1]:
            self._stack[-1][-1].append("")

    def handle_endtag(self, tag):
        if tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, data):
        if self._stack and self._stack[-1] and self._stack[-1][-1]:
            self._stack[-1][-1][-1] += data

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            self.handle_data(" ")


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


DATE_RE = re.compile(r"^\d{4}/\d{2}/\d{2}|^\d{2}/\d{2}/\d{4}")


def fetch(num):
    url = ("https://trackings.post.japanpost.jp/services/srv/search/direct?searchKind=S002&locale=en&reqCodeNo1="
           + urllib.parse.quote(num))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                                               "Accept-Language": "en,ja;q=0.8"})
    with urllib.request.urlopen(req, timeout=30) as r:
        page = r.read().decode("utf-8", "replace")
    p = Tables()
    p.feed(page)
    events, kind = [], ""
    for tb in p.tables:
        rows = [[clean(c) for c in row] for row in tb if row]
        flat = " ".join(" ".join(r) for r in rows[:2]).lower()
        if "class of goods" in flat:
            for i, row in enumerate(rows):
                if any("class of goods" in c.lower() for c in row) and i + 1 < len(rows):
                    hdr = [c.lower() for c in row]
                    j = next(k for k, c in enumerate(hdr) if "class of goods" in c)
                    if j < len(rows[i + 1]):
                        kind = rows[i + 1][j]
        if "shipping track record" in flat:
            for row in rows:
                if row and DATE_RE.match(row[0]) and len(row) >= 2:
                    row = row + [""] * (5 - len(row))
                    events.append({"time": row[0], "status": row[1], "detail": row[2],
                                   "office": row[3], "region": row[4]})
                elif events and row and re.fullmatch(r"[\d\-]{3,10}", row[0] or ""):
                    events[-1]["zip"] = row[0]
    found = bool(events) or "class of goods" in page.lower()
    return {"found": found, "kind": kind, "events": events}


# ---------------------------------------------------------------- 加密（与网页里的 WebCrypto 对应）

def derive(password, salt):
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, KDF_ITER, dklen=32)


def encrypt(obj, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    ct = AESGCM(derive(password, salt)).encrypt(iv, json.dumps(obj, ensure_ascii=False).encode("utf-8"), None)
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": KDF_ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def decrypt(blob, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    d = lambda k: base64.b64decode(blob[k])
    pt = AESGCM(derive(password, d("salt"))).decrypt(d("iv"), d("ct"), None)
    return json.loads(pt.decode("utf-8"))


# ---------------------------------------------------------------- 推送

def push(title, body, log):
    sys.path.insert(0, str(ROOT))
    import hunter
    link = hunter.page_url() + "#track" if hunter.page_url() else ""
    hunter.bark(title, body, log, link=link, group="物流")
    hunter.pushplus(title, body, log, link=link)


# ---------------------------------------------------------------- 主流程

def parse_secret(raw):
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"([A-Za-z]{2}\s?\d{3}\s?\d{3}\s?\d{3}\s?[A-Za-z]{2}|[A-Za-z0-9]{8,30})\s*[,，:：\s]?\s*(.*)$", line)
        if m:
            out.append((re.sub(r"\s", "", m.group(1)).upper(), m.group(2).strip()))
    return out


def main():
    def log(msg):
        print(msg, flush=True)

    raw, password = os.environ.get("TRACKING", ""), os.environ.get("TRACK_PASSWORD", "")
    if not raw.strip() or not password:
        log("未设置 TRACKING 或 TRACK_PASSWORD，跳过物流跟踪")
        return
    parcels_in = parse_secret(raw)
    old = {}
    first = True
    if OUT.exists():
        try:
            data = decrypt(json.loads(OUT.read_text(encoding="utf-8")), password)
            old = {p["num"]: p for p in data.get("parcels", [])}
            first = False
        except Exception:  # noqa: BLE001
            log("旧数据无法解密（可能改了密码），重新开始")

    parcels, notes = [], []
    for i, (num, note) in enumerate(parcels_in):
        prev = old.get(num, {})
        p = {"num": num, "masked": mask(num), "note": note or prev.get("note", ""),
             "events": prev.get("events", []), "kind": prev.get("kind", ""),
             "delivered_at": prev.get("delivered_at"), "updated": prev.get("updated"),
             "found": prev.get("found", False), "error": None}
        if p["delivered_at"] and NOW - p["delivered_at"] > KEEP_DELIVERED_DAYS * 86400:
            log(f"包裹 {i + 1}：签收超过 {KEEP_DELIVERED_DAYS} 天，不再显示")
            continue
        if not p["delivered_at"]:
            try:
                res = fetch(num)
                time.sleep(1.5)
                p["found"], p["kind"] = res["found"], res["kind"] or p["kind"]
                seen = {(e["time"], e["status"]) for e in p["events"]}
                new = [e for e in res["events"] if (e["time"], e["status"]) not in seen]
                if res["events"]:
                    p["events"] = res["events"]
                if new:
                    p["updated"] = NOW
                    if not first and num in old:
                        notes.append((p, i, new))
                if any(re.search(r"final delivery|delivered", e["status"].lower()) for e in p["events"]):
                    p["delivered_at"] = p["delivered_at"] or NOW
                log(f"包裹 {i + 1}：{len(p['events'])} 条轨迹，新增 {len(new)} 条")
            except Exception as e:  # noqa: BLE001
                p["error"] = type(e).__name__
                log(f"包裹 {i + 1}：查询失败 {type(e).__name__}")
        for e in p["events"]:
            e["cn"] = status_cn(e["status"])
        p["stage"] = stage_of(p["events"])
        parcels.append(p)
        if num not in old and not first:
            notes.append((p, i, None))   # 新加的单号

    # 推送
    if first and parcels:
        lines = []
        for i, p in enumerate(parcels):
            last = p["events"][-1] if p["events"] else None
            lines.append(f"{label(p, i)}（{p['masked']}）：{last['cn'] + ' ' + last['time'] if last else '暂未查到'}")
        push(f"物流跟踪已启动：{len(parcels)} 个包裹", "\n".join(lines[:8]), log)
    elif notes:
        lines = []
        for p, i, new in notes:
            if new is None:
                last = p["events"][-1] if p["events"] else None
                lines.append(f"新增跟踪 {label(p, i)}：{last['cn'] if last else '暂未查到'}")
            else:
                e = new[-1]
                place = e.get("office") or e.get("region") or ""
                lines.append(f"{label(p, i)}：{status_cn(e['status'])}" + (f" · {place}" if place else "") + f"（{e['time']}）")
        title = "物流更新：" + ("、".join(label(p, i) for p, i, _ in notes[:2]) + (" 等" if len(notes) > 2 else ""))
        push(title, "\n".join(lines[:8]), log)

    data = {"updated": datetime.fromtimestamp(NOW, TZ).strftime("%m-%d %H:%M"), "parcels": parcels}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(encrypt(data, password)), encoding="utf-8")
    log(f"完成：跟踪 {len(parcels)} 个包裹，推送 {len(notes) if not first else len(parcels)} 条")


if __name__ == "__main__":
    main()
