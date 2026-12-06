"""배포 페이지에서 한 종목의 실적 데이터 덤프."""
import json
import re
import sys

import requests

T = (sys.argv[1] if len(sys.argv) > 1 else "NVDA")
t = requests.get("https://daily-express-animsam09-star.pages.dev/us.html", timeout=60).text
D = json.loads(re.search(r'<script[^>]*id="data"[^>]*>(.*?)</script>', t, re.S).group(1))
print("updated", D.get("updated"))
for s in D.get("sectors", []):
    for h in s.get("holdings", []):
        if h["ticker"] == T:
            for k in ("chg_pct", "price", "returns", "quarters", "prov_adj", "earn", "note", "note_url", "pick", "why"):
                print(k, json.dumps(h.get(k), ensure_ascii=False)[:2500])
            break
print("earnings", [r for r in D.get("earnings", []) if r.get("ticker") == T])

for s in D.get("sectors", []):
    for h in s.get("holdings", []):
        if h["ticker"] == T:
            o = h.get("ohlc") or []
            w = h.get("ohlc_w") or []
            print("weekly", len(w), w[:1], w[-2:])
            print("ohlc_tail", [(r[0], round(r[4], 2), int(r[5]) if len(r) > 5 and r[5] else 0) for r in o[-15:]])
            break
secs = D.get("sectors", [])
print("nsec", len(secs), "keys", list(D)[:20])
if secs:
    h0 = (secs[0].get("holdings") or [{}])[0]
    print("first", secs[0].get("name"), h0.get("ticker"), "ohlc_w" in h0, len(h0.get("ohlc_w") or []), len(h0.get("ohlc") or []))
