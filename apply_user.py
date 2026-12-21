#!/usr/bin/env python3
"""网页「同步到服务器」会新建一个预填好的 issue，正文里是一段 JSON：
{"hide": {"商品id": "原因"}, "unhide": [...], "star": [...], "unstar": [...]}
这里把它合并进 data/user.json（隐藏和收藏的服务器副本），再重新生成网页。"""
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import hunter  # noqa: E402

ID_RE = re.compile(r"^[A-Za-z0-9:_\-]{3,40}$")
REASONS = {"high", "broken", "wrong", "seen"}


def main():
    body = os.environ.get("ISSUE_BODY", "")
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", body, re.S) or re.search(r"(\{.*\})", body, re.S)
    if not m:
        print("没找到同步数据")
        return 1
    ops = json.loads(m.group(1))
    user = hunter.load_user()
    hidden, stars = user["hidden"], set(user["stars"])
    now = int(time.time())
    n = 0
    for iid, r in (ops.get("hide") or {}).items():
        if ID_RE.match(str(iid)):
            hidden[iid] = {"r": r if r in REASONS else "seen", "t": now}
            n += 1
    for iid in ops.get("unhide") or []:
        if hidden.pop(str(iid), None) is not None:
            n += 1
    for iid in ops.get("star") or []:
        if ID_RE.match(str(iid)):
            stars.add(str(iid))
            n += 1
    for iid in ops.get("unstar") or []:
        if str(iid) in stars:
            stars.discard(str(iid))
            n += 1
    cur = str(ops.get("currency") or "").upper()
    if cur in {"JPY", "USD", "TWD", "CNY", "HKD", "AUD"}:
        user.setdefault("settings", {})["currency"] = cur
        n += 1
    user["stars"] = sorted(stars)
    hunter.save_user(user)
    settings, all_targets = hunter.load_config()
    state = hunter.load_state()
    hunter.render(settings, all_targets, state, hunter.load_off())
    dc = user.get("settings", {}).get("currency")
    msg = f"已同步 {n} 项改动（服务器上现有隐藏 {len(hidden)} 件、收藏 {len(stars)} 件" + (f"，默认币种 {dc}" if dc else "") + "）"
    Path(os.environ.get("RESULT_FILE", "/tmp/result.txt")).write_text(msg, encoding="utf-8")
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
