"""전 종목 잠정 분기 점검 — 예전 규칙(발표일-마지막분기말 35~130일)이 만든 잠정 칸 중
분기가 끝나기 전에 발표된(=이미 표에 있는 분기의 중복) 것을 센다. 미국·한국."""
import datetime as dt
import json
import re

import requests


def nxt(last):
    d = dt.date.fromisoformat(last)
    m = d.month + 3
    y = d.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    import calendar
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


for page in ("us.html", "kr.html"):
    t = requests.get("https://daily-express-animsam09-star.pages.dev/" + page, timeout=60).text
    D = json.loads(re.search(r'<script[^>]*id="data"[^>]*>(.*?)</script>', t, re.S).group(1))
    earn = {}
    for r in D.get("earnings", []):
        if r.get("kind") == "done" and (r.get("rev") is not None or r.get("eps") is not None):
            earn.setdefault(r["ticker"], r)
    seen, bad, ok = set(), [], []
    for s in D.get("sectors", []):
        for h in s.get("holdings", []):
            tk = h["ticker"]
            if tk in seen:
                continue
            seen.add(tk)
            qs = h.get("quarters") or []
            pa = h.get("prov_adj")
            if pa and pa.get("end") and (not qs or pa["end"] > qs[-1]["date"]):
                continue                     # SEC 보도자료 경로 — 정확
            e = earn.get(tk)
            if not e or not qs:
                continue
            last = qs[-1]["date"]
            gap = (dt.date.fromisoformat(e["date"]) - dt.date.fromisoformat(last)).days
            if not (35 < gap < 130):
                continue
            nq = nxt(last)
            row = (tk, h.get("name", "")[:22], last, str(nq), e["date"], e.get("rev"), qs[-1].get("revenue"))
            if (dt.date.fromisoformat(e["date"]) - nq).days < -5:
                bad.append(row)
            else:
                ok.append(row)
    print(f"== {page} 종목 {len(seen)} · 예전 규칙 잠정 칸 {len(bad) + len(ok)}건 — 잘못(중복) {len(bad)} / 정상 {len(ok)}")
    for r in bad:
        print("  잘못", r)
    for r in ok:
        print("  정상", r)
