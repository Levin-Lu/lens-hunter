#!/usr/bin/env python3
"""网页「检索目标」面板提交的 issue 在这里处理（标题以「检索目标设置」开头）：
  · 删除：正文里有 DELETE: id1,id2 —— 把这些目标从 config.yaml 删掉
  · 新增：正文里有一段 JSON {"add": {...}} —— 按填写内容自动生成规则，追加到 config.yaml
处理完立刻清理清单、重新生成网页（不联网检索）。新增时会在 RESULT_FILE 旁写一个 .added 标记，
工作流看到后会马上启动一轮检索。"""
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.yaml"
sys.path.insert(0, str(ROOT))
import hunter  # noqa: E402

# 相机类通用：排除配件
ACC = ("バッテリー(?!付|つき)|充電器(?!付|つき)|チャージャー|ケースのみ|ソフトケース|ストラップ(?!付|つき)|説明書|取説|"
       "保護フィルム|液晶保護|互換|部品|パーツ|ジャンク|ジャケットケース|カメラケース|キャリングケース|ハードケース|革ケース|"
       "ハウジング|housing|専用|(?<![使費利信業実常愛自])用(?!品)|exterior|parts|化粧箱(?!付|つき)|箱のみ|データバック|"
       "ミニチュア|usb|メモリー(?!カード)|展示")
LENS_ACC = ("フード(?!付|つき)|キャップ(?!付|つき)|フィルター(?!付|つき)|ケース(?!付|つき)|(?<![使費利信業実常愛自])用(?!品)|"
            "専用|アダプター|マウントアダプタ|説明書|ミニチュア|展示")
# 网页上的「类型」→ 问题词组、成色上限、默认排除词
KINDS = {
    "leica": {"defects": ["common", "camera"], "max_condition": 3, "exclude": ACC + "|グリップ"},
    "film": {"defects": ["common", "lens", "film"], "max_condition": 4, "exclude": ACC},
    "digital": {"defects": ["common", "lens", "digital"], "max_condition": 4, "exclude": ACC},
    "lens": {"defects": ["common", "lens"], "max_condition": 4, "exclude": LENS_ACC},
    "acc": {"defects": ["common"], "max_condition": 4, "exclude": "説明書|ミニチュア|展示"},
}


# ---------------------------------------------------------------- 删除

def delete_targets(text, ids):
    """按文本删除 targets 里指定 id 的整段配置，保留其余内容和注释。"""
    out, skip = [], False
    for line in text.split("\n"):
        m = re.match(r"^  - id:\s*([A-Za-z0-9_]+)\s*$", line)
        if m:
            skip = m.group(1) in ids
        elif skip and (re.match(r"^  #", line) or (line.strip() and not line.startswith("    "))):
            skip = False
        if not skip:
            out.append(line)
    new = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    before = {t["id"] for t in yaml.safe_load(text)["targets"]}
    after = {t["id"] for t in yaml.safe_load(new)["targets"]}
    if after != before - set(ids):
        raise ValueError("删除结果校验失败，未改动配置")
    return new


# ---------------------------------------------------------------- 新增

def words(s, limit=12, maxlen=40):
    parts = re.split(r"[,，、;；\n]+", str(s or ""))
    out = []
    for p in parts:
        p = re.sub(r"\s+", " ", p).strip()
        if p and len(p) <= maxlen and p not in out:
            out.append(p)
    return out[:limit]


def kw_regex(kw):
    """把一个关键词变成标题匹配规则：忽略大小写/全半角、空格可有可无，英文数字前后不能紧贴别的字母数字。"""
    k = unicodedata.normalize("NFKC", kw).lower().strip()
    # 字母和数字交界处允许空格或连字符：typ112 也能匹配「Typ 112」「TYP-112」
    k = re.sub(r"(?<=[a-z])(?=[0-9])|(?<=[0-9])(?=[a-z])", " ", k)
    pieces = [re.escape(x) for x in k.split(" ") if x]
    body = r"\s*-?\s*".join(pieces)
    if re.match(r"[a-z0-9]", k):
        body = r"(?<![a-z0-9])" + body
    if re.search(r"[a-z0-9]$", k):
        body = body + r"(?![a-z0-9])"
    return body


def make_id(name, existing):
    base = re.sub(r"[^a-z0-9]+", "_", unicodedata.normalize("NFKC", name).lower()).strip("_")[:24] or "t"
    if not re.match(r"[a-z]", base):
        base = "t_" + base
    i, cid = 2, base
    while cid in existing:
        cid, i = f"{base}_{i}", i + 1
    return cid


def as_int(v, lo, hi):
    try:
        n = int(float(str(v).replace(",", "")))
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


def build_target(a, existing_ids):
    name = re.sub(r"\s+", " ", str(a.get("name") or "")).strip()[:40]
    if not name:
        raise ValueError("没有填型号名称")
    kws = words(a.get("match") or name)
    if not kws:
        raise ValueError("没有填标题关键词")
    queries = words(a.get("queries")) or [name]
    kind = KINDS.get(a.get("kind"), KINDS["film"])
    t = {"id": make_id(name, existing_ids), "name": name,
         "group": re.sub(r"\s+", " ", str(a.get("group") or "其他")).strip()[:12] or "其他",
         "queries": queries, "match": "|".join(kw_regex(k) for k in kws)}
    brand = words(a.get("brand"))
    if brand:
        t["require"] = "|".join(kw_regex(b) for b in brand)
    extra = [re.escape(unicodedata.normalize("NFKC", w).lower()) for w in words(a.get("exclude"))]
    t["exclude"] = "|".join([kind["exclude"]] + extra)
    t["defects"] = kind["defects"]
    t["max_condition"] = kind["max_condition"]
    budget = as_int(a.get("budget"), 1000, 10_000_000)
    pmin = as_int(a.get("price_min"), 0, 10_000_000)
    t["price_min"] = pmin if pmin is not None else (max(2000, int(budget * 0.3)) if budget else 3000)
    if budget:
        t["budget"] = budget
    for key in ("match", "require", "exclude"):
        if key in t:
            re.compile(t[key], re.I)          # 规则写坏了就在这里报错
    return t


def target_yaml(t):
    j = lambda v: json.dumps(v, ensure_ascii=False)    # JSON 字符串 / 列表本身就是合法的 YAML
    lines = [f"\n  # 网页新增（{time.strftime('%Y-%m-%d')}）", f"  - id: {t['id']}", f"    name: {j(t['name'])}",
             f"    group: {j(t['group'])}", f"    queries: {j(t['queries'])}", f"    match: {j(t['match'])}"]
    if "require" in t:
        lines.append(f"    require: {j(t['require'])}")
    lines += [f"    exclude: {j(t['exclude'])}", f"    defects: {j(t['defects'])}",
              f"    max_condition: {t['max_condition']}", f"    price_min: {t['price_min']}"]
    if "budget" in t:
        lines.append(f"    budget: {t['budget']}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 主流程

def main():
    body = os.environ.get("ISSUE_BODY", "")
    result = Path(os.environ.get("RESULT_FILE", "/tmp/result.txt"))
    text = CONFIG.read_text(encoding="utf-8")
    cfg = yaml.safe_load(text)
    names = {t["id"]: t["name"] for t in cfg["targets"]}
    msgs = []

    jm = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", body, re.S)
    if jm and json.loads(jm.group(1)).get("add"):
        t = build_target(json.loads(jm.group(1))["add"], set(names))
        new = text.rstrip("\n") + "\n" + target_yaml(t)
        chk = yaml.safe_load(new)
        got = next(x for x in chk["targets"] if x["id"] == t["id"])
        hunter.Target(got, chk.get("defects", {}))       # 能正常构建才保存
        CONFIG.write_text(new, encoding="utf-8")
        text = new
        Path(str(result) + ".added").write_text(t["id"], encoding="utf-8")
        msgs.append(f"已新增检索目标「{t['name']}」（分类：{t['group']}"
                    + (f"，预算 ¥{t['budget']:,}" if "budget" in t else "，按成交中位数判断") + "），已开始检索，约 30 分钟后出现在网页上")

    m = re.search(r"^(?:DELETE|OFF):\s*(.*)$", body, re.M)
    if m:
        ids = sorted({x for x in re.findall(r"[a-z0-9_]+", m.group(1).lower()) if x in names})
        if len(ids) >= len(names):
            raise SystemExit("不能删除全部检索目标")
        if ids:
            text = delete_targets(text, ids)
            CONFIG.write_text(text, encoding="utf-8")
            msgs.append("已删除 %d 个检索目标：%s" % (len(ids), "、".join(names[i] for i in ids)))

    if not msgs:
        result.write_text("没有找到要新增或删除的内容", encoding="utf-8")
        print("没有可处理的内容")
        return 0
    if hunter.OFF_PATH.exists():
        hunter.OFF_PATH.write_text(json.dumps({"off": []}, ensure_ascii=False), encoding="utf-8")
    settings, targets = hunter.load_config()
    state = hunter.load_state()
    hunter.purge_by_rules(targets, state, print)
    hunter.save_state(state)
    hunter.render(settings, targets, state, set())
    result.write_text("；".join(msgs), encoding="utf-8")
    print("；".join(msgs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
