"""临时：测试ヤフオク检索参数。"""
import json, re, urllib.parse, urllib.request
from pathlib import Path
OUT = Path(__file__).resolve().parent / "out"; OUT.mkdir(parents=True, exist_ok=True)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
def nd(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja"})
    try:
        s = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
        d = json.loads(re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', s, re.S).group(1))
        L = d["props"]["pageProps"]["initialState"]["search"]["items"]["listing"]
        return {"n": len(L.get("items", [])), "meta": {k: v for k, v in L.get("metadata", {}).items() if not isinstance(v, list)},
                "items": [[x["auctionId"], x["price"], x.get("buyNowPrice"), x.get("isFixedPrice"), x["endTime"], x["title"][:30]] for x in L.get("items", [])[:12]]}
    except Exception as e:  # noqa: BLE001
        return {"err": repr(e)}
q = urllib.parse.quote("ライカ IIIf")
B = "https://auctions.yahoo.co.jp"
tests = {
  "minmax": f"{B}/search/search?p={q}&va={q}&n=100&s1=new&o1=d&min=30000&max=55000",
  "aucminmax": f"{B}/search/search?p={q}&va={q}&n=100&s1=new&o1=d&aucminprice=30000&aucmaxprice=55000",
  "closed_end": f"{B}/closedsearch/closedsearch?p={q}&va={q}&n=100&s1=end&o1=d&min=15000",
  "fixed": f"{B}/search/search?p={q}&va={q}&n=50&s1=new&o1=d&fixed=1",
}
res = {k: nd(u) for k, u in tests.items()}
(OUT / "params.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
