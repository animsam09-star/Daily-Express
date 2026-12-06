"""배포 페이지 데이터 구조 점검 — 섹터별 종목 수, 주봉(ohlc_w) 유무."""
import datetime as dt
import json
import re
import sys

import requests

T = (sys.argv[1] if len(sys.argv) > 1 else "NVDA")
for page in ("us.html", "kr.html"):
    r = requests.get("https://daily-express-animsam09-star.pages.dev/" + page, timeout=60)
    t = r.text
    print("=====", page, r.status_code, "bytes", len(r.content), "last-modified", r.headers.get("last-modified"), "etag", r.headers.get("etag"))
    ms = re.findall(r'<script[^>]*id="data"[^>]*>(.*?)</script>', t, re.S)
    print("data blocks", len(ms), [len(m) for m in ms])
    D = json.loads(ms[0])
    print("updated", D.get("updated"), "built", D.get("built"))
    print("keys", {k: (type(v).__name__, len(v) if hasattr(v, "__len__") else v) for k, v in D.items() if k not in ("title",)})
    secs = D.get("sectors", [])
    print("nsec", len(secs))
    for s in secs:
        hs = s.get("holdings") or []
        print(" sec", s.get("symbol"), s.get("name"), "n", len(hs), "keys0", sorted(hs[0])[:40] if hs else None,
              "tickers", [h.get("ticker") for h in hs][:15])
    w = D.get("watch")
    print("watch type", type(w).__name__, json.dumps(w, ensure_ascii=False)[:1500])
    # 아무 데서나 ohlc_w 를 가진 dict 를 찾는다
    found = []

    def walk(o, path):
        if isinstance(o, dict):
            if "ohlc_w" in o or o.get("ticker") == T:
                found.append((path, o))
            for k, v in o.items():
                walk(v, path + "/" + str(k))
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, path + "[" + str(i) + "]")
    walk(D, "")
    print("dicts with ohlc_w or ticker==T:", len(found))
    for p, o in found[:6]:
        ow = o.get("ohlc_w") or []
        print("  ", p, o.get("ticker") or o.get("label") or o.get("name"), "ohlc", len(o.get("ohlc") or []), "ohlc_w", len(ow),
              "has_key", "ohlc_w" in o, ow[:1], ow[-2:])
        if ow:
            wd = {}
            for b in ow:
                d = dt.date.fromisoformat(b[0]).weekday()
                wd[d] = wd.get(d, 0) + 1
            print("     weekday counts (0=Mon,4=Fri)", wd)
    i = t.find("ohlc_w")
    print("raw 'ohlc_w' count", t.count('"ohlc_w"'), "first idx", i)
