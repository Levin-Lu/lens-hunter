#!/usr/bin/env python3
"""网页「检索目标」→「删除并同步到服务器」会新建一个预填好的 issue，这里读取其中的 DELETE: 行，
把这些检索目标从 config.yaml 里删掉，并立刻清理清单、重新生成网页（不联网检索）。
想恢复已删除的目标，需要重新把它加回 config.yaml。"""
import json
import os
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.yaml"
sys.path.insert(0, str(ROOT))
import hunter  # noqa: E402


def delete_targets(text, ids):
    """按文本删除 targets 里指定 id 的整段配置，保留其余内容和注释。"""
    lines = text.split("\n")
    out, skip = [], False
    for line in lines:
        m = re.match(r"^  - id:\s*([A-Za-z0-9_]+)\s*$", line)
        if m:
            skip = m.group(1) in ids
        elif skip and (re.match(r"^  #", line) or (line.strip() and not line.startswith("    "))):
            skip = False          # 遇到分组标题注释或下一段顶层内容，停止删除
        if not skip:
            out.append(line)
    new = "\n".join(out)
    new = re.sub(r"\n{3,}", "\n\n", new)
    # 校验：删完后仍是合法配置，且正好少了这些目标
    before = {t["id"] for t in yaml.safe_load(text)["targets"]}
    after = {t["id"] for t in yaml.safe_load(new)["targets"]}
    if after != before - set(ids):
        raise ValueError("删除结果校验失败，未改动配置")
    return new


def main():
    body = os.environ.get("ISSUE_BODY", "")
    m = re.search(r"^(?:DELETE|OFF):\s*(.*)$", body, re.M)
    if not m:
        print("没找到 DELETE: 行，忽略")
        return 1
    text = CONFIG.read_text(encoding="utf-8")
    cfg = yaml.safe_load(text)
    names = {t["id"]: t["name"] for t in cfg["targets"]}
    ids = sorted({x for x in re.findall(r"[a-z0-9_]+", m.group(1).lower()) if x in names})
    if len(ids) >= len(names):
        raise SystemExit("不能删除全部检索目标")
    if ids:
        CONFIG.write_text(delete_targets(text, ids), encoding="utf-8")
    # 旧的「关闭」记录不再需要
    if hunter.OFF_PATH.exists():
        hunter.OFF_PATH.write_text(json.dumps({"off": []}, ensure_ascii=False), encoding="utf-8")
    settings, targets = hunter.load_config()
    state = hunter.load_state()
    hunter.purge_by_rules(targets, state, print)
    hunter.save_state(state)
    hunter.render(settings, targets, state, set())
    msg = ("已删除 %d 个检索目标：%s" % (len(ids), "、".join(names[i] for i in ids))) if ids else "没有需要删除的目标"
    Path(os.environ.get("RESULT_FILE", "/tmp/result.txt")).write_text(msg, encoding="utf-8")
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
