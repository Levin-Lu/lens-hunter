#!/usr/bin/env python3
"""网页「检索目标」→「保存到服务器」会新建一个 issue，这里读取其中的 OFF: 行，
更新 data/targets_off.json，并立刻按新设置清理清单、重新生成网页（不联网检索）。"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import hunter  # noqa: E402


def main():
    body = os.environ.get("ISSUE_BODY", "")
    m = re.search(r"^OFF:\s*(.*)$", body, re.M)
    if not m:
        print("没找到 OFF: 行，忽略")
        return 1
    settings, all_targets = hunter.load_config()
    ids = {t.id for t in all_targets}
    want = [x for x in re.findall(r"[a-z0-9_]+", m.group(1).lower()) if x in ids]
    off = sorted(set(want))
    hunter.OFF_PATH.parent.mkdir(parents=True, exist_ok=True)
    hunter.OFF_PATH.write_text(json.dumps({"off": off}, ensure_ascii=False, indent=1), encoding="utf-8")
    state = hunter.load_state()
    targets = [t for t in all_targets if t.id not in set(off)]
    hunter.purge_by_rules(targets, state, print)
    hunter.save_state(state)
    hunter.render(settings, all_targets, state, set(off))
    names = [t.name for t in all_targets if t.id in set(off)]
    Path(os.environ.get("RESULT_FILE", "/tmp/result.txt")).write_text(
        ("已关闭 %d 个检索目标：%s" % (len(names), "、".join(names))) if names else "已恢复全部检索目标", encoding="utf-8")
    print(f"关闭 {len(off)} 个目标")
    return 0


if __name__ == "__main__":
    sys.exit(main())
