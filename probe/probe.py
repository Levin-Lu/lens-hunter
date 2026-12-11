"""临时：抓取ヤフオク页面结构，用于开发解析器。"""
import re
import urllib.parse
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent / "out"
OUT.mkdir(parents=True, exist_ok=True)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def get(url, name):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", "replace")
            info = f"{r.status} {r.geturl()}"
    except Exception as e:  # noqa: BLE001
        body, info = "", f"ERR {e}"
    (OUT / name).write_text(body, encoding="utf-8")
    print(name, info, len(body))
    return body


q = urllib.parse.quote("ライカ IIIf")
s = get(f"https://auctions.yahoo.co.jp/search/search?p={q}&va={q}&n=50&s1=new&o1=d", "search.html")
get(f"https://auctions.yahoo.co.jp/closedsearch/closedsearch?p={q}&va={q}&n=50", "closed.html")
ids = re.findall(r"/jp/auction/([a-z]?\d{6,})", s)
print("ids", ids[:5])
if ids:
    get(f"https://page.auctions.yahoo.co.jp/jp/auction/{ids[0]}", "item.html")
q2 = urllib.parse.quote("ライカ ファインダー")
get(f"https://auctions.yahoo.co.jp/search/search?p={q2}&va={q2}&n=50&s1=new&o1=d&price_type=bidorbuyprice", "search2.html")
for u, n in [("https://open.er-api.com/v6/latest/JPY", "fx.json")]:
    get(u, n)
