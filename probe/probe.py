import asyncio, json
from pathlib import Path
from mercapi import Mercapi
async def main():
    m = Mercapi()
    res = await m._client.send(m._product("2JRUzc9UodBv2wYx4XDF7R"))
    body = res.json()
    pd = body.get("productDetail") or {}
    out = {"status": res.status_code, "top_keys": list(body.keys()), "pd_keys": list(pd.keys()),
           "photos": pd.get("photos"), "thumbnail": body.get("thumbnail"),
           "img_like": {k: (v if not isinstance(v, str) else v[:200]) for k, v in pd.items() if any(w in k.lower() for w in ("photo", "image", "img", "thumb"))}}
    p = await m.product("2JRUzc9UodBv2wYx4XDF7R")
    out["mapped_photos"] = list(p.product_detail.photos or []) if p and p.product_detail else None
    Path("probe/out.json").write_text(json.dumps(out, ensure_ascii=False, indent=1)[:6000])
asyncio.run(main())
