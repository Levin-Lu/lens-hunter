#!/usr/bin/env python3
"""国内相机热度消息：docs/cn_news.json 由 Claude 的定时任务写入，这里只负责校验和推送（每条只推一次）。"""
import json, time
from pathlib import Path

import hunter

ROOT = Path(__file__).parent
SRC, SENT = ROOT / "docs" / "cn_news.json", ROOT / "data" / "cn_sent.json"


def main():
    items = json.loads(SRC.read_text(encoding="utf-8")).get("items") or []
    sent = json.loads(SENT.read_text(encoding="utf-8")) if SENT.exists() else {}
    new = [i for i in items if isinstance(i, dict) and i.get("id") and i.get("model") and str(i["id"]) not in sent]
    if new:
        arrow = {"up": "↑", "down": "↓"}
        body = "\n".join(f"{arrow.get(i.get('dir'), '·')} {str(i['model'])[:30]}：{str(i.get('reason') or '')[:90]}"
                         + (f"（{str(i['price'])[:40]}）" if i.get("price") else "") for i in new[:5])
        link = (hunter.page_url() or "").rstrip("/") + "/#market"
        title = f"🔥 国内相机热度：{len(new)} 条新消息"
        hunter.bark(title, body, print, link=link, group="行情")
        hunter.pushplus(title, body, print, link=link)
    now = int(time.time())
    sent.update({str(i["id"]): now for i in new})
    SENT.write_text(json.dumps({k: v for k, v in sent.items() if now - v < 120 * 86400}, ensure_ascii=False), encoding="utf-8")
    print(f"共 {len(items)} 条，新推送 {len(new)} 条")


if __name__ == "__main__":
    main()
