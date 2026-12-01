"""배포 페이지에서 한 종목의 실적 데이터 덤프."""
import json
import re
import sys

import requests

T = (sys.argv[1] if len(sys.argv) > 1 else "DIS")
t = requests.get("https://daily-express-animsam09-star.pages.dev/us.html", timeout=60).text
D = json.loads(re.search(r'<script[^>]*id="data"[^>]*>(.*?)</script>', t, re.S).group(1))
print("updated", D.get("updated"))
for s in D.get("sectors", []):
    for h in s.get("holdings", []):
        if h["ticker"] == T:
            for k in ("quarters", "annuals", "prov_adj", "earn_dates", "earn", "note"):
                print(k, json.dumps(h.get(k), ensure_ascii=False)[:2500])
            break
print("earnings", [r for r in D.get("earnings", []) if r.get("ticker") == T])
