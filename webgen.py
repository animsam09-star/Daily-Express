"""텔레그램으로 보내는 브리핑을 웹 대시보드 HTML 로도 만든다.

Cloudflare Pages 에 올릴 정적 파일을 생성한다 — 서버가 없으므로 데이터는
JSON 으로 페이지에 심고, 차트는 브라우저에서 Chart.js 로 그린다.
매트플롯립 이미지와 달리 **호버 툴팁으로 수치를 읽을 수 있고**, 종목 행을
클릭하면 지수 차트와 같은 형식의 상세 차트(2년 추이 + 이동평균 + 기간
수익률)가 모달로 뜬다.

파일 구성 (site/):
  index.html   us / kr 로 가는 랜딩
  us.html      미국 마켓 브리핑 (build_us)
  kr.html      한국증시 마감 브리핑 (build_kr)

어느 시장 페이지도 같은 템플릿을 쓴다. 시장별 차이는 DATA JSON 안에 있다.
생성 실패는 발송을 막지 않는다(호출부에서 try/except).
"""
from __future__ import annotations

import datetime as dt
import json
import os

# 종목명 축약은 텔레그램 캡션과 같은 규칙을 쓴다 — 'Palantir Technologies Inc.
# Class A Common Stock' 같은 원문을 그대로 두면 표에서 이름이 수치를 밀어낸다.
import sources
from render import _short_name

# 최근 6개월은 일별, 그 이전은 주별로 다운샘플해 페이지 크기를 줄인다.
# 종목 55개 × 500포인트를 그대로 실으면 페이지가 1MB 를 넘는다.
DAILY_KEEP_DAYS = 182
# 종목 캔들은 2년치를 싣는다(모달에서 1M~2Y 로 잘라 본다). 늘어난 만큼은
# 종목의 종가 시계열을 빼서 상쇄했다 — 캔들이 있으면 쓰이지 않는 데이터다.
CANDLE_DAYS = 730


def _ds(series):
    """[(date, value)] -> [[iso, value]]. 오래된 구간은 주별(금요일 근사)."""
    if not series:
        return []
    cut = series[-1][0] - dt.timedelta(days=DAILY_KEEP_DAYS)
    out, last_week = [], None
    for d, v in series:
        if v is None:
            continue
        if d >= cut:
            out.append([d.isoformat(), round(float(v), 4)])
        else:
            wk = d.isocalendar()[:2]
            if wk != last_week:
                out.append([d.isoformat(), round(float(v), 4)])
                last_week = wk
    return out


def _ds_ohlc(ohlc, days=CANDLE_DAYS):
    """[(date, open, high, low, close)] -> [[iso, o, h, l, c]]. 캔들차트용.

    2년치를 전부 일봉으로 싣는다. 오래된 구간을 주봉으로 묶으면 용량은
    절반이 되지만, 브라우저에서 이동평균과 일목균형표를 '봉 단위'로 계산하기
    때문에 그 구간의 20일선이 20주선이 되고 구름대도 어긋난다. 지표가 틀리는
    것보다 용량이 낫다 — 11섹터×12종목이면 원본 3MB 남짓이지만 전송은
    압축되므로 실제로는 수백 KB다.
    가격은 소수 2자리면 충분하다 — 자릿수도 용량이다.
    """
    if not ohlc:
        return []
    # days=None 이면 자르지 않는다 — 월봉은 10년치 120봉이 통째로 필요하다.
    cut = ohlc[-1][0] - dt.timedelta(days=days) if days else None
    # 6번째 칸은 거래량. 주식은 야후가 주고, 지수·환율은 안 줘서 0 이 된다.
    # 정수로 반올림한다 — 소수점은 의미도 없고 용량만 먹는다.
    # 금리(4.874%)는 셋째 자리까지 둔다 — 둘째에서 자르면 0.1bp 단위 움직임이 사라진다
    nd = 3 if ohlc[-1][4] < 50 else 2
    return [[r[0].isoformat(), round(r[1], nd), round(r[2], nd), round(r[3], nd),
             round(r[4], nd), int(r[5]) if len(r) > 5 else 0]
            for r in ohlc if cut is None or r[0] >= cut]


def _ds_full(series):
    """다운샘플 없이 [[iso, value]]. 지표(이동평균·일목)는 봉 단위로 계산하므로
    간격이 일정해야 한다 — 섹터 차트는 텔레그램과 같은 일간 데이터를 쓴다."""
    return [[d.isoformat(), round(float(v), 4)] for d, v in (series or [])
            if v is not None]


def _ds_hlc(ohlc):
    """일목 구름대용 [[iso, high, low, close]]. 4튜플·5튜플 모두 받는다."""
    out = []
    for row in ohlc or []:
        d = row[0]
        h, l, c = (row[2], row[3], row[4]) if len(row) == 5 else (row[1], row[2], row[3])
        out.append([d.isoformat(), round(float(h), 4), round(float(l), 4),
                    round(float(c), 4)])
    return out


def _returns(r):
    r = r or {}
    return {k: (round(r[k], 2) if r.get(k) is not None else None)
            for k in ("m1", "m3", "m6", "m12")}


def _cap_krw(v):
    """시가총액 숫자 그대로 넘기고 표기는 JS 가 한다. None 은 0."""
    return float(v) if v else 0


def _holding(h, notes):
    n = (notes or {}).get(h["ticker"]) or {}
    return {
        "ticker": h["ticker"],
        "name": _short_name(h.get("name") or h["ticker"]),
        "price": h.get("price"),
        "market_cap": _cap_krw(h.get("market_cap")),
        "chg_pct": (round(h["chg_pct"], 2) if h.get("chg_pct") is not None else None),
        "returns": _returns(h.get("returns")),
        # 종가 시계열은 싣지 않는다 — 종목 상세는 캔들(ohlc)로 그리므로
        # 쓰이지 않는데 용량만 차지했다.
        "ohlc": _ds_ohlc(h.get("ohlc") or []),
        # 월봉은 야후에서 이미 월 단위로 받아온 10년치다. 주봉은 브라우저가
        # 위 일봉을 묶어 만들므로 따로 싣지 않는다.
        "ohlc_m": _ds_ohlc(h.get("ohlc_m") or [], days=None),
        # 주봉은 야후에서 3년 반치를 따로 받는다 — 일봉 2년을 묶으면 앞쪽 1년 반에
        # 일목 구름이 안 그려진다(52주 계산 + 26주 선행). 비면 브라우저가 일봉을 묶는다.
        "ohlc_w": _ds_ohlc(h.get("ohlc_w") or [], days=None),
        "note": n.get("note") or "",
        "note_url": n.get("url") or "",
        # 기사에서 읽은 컨센서스 상회·하회 판정(실적 발표 카드가 쓴다)
        "earn": n.get("earn") or "",
        "earn_url": n.get("earn_url") or "",
        # 시총 상위가 아니라 최근 흐름으로 뽑힌 자리인지("momentum"/"watch").
        # 표시가 없으면 시총 순서가 어긋난 것처럼 보인다.
        "pick": h.get("pick") or "",
        # 스크리닝(추세·반등·초동)과 주도주에 왜 걸렸나 — 조건별 실제 값과 문턱
        "why": (sources.pick_why(h.get("pick"), h.get("returns"), h.get("ohlc"))
                if h.get("pick") in ("trend", "rebound", "early", "momentum")
                else ""),
        # 손으로 고정한 종목인가. pick 과 따로 두는 이유는, 고정 종목이 시총
        # 상위에도 들면 pick 이 안 붙어(이미 표에 있으니 관심 후보에서 빠진다)
        # 표시도 없고 관심종목 카드에도 안 뜨기 때문이다 — 팔란티어가 그랬다.
        "pin": bool(h.get("pick") == "watch" or h["ticker"] in sources.WATCHLIST),
        # 종목을 눌렀을 때 보여줄 기업 개요와 분기·연간 실적
        "exchange": h.get("exchange") or "",
        # 원문(summary_raw)은 싣지 않는다 — 화면이 안 쓰는데 종목마다
        # 2천 자씩이라 페이지가 통째로 무거워진다.
        "profile": {k: v for k, v in (h.get("profile") or {}).items()
                    if k != "summary_raw"},
        "quarters": [{k: (round(v, 4) if isinstance(v, float) else v)
                      for k, v in q.items()} for q in (h.get("quarters") or [])],
        "annuals": [{k: (round(v, 4) if isinstance(v, float) else v)
                     for k, v in q.items()} for q in (h.get("annuals") or [])],
        # 야후 표에 아직 없는 최근 분기의 발표문 숫자(조정·GAAP 둘 다)
        "prov_adj": h.get("prov_adj"),
        # 차트에 찍는 과거 실적 발표일(SEC 실적 8-K 접수일)과 그 분기 EPS
        "earn_dates": h.get("earn_dates") or [],
    }


def _summary_item(label, value, chg, unit="", chg_unit="", series=None, fmt="num",
                  ohlc=None, sym="", ohlc_m=None):
    # ohlc 를 주면 카드를 눌렀을 때 라인 대신 일봉 캔들 + 일목균형표 구름대가
    # 뜬다. 지수·환율에는 있고 금리(재무부 CMT·네이버)에는 없다.
    # sym 은 한 시간마다 도는 시세 갱신이 이 카드를 찾는 열쇠다. 금리처럼
    # 야후에 없는 값은 비워 둔다 — 갱신에서 그냥 빠진다.
    return {"label": label, "value": value, "chg": chg, "unit": unit,
            "chg_unit": chg_unit, "series": _ds(series or []), "fmt": fmt,
            "ohlc": _ds_ohlc(ohlc or []),
            "ohlc_m": _ds_ohlc(ohlc_m or [], days=None), "sym": sym}


# 고정 목록 → 초동 → 추세 → 반등 순. 갈래마다 고른 기준이 아예 달라
# 한 덩어리로 섞으면 읽을 수 없다. 초동을 추세보다 위에 두는 이유는 그게
# 이 카드에서 가장 이른 신호라서다 — 추세는 이미 오른 것이고, 먼저 읽혀야
# 하는 쪽은 아직 안 간 쪽이다.
_WATCH_ORDER = {"watch": 0, "early": 1, "trend": 2, "rebound": 3}


EARN_UPCOMING = 15       # 카드에 싣는 '발표 예정' 줄 수


def _fill_from_release(r, h):
    """캘린더(Finnhub)가 아직 발표치를 못 받은 줄을 SEC 실적 보도자료로 채운다.

    장 마감 직후 발표는 보도자료가 SEC 에 몇 분 만에 올라오는데 캘린더의
    실제치는 몇 시간 늦다. 그 사이 카드는 '발표 예정' 에 머물러 결과가 다음
    날에야 보였다. nongaap 이 읽어 둔 최근 보도자료(prov_adj — 재무 데이터에
    아직 없는 분기)가 이 발표의 분기면(분기말이 발표일 10~100일 전) 매출과
    조정 EPS 를 넣고 '발표' 로 올린다. EPS 는 컨센서스와 같은 조정 기준이다.
    """
    pa = h.get("prov_adj") or {}
    if not pa.get("end") or (r.get("rev") is not None and r.get("eps") is not None):
        return r
    try:
        gap = (dt.date.fromisoformat(r["date"]) - dt.date.fromisoformat(pa["end"])).days
    except (KeyError, TypeError, ValueError):
        return r
    if not 10 <= gap <= 100:
        return r
    out = dict(r)
    if out.get("rev") is None and pa.get("revenue") is not None:
        out["rev"] = pa["revenue"]
    if out.get("eps") is None and pa.get("eps_adj") is not None:
        out["eps"] = pa["eps_adj"]
    if out.get("rev") is not None or out.get("eps") is not None:
        out["kind"] = "done"
        out["src"] = "sec"
    return out


def _earn_list(earnings, sectors):
    """실적 발표·컨콜 카드용 목록. 캘린더 행에 종목명·거래소를 붙인다.

    캘린더는 티커만 주는데 화면에는 한글 종목명이 있어야 하고, 어닝콜 전문
    링크(Motley Fool)는 거래소가 있어야 주소가 만들어진다 — 둘 다 이미
    섹터 보유종목에 실려 있으므로 거기서 찾아 붙인다.
    """
    e = earnings or {}
    rows = [dict(r, kind="done") for r in (e.get("done") or [])] \
         + [dict(r, kind="upcoming") for r in (e.get("upcoming") or [])]
    if not rows:
        return []
    meta = {}
    for sec in sectors or []:
        for h in sec.get("holdings") or []:
            meta.setdefault(h["ticker"], h)
    out = []
    for r in rows:
        h = meta.get(r["ticker"])
        if not h:                        # 들고 있지 않은 종목은 싣지 않는다
            continue
        r = _fill_from_release(r, h)
        out.append({**r, "name": h.get("name") or r["ticker"],
                    "exchange": h.get("exchange") or "",
                    "chg_pct": h.get("chg_pct"), "pick": h.get("pick") or ""})
    # 나온 것 먼저(최근 발표가 맨 위), 그다음 예정(가까운 날이 위).
    def key(r):
        try:
            o = dt.date.fromisoformat(r.get("date") or "").toordinal()
        except ValueError:
            o = 0
        return (r["kind"] != "done", -o if r["kind"] == "done" else o)

    out.sort(key=key)
    # 발표분은 다 싣고(지난 3주), 예정은 가까운 것만. 실적 시즌에는 예정이
    # 60건씩 쌓이는데 그건 카드가 아니라 명부가 된다.
    done = [r for r in out if r["kind"] == "done"]
    up = [r for r in out if r["kind"] != "done"][:EARN_UPCOMING]
    return done + up


def _watch_list(sectors):
    """관심종목 카드용 목록. 미국·국내가 같은 카드를 쓴다.

    종목 데이터를 복사하지 않고 어느 섹터에 있는지만 적어 둔다 — 브라우저가
    D.sectors 에서 찾아 쓴다(페이지 용량 유지). 국내는 초동만 들어온다.
    """
    out = []
    for sec in sectors:
        for h in sec["holdings"]:
            kind = h.get("pick") if h.get("pick") in _WATCH_ORDER else (
                "watch" if h.get("pin") else None)
            if kind:
                out.append({"ticker": h["ticker"], "symbol": sec["symbol"],
                            "sector": sec["name"], "kind": kind,
                            "cap": h.get("market_cap") or 0})
    out.sort(key=lambda w: (_WATCH_ORDER.get(w["kind"], 9), -w["cap"]))
    return out


def build_us(data, path):
    idx = data.get("indices") or {}
    now = data.get("ust_now") or {}
    hist = data.get("ust_hist") or {}
    fx = data.get("fx") or {}
    dom = data.get("domestic") or {}
    notes = data.get("notes") or {}
    sector_notes = data.get("sector_notes") or {}
    holdings = data.get("holdings") or {}

    summary = []
    for sym, name in (("^DJI", "Dow"), ("^GSPC", "S&P500"), ("^IXIC", "Nasdaq")):
        d = idx.get(name)
        if d:
            summary.append(_summary_item(name, round(d["last"], 2),
                                         round(d["chg_pct"], 2), "", "%",
                                         d.get("series"), ohlc=d.get("ohlc"), ohlc_m=d.get("ohlc_m"),
                                         sym=sym))
    px = data.get("kr_proxy") or {}
    if px.get("last") is not None:
        # 코스피 야간선물 무료 시세 부재 — EWY(미국장 한국 ETF)가 야간 프록시
        summary.append(_summary_item("코스피 야간 프록시 EWY", round(px["last"], 2),
                                     round(px["chg_pct"], 2), "달러", "%",
                                     px.get("series"), ohlc=px.get("ohlc"), ohlc_m=px.get("ohlc_m"),
                                     sym="EWY"))
    for sym, label in (("US2Y", "미국채 2년"), ("US10Y", "미국채 10년"),
                       ("US30Y", "미국채 30년")):
        q = now.get(sym)
        if q:
            uo = (data.get("ust_ohlc") or {}).get(sym) or {}
            summary.append(_summary_item(label, round(q["yield"], 3),
                                         round(q["chg_bp"], 1), "%", "bp",
                                         hist.get(sym), ohlc=uo.get("ohlc"),
                                         ohlc_m=uo.get("ohlc_m")))
    if fx.get("last") is not None:
        summary.append(_summary_item("원/달러", round(fx["last"], 1),
                                     round(fx.get("chg", 0), 1), "원", "원",
                                     fx.get("series"), ohlc=fx.get("ohlc"), ohlc_m=fx.get("ohlc_m"),
                                     sym="KRW=X"))
    # 유가는 달러 소수 2자리. 지수와 같은 캔들·월봉 경로를 그대로 탄다.
    for name, d in (data.get("oil") or {}).items():
        if d.get("last") is None:
            continue
        summary.append(_summary_item(name, round(d["last"], 2),
                                     round(d["chg_pct"], 2), "달러", "%",
                                     d.get("series"), ohlc=d.get("ohlc"),
                                     ohlc_m=d.get("ohlc_m"), sym=d.get("symbol", "")))
    corp, spread = dom.get("corp_aa3y") or {}, dom.get("spread") or {}
    if corp.get("last") is not None:
        summary.append(_summary_item("회사채 AA- 3년", round(corp["last"], 2),
                                     round(corp.get("chg", 0), 0), "%", "bp",
                                     corp.get("series")))
    if spread.get("last") is not None:
        summary.append(_summary_item("AA- 3년 Spread", round(spread["last"], 1),
                                     round(spread.get("chg", 0), 0), "bp", "bp",
                                     spread.get("series")))

    sectors = []
    for s in data.get("sectors") or []:
        sectors.append({
            "symbol": s["symbol"], "name": s["name"],
            "chg_pct": round(s["chg_pct"], 2),
            "returns": _returns(s.get("returns")),
            # 텔레그램 섹터 차트와 같은 재료 — 일간 종가 + 고저종(구름대용)
            "series": _ds_full(s.get("series")),
            "hlc": _ds_hlc(s.get("ohlc")),
            "note": sector_notes.get(s["symbol"]) or "",
            "holdings": [_holding(h, notes) for h in holdings.get(s["symbol"]) or []],
        })

    watch = _watch_list(sectors)
    earn = _earn_list(data.get("earnings"), sectors)

    bench = idx.get("S&P500") or {}
    payload = {
        "market": "us",
        "watch": watch,
        "bench": {"label": "S&P500", "series": _ds_full(bench.get("series"))},
        "title": "미국 마켓 브리핑",
        "updated": dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
                     .strftime("%Y.%m.%d %H:%M KST"),
        # 시세 갱신이 이 시각보다 오래됐으면 적용하지 않는다(아래 built 비교).
        "built": dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
                   .isoformat(timespec="seconds"),
        "currency": "$",
        "earnings": earn,
        # 어닝콜 요약. 주도주·관심종목만 들어 있다(concall.build 가 추린다).
        "calls": data.get("calls") or {},
        "summary": summary,
        "sectors": sectors,
        "flows": None,
        "other": {"href": "kr.html", "label": "한국증시 마감 →"},
    }
    _write(path, payload)
    return path


def build_kr(data, path):
    idx = data.get("indices") or {}
    fx = data.get("fx") or {}
    dom = data.get("domestic") or {}
    notes = data.get("notes") or {}
    sector_notes = data.get("sector_notes") or {}
    holdings = data.get("holdings") or {}
    flows = data.get("flows") or {}

    summary = []
    for sym, name in (("^KS11", "코스피"), ("^KQ11", "코스닥")):
        d = idx.get(name)
        if d:
            summary.append(_summary_item(name, round(d["last"], 2),
                                         round(d["chg_pct"], 2), "", "%",
                                         d.get("series"), ohlc=d.get("ohlc"), ohlc_m=d.get("ohlc_m"),
                                         sym=sym))
    if fx.get("last") is not None:
        summary.append(_summary_item("원/달러", round(fx["last"], 1),
                                     round(fx.get("chg", 0), 1), "원", "원",
                                     fx.get("series"), ohlc=fx.get("ohlc"), ohlc_m=fx.get("ohlc_m"),
                                     sym="KRW=X"))
    for key, label in (("govt_3y", "국고채 3년"), ("govt_10y", "국고채 10년"),
                       ("cd_91", "CD 91일"), ("corp_aa3y", "회사채 AA- 3년"),
                       ("spread", "AA- 3년 Spread")):
        d = dom.get(key) or {}
        if d.get("last") is not None:
            unit = "bp" if key == "spread" else "%"
            summary.append(_summary_item(label, round(d["last"], 2),
                                         round(d.get("chg", 0), 0), unit, "bp",
                                         d.get("series")))

    sectors = []
    for s in data.get("sectors") or []:
        sectors.append({
            "symbol": s["symbol"], "name": s["name"],
            "chg_pct": round(s["chg_pct"], 2),
            "returns": _returns(s.get("returns")),
            # 한국 섹터 시계열은 main_kr 이 sector_series 로 만들어 넣는다.
            # 텔레그램 차트와 같게 일간 그대로 싣는다(이동평균이 봉 단위라
            # 주별로 줄이면 20일선이 20주선이 된다). 한국 섹터 지수는 계산값이라
            # 고저종이 없어 구름대는 못 그린다 — 텔레그램도 마찬가지다.
            "series": _ds_full(s.get("web_series")),
            "hlc": [],
            # 섹터 등락률은 테마 전체(20종목) 시총가중이라 화면에 보이는 10종목
            # 으로는 못 되살린다. 한 시간마다 도는 시세 갱신이 다시 계산할 수
            # 있도록 [종목코드, 가중치] 만 따로 싣는다(화면에는 쓰지 않는다).
            "index": [[m["ticker"], round(m.get("weight") or 0, 6)]
                      for m in (s.get("members") or []) if m.get("ticker")],
            "note": sector_notes.get(s["symbol"]) or "",
            "holdings": [_holding(h, notes) for h in holdings.get(s["symbol"]) or []],
        })

    flow_out = None
    if flows:
        flow_out = {}
        for mkt, f in flows.items():
            flow_out[mkt] = {
                "today": f.get("today"),
                "windows": {k: (v.get("외국인") if v else None)
                            for k, v in (f.get("windows") or {}).items()},
                "foreign_cum": _ds(f.get("foreign_cum") or []),
            }

    bench = idx.get("코스피") or {}
    payload = {
        "market": "kr",
        "bench": {"label": "코스피", "series": _ds_full(bench.get("series"))},
        "title": "한국증시 마감 브리핑",
        "updated": dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
                     .strftime("%Y.%m.%d %H:%M KST"),
        # 시세 갱신이 이 시각보다 오래됐으면 적용하지 않는다(아래 built 비교).
        "built": dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
                   .isoformat(timespec="seconds"),
        "currency": "₩",
        "watch": _watch_list(sectors),
        "summary": summary,
        "sectors": sectors,
        "flows": flow_out,
        "other": {"href": "us.html", "label": "미국 마켓 브리핑 →"},
    }
    _write(path, payload)
    return path


def write_index(outdir):
    """us/kr 로 가는 랜딩. 각 실행이 매번 다시 써도 무해하다."""
    html = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>마켓 브리핑</title><style>
body{font-family:system-ui,'Malgun Gothic',sans-serif;background:#f6f7f9;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
a{display:block;padding:28px 44px;margin:12px;border-radius:14px;background:#fff;
box-shadow:0 1px 4px rgba(0,0,0,.08);text-decoration:none;color:#1a1a1a;
font-size:20px;font-weight:700}a:hover{box-shadow:0 3px 10px rgba(0,0,0,.14)}
</style></head><body>
<a href="us.html">🇺🇸 미국 마켓 브리핑</a>
<a href="kr.html">🇰🇷 한국증시 마감 브리핑</a>
</body></html>"""
    os.makedirs(outdir, exist_ok=True)
    p = os.path.join(outdir, "index.html")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(html)
    return p


def _chartjs():
    """저장소에 동봉한 Chart.js(+줌 플러그인)를 인라인한다.

    CDN 을 쓰면 사내 프록시·차단 환경에서 페이지 전체가 죽는다(Chart is not
    defined). 동봉본이 없을 때만 CDN 태그로 폴백한다.
    """
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
    core = os.path.join(base, "chart.umd.min.js")
    if not os.path.exists(core):
        return ('<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/'
                'dist/chart.umd.min.js"></script>')
    out = []
    for name in ("chart.umd.min.js", "chartjs-plugin-zoom.min.js"):
        p = os.path.join(base, name)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as fh:
                out.append("<script>" + fh.read() + "</script>")
    return "\n".join(out)


class UnhealthyPage(RuntimeError):
    """페이지 데이터가 비정상이라 배포하면 안 된다."""


def health_problems(payload) -> list[str]:
    """배포 전 안전장치 — 섹터 표가 통째로 비었으면 배포하지 않는다.

    실측(12/7): 주봉 코드 버그로 종목 수집이 예외로 죽었는데 실행은 '성공'으로
    끝나 미국 섹터 종목 0개, 한국 섹터 없음인 페이지가 그대로 배포됐다.
    문턱은 느슨하게 — 일부 섹터가 비는 것(데이터 지연)은 정상 범위로 둔다."""
    secs = payload.get("sectors") or []
    if not secs:
        return ["섹터가 하나도 없다"]
    filled = sum(1 for s in secs if s.get("holdings"))
    total = sum(len(s.get("holdings") or []) for s in secs)
    out = []
    if total == 0:
        out.append(f"섹터 {len(secs)}개 모두 종목 0개")
    elif filled < len(secs) * 0.5:
        out.append(f"종목이 있는 섹터가 {filled}/{len(secs)}개뿐")
    return out


def _write(path, payload):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # 비정상이면 페이지를 쓰지 않고 표시 파일만 남긴다 — 워크플로가 이걸 보고
    # 배포를 건너뛰므로 사이트에는 직전의 정상 페이지가 그대로 남는다.
    probs = health_problems(payload)
    if probs:
        marker = os.path.join(os.path.dirname(path) or ".",
                              ".unhealthy-" + os.path.basename(path))
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("; ".join(probs))
        print(f"::error::[대시보드] {os.path.basename(path)} 데이터 이상 — 배포 중단: " + "; ".join(probs))
        raise UnhealthyPage("; ".join(probs))
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # </script> 가 데이터에 들어 있으면 태그가 닫혀버린다
    blob = blob.replace("</", "<\\/")
    html = _TEMPLATE.replace("__CHARTJS__", _chartjs()).replace("__DATA__", blob)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)


# ---------------------------------------------------------------- 템플릿
_TEMPLATE = r"""<!doctype html>
<html lang="ko"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>마켓 브리핑</title>
__CHARTJS__
<style>
/* 검증된 기본 팔레트(dataviz) 기반. 상승/하락은 국내 관행(빨강/파랑)을
   diverging pair 로 쓴다 — 마크용과 텍스트용 단계를 나눠 대비를 확보. */
:root{
  --up:#e34948;--down:#2a78d6;          /* 마크(막대·점) */
  --up-t:#d03b3b;--down-t:#1c5cab;      /* 텍스트(등락 표기) */
  --plane:#f9f9f7;--surface:#fcfcfb;
  --ink:#0b0b0b;--ink2:#52514e;--muted:#898781;
  --grid:#e1e0d9;--hairline:rgba(11,11,11,.10)}
*{box-sizing:border-box}
body{margin:0;background:var(--plane);color:var(--ink);font-size:14px;line-height:1.45;
  font-family:system-ui,-apple-system,'Segoe UI','Malgun Gothic','Apple SD Gothic Neo',sans-serif}
.wrap{max-width:1100px;margin:0 auto;padding:0 20px 72px}
.topbar{position:sticky;top:0;z-index:20;background:rgba(249,249,247,.92);
  backdrop-filter:blur(6px);border-bottom:1px solid var(--hairline)}
.topbar-in{max-width:1100px;margin:0 auto;padding:13px 20px;
  display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.topbar h1{font-size:16.5px;margin:0;letter-spacing:-.01em}
.topbar .upd{color:var(--muted);font-size:12px}
.topbar a{margin-left:auto;font-size:12.5px;color:var(--ink2);text-decoration:none;
  padding:4px 12px;border:1px solid var(--hairline);border-radius:999px;
  background:var(--surface);transition:border-color .15s}
.topbar a:hover{border-color:rgba(11,11,11,.3)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));
  gap:10px;margin-top:20px}
.card{background:var(--surface);border:1px solid var(--hairline);border-radius:10px;
  padding:12px 14px 10px;cursor:pointer;transition:border-color .15s}
.card:hover{border-color:rgba(11,11,11,.3)}
.card .lb{font-size:12px;color:var(--ink2)}
.card .v{font-size:19px;font-weight:750;margin-top:3px;letter-spacing:-.01em}
.card .c{font-size:12.5px;font-weight:650;margin-top:1px}
.card svg{display:block;width:100%;height:30px;margin-top:8px}
.up{color:var(--up-t)}.down{color:var(--down-t)}
h2{font-size:12.5px;font-weight:700;color:var(--ink2);letter-spacing:.04em;
   margin:34px 0 10px}
h2 .hint{font-weight:400;color:var(--muted);letter-spacing:0}
.panel{background:var(--surface);border:1px solid var(--hairline);
  border-radius:12px;padding:16px}
/* 섹터 카드는 메모 유무·종목 수에 따라 높이가 제각각이었다.
   모든 행을 가장 큰 카드에 맞춰 통일하고, 카드 안에서는 표가 남는 높이를 먹는다. */
.secgrid{display:grid;grid-template-columns:1fr;gap:12px;grid-auto-rows:1fr}
/* min-width:0 이 없으면 그리드 자식이 내용 폭만큼 벌어져 열을 밀어내고,
   페이지 전체에 가로 스크롤이 생겨 화면이 오른쪽으로 치우쳐 보인다. */
.secgrid>.panel{display:flex;flex-direction:column;min-width:0}
.secgrid>.panel>*{min-width:0}
/* 표가 좁은 화면에서 넘치면 표 안에서만 스크롤한다(본문은 절대 안 밀린다) */
.tablewrap{overflow-x:auto}
/* 섹터 코멘트는 길이가 제각각이다. 예전에는 두 줄로 잘라 아래 표의 시작
   높이를 맞췄는데, 그러면 코멘트 뒷부분이 통째로 안 보였다(툴팁을 띄워야
   읽을 수 있었다). 읽히는 쪽이 중요하므로 자르지 않고 늘린다.
   카드 높이는 .secgrid 의 grid-auto-rows:1fr 이 행 단위로 맞춰 주므로
   통일은 그대로 유지된다. min-height 는 코멘트가 없는 카드도 같은 자리를
   비워 두게 한다. */
.secnote{min-height:56px}
/* 거래량은 캔들 위에 겹치지 않고 아래에 붙는 별도 차트다 — 겹쳐 그리면
   가격 축과 뒤섞여 캔들이 안 보인다. 높이는 가격 차트의 1/3 이면 충분하다. */
.chartbox.vol{height:120px;margin-top:-4px}
.secnote.empty{background:transparent}
.sechead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.sechead b{font-size:14.5px}
.sechead .spans{color:var(--muted);font-size:11.5px;font-variant-numeric:tabular-nums}
.secnote{font-size:13px;color:var(--ink2);background:#f4f3ef;border-radius:8px;
         padding:8px 11px;margin:9px 0 2px}
table{width:100%;border-collapse:collapse;margin-top:8px;font-size:13px}
th{color:var(--muted);font-weight:600;text-align:right;padding:6px 8px;
   font-size:11.5px;border-bottom:1px solid var(--grid);white-space:nowrap}
th:first-child{text-align:left}
/* 안에서 스크롤되는 표(실적 발표·섹터)는 머리 줄을 위에 붙여 둔다 — 내려도
   어느 칸이 매출이고 EPS 인지 보이게 */
.tablewrap thead th{position:sticky;top:0;z-index:2;background:var(--surface)}
td{padding:7px 8px;text-align:right;border-bottom:1px solid var(--grid);
   white-space:nowrap;font-variant-numeric:tabular-nums}
td:first-child{text-align:left;font-weight:650}
tr:last-child td{border-bottom:0}
tr.stk{cursor:pointer}tr.stk:hover{background:rgba(11,11,11,.03)}
.note-row td{font-weight:400;text-align:left;color:var(--ink2);font-size:12.5px;
             padding-top:0}
.note-row a{color:var(--down-t)}
/* 설명 줄은 접어서 표 너비 안에 넣는다 — td 기본값이 nowrap 이라 긴 설명이
   한 줄로 뻗으면 표 전체가 옆으로 수천 px 늘어나 종목명·수익률이 화면 밖으로 밀린다 */
.note-row td{white-space:normal;overflow-wrap:anywhere}
.note-row.why td{color:var(--sub);font-size:12px;line-height:1.5}
/* 종목 상세의 기업 개요·분기 실적 */
/* 상세 모달 탭. 개요·실적·보고서를 위아래로 쌓으면 스크롤이 길어져 차트가
   밀린다 — 한 번에 하나만 보여준다. */
.dtabs{display:flex;gap:2px;flex-wrap:wrap;margin:2px 0 12px;
  border-bottom:1px solid var(--grid)}
.dtabs button{border:0;background:none;color:var(--muted);font:inherit;font-size:13px;
  padding:7px 11px;border-bottom:2px solid transparent;cursor:pointer;margin-bottom:-1px}
.dtabs button:hover{color:var(--ink2)}
.dtabs button.on{color:var(--ink);border-bottom-color:var(--ink);font-weight:700}
.pane{display:none}
.pane.on{display:block}
/* 탭 안에서는 .about 의 윗줄이 군더더기다 — 이미 탭이 갈라 놨다 */
.pane>.about:first-child{margin-top:0;padding-top:0;border-top:0}
/* 보고서 — 볼 곳을 한자리에 모아 고르게 한다 */
.dlinks{display:grid;gap:14px}
.dlinks h4{margin:0 0 6px;font-size:11px;font-weight:700;letter-spacing:.04em;
  color:var(--muted);text-transform:uppercase}
.dlinks a{display:flex;align-items:baseline;gap:8px;padding:7px 10px;
  border:1px solid var(--grid);border-radius:8px;margin-bottom:5px;
  text-decoration:none;color:var(--ink);font-size:13px}
.dlinks a:hover{background:var(--plane)}
.dlinks .ic{flex:none;width:18px;text-align:center}
.dlinks .sub2{margin-left:auto;color:var(--muted);font-size:11.5px;text-align:right}
[hidden]{display:none!important}   /* display:flex 가 hidden 속성을 이겨 지수 창에도 탭이 떴다 */
.about{margin-top:14px;padding-top:12px;border-top:1px solid var(--grid)}
.fit{font-size:12px;color:var(--ink2);margin:0 0 8px;line-height:1.55}
.fit summary{cursor:pointer;color:var(--ink)}
.fit table{margin-top:6px;font-size:11.5px}
.fit td,.fit th{padding:3px 8px}
.fit .best{font-weight:700;color:var(--ink)}
.basis{float:right;display:inline-flex;gap:2px;font-weight:400}
.basis button{font:inherit;font-size:11.5px;padding:2px 8px;border:1px solid var(--grid);
  background:transparent;color:var(--sub);border-radius:6px;cursor:pointer}
.basis button.on{background:var(--ink,#1a1a1a);color:#fff;border-color:transparent}
.gmark{font-size:9px;color:var(--muted);margin-left:2px;font-weight:600}
.about+.about{margin-top:10px}
.about .lb{font-size:11px;font-weight:700;letter-spacing:.04em;color:var(--muted);
           margin-bottom:6px}
.about p{margin:0;font-size:13px;line-height:1.6;color:var(--ink2)}
.about .sub{margin-top:6px;font-size:11.5px;color:var(--muted)}
/* 개요를 줄별로 끊어 보여준다 — 줄머리 기호는 여기서 붙인다 */
.blist{margin:0;padding:0;list-style:none}
.blist li{position:relative;padding-left:13px;margin:0 0 5px;
          font-size:13px;line-height:1.6;color:var(--ink2)}
.blist li:last-child{margin-bottom:0}
.blist li:before{content:'–';position:absolute;left:0;color:var(--muted)}
/* 어닝콜 요약 — 코멘트는 제목+본문, Q&A 는 문답 한 쌍씩 */
.call h4{margin:16px 0 8px;font-size:12.5px;letter-spacing:.02em}
.call h4:first-child{margin-top:0}
.call .it{margin:0 0 10px}
.call .it b{display:block;font-size:12.5px;line-height:1.5}
.call .it p{margin:2px 0 0;font-size:12.5px;line-height:1.6;color:var(--ink2)}
.call .qa{margin:0 0 10px;font-size:12.5px;line-height:1.6}
.call .qa .q{font-weight:650}
.call .qa .a{color:var(--ink2)}
.call .qa .a:before{content:'A. ';color:var(--muted)}
.call .qa .no{color:var(--muted);margin-right:6px;font-weight:700}
.call .qa .who{color:var(--muted);font-weight:400;font-size:11.5px}
.call .lead{margin:0 0 8px;font-size:12.5px;line-height:1.65;color:var(--ink2)}
/* 배경·해석은 본문과 섞이지 않게 왼쪽 줄로 갈라 둔다 */
.call .ctx{margin:5px 0 0;padding:4px 0 4px 10px;border-left:2px solid var(--grid);
           font-size:12px;line-height:1.6;color:var(--ink2)}
.call .ctx.note{border-left-color:rgba(180,60,40,.35)}
.call .lab{display:inline-block;margin-right:6px;font-size:10.5px;font-weight:700;
           color:var(--muted);letter-spacing:.02em}
.call .drv ul,.call .unv{margin:4px 0 0;padding-left:18px;font-size:12px;line-height:1.6}
.call .terms{display:grid;grid-template-columns:max-content 1fr;gap:4px 12px;
             margin:0;font-size:12px;line-height:1.55}
.call .terms dt{font-weight:650}
.call .terms dd{margin:0;color:var(--ink2)}
table.fin th{text-align:left}
table.fin td{font-variant-numeric:tabular-nums}
.yoy{margin-left:5px;font-size:11px}
/* 10-Q 제출 전이라 재무 데이터에는 아직 없는, 방금 발표한 분기 */
table.fin th.prov,table.fin td.prov{background:rgba(180,60,40,.06)}
table.fin th.prov{color:var(--up-t)}
/* 표 머리글의 기준 표기 — '등락' 만 적어 두면 무엇 대비인지 알 수가 없다.
   말풍선(title)으로 뒀더니 마우스를 올리지 않으면 안 보였다. */
th .unit{display:block;font-weight:400;font-size:10px;color:var(--muted);
         letter-spacing:0;margin-top:1px}
/* 표 안의 구분선 — 시총 상위 / 주도주는 뽑은 기준이 달라 섞으면 안 읽힌다 */
.grp td{text-align:left;font-weight:700;font-size:10.5px;letter-spacing:.04em;
        color:var(--muted);background:var(--plane);padding:5px 8px;
        border-bottom:1px solid var(--grid)}
tr.stk.extra td:first-child{font-weight:650}
/* 시총 상위가 아니라 최근 흐름으로 뽑힌 자리라는 표시 */
.badge.down{color:var(--down-t);background:rgba(42,90,180,.10)}
.badge{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:999px;
       font-size:10.5px;font-weight:700;letter-spacing:.02em;vertical-align:1px;
       color:var(--up-t);background:rgba(180,60,40,.10);white-space:nowrap}
/* 캔버스에 !important 로 크기를 강제하면 Chart.js 의 리사이즈 계산과
   충돌해, 마우스를 올릴 때마다 캔버스가 조금씩 눌린다(피드백 루프).
   높이는 래퍼가 갖고 캔버스는 그 안을 절대배치로 채운다. */
.chartbox{position:relative;width:100%;min-width:0}
.chartbox>canvas{position:absolute;top:0;left:0;width:100%;height:100%}
.chartbox.mini{height:200px}
.chartbox.bar{height:360px}
.chartbox.big{height:400px}
dialog{border:1px solid var(--hairline);border-radius:14px;padding:0;
  max-width:860px;width:94vw;background:var(--surface);
  box-shadow:0 16px 48px rgba(11,11,11,.22)}
dialog::backdrop{background:rgba(11,11,11,.38)}
.dlg{padding:18px 20px 20px}
.dlg .head{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.dlg .head b{font-size:16.5px;letter-spacing:-.01em}
.dlg .meta{color:var(--ink2);font-size:12.5px}
.dlg .close{margin-left:auto;border:1px solid var(--hairline);background:var(--surface);
  border-radius:999px;padding:4px 13px;cursor:pointer;font-size:12.5px;color:var(--ink2)}
.dlg .close:hover{border-color:rgba(11,11,11,.3)}
.dlg .rets{display:flex;gap:16px;margin:10px 0 6px;font-size:12.5px;
           font-variant-numeric:tabular-nums}
.dlg .rets span{color:var(--muted)}
.flowgrid{display:grid;grid-template-columns:1fr;gap:8px;margin:2px 0 12px;font-size:13px}
.flowline{display:flex;gap:16px;flex-wrap:wrap;font-variant-numeric:tabular-nums}
.flowline .t{color:var(--muted)}
footer{margin-top:40px;color:var(--muted);font-size:12px;line-height:1.6}
.segs{margin-left:8px;display:inline-flex;gap:4px;vertical-align:middle}
.segs button{border:1px solid var(--hairline);background:var(--surface);
  border-radius:999px;padding:3px 11px;font-size:11.5px;cursor:pointer;
  color:var(--ink2);transition:border-color .15s}
.segs button:hover{border-color:rgba(11,11,11,.3)}
.segs button.on{background:var(--ink);border-color:var(--ink);color:#fff;font-weight:700}
/* 두 칸으로 놓이는 화면에서는 표 높이까지 고정해 카드 크기를 완전히 통일한다
   (종목 수·뉴스 줄 수가 카드마다 달라 그냥 두면 높이가 제각각이다).
   한 칸으로 접히는 좁은 화면에서는 카드 안 스크롤이 성가시므로 풀어 준다. */
@media(min-width:760px){
  .secgrid{grid-template-columns:1fr 1fr}
  .secgrid>.panel>.tablewrap{height:340px;overflow-y:auto}
}
</style></head>
<body>
<div class="topbar"><div class="topbar-in">
  <h1 id="title"></h1><span class="upd" id="updated"></span><a id="other"></a>
</div></div>
<div class="wrap">
  <div class="cards" id="cards"></div>

  <h2>섹터별 등락 <span class="segs" id="secbar-segs"></span></h2>
  <div class="panel"><div class="chartbox bar"><canvas id="secbar"></canvas></div></div>

  <h2>섹터 2년 상대성과 <span class="hint">— 2년 전 = 100</span></h2>
  <div class="panel"><div class="chartbox bar"><canvas id="sectrend"></canvas></div></div>

  <div id="flows-sec" style="display:none">
    <h2>외국인 수급</h2>
    <div class="panel">
      <div id="flowlines" class="flowgrid"></div>
      <div class="chartbox mini" style="height:260px"><canvas id="flowchart"></canvas></div>
    </div>
  </div>

  <h2 id="earn-h" hidden>실적 발표 · 컨콜 <span class="hint"></span></h2>
  <div id="earnwrap"></div>

  <h2 id="watch-h" hidden>관심종목 <span class="hint"></span></h2>
  <div id="watchwrap"></div>

  <h2>섹터 상세 <span class="hint">— 차트에 마우스를 올리면 수치, 종목을 클릭하면 상세 차트</span></h2>
  <div class="secgrid" id="sectors"></div>

  <footer>미국 지표는 전일 종가, 국내 금리는 전영업일 기준. 종목 메모는 수집된
  헤드라인·시장 지표에 근거하며 투자 판단이 아닙니다.</footer>
</div>

<dialog id="dlg"><div class="dlg">
  <div class="head"><b id="dlg-title"></b><span class="meta" id="dlg-meta"></span>
    <button class="close" onclick="document.getElementById('dlg').close()">닫기</button></div>
  <div class="dtabs" id="dlg-tabs">
    <button data-p="chart" class="on">차트</button>
    <button data-p="fin">분기 실적</button>
    <button data-p="year">연간 실적</button>
    <button data-p="about">기업 개요</button>
    <button data-p="call">컨콜</button>
    <button data-p="doc">보고서</button>
  </div>
  <div class="pane on" id="p-chart">
    <div class="rets" id="dlg-rets"></div>
    <div class="segs" id="dlg-segs" style="margin:0 0 8px"></div>
    <div class="fit" id="dlg-fit" hidden></div>
    <div class="chartbox big"><canvas id="dlg-chart"></canvas></div>
    <div class="chartbox vol" id="dlg-volbox" hidden><canvas id="dlg-vol"></canvas></div>
    <!-- 차트 바로 아래에 개요와 분기 실적을 같이 둔다 — 탭을 옮겨 다니지
         않고도 '이 회사가 뭐 하는 곳이고 실적이 어떤지' 가 한 화면에 든다.
         탭에도 그대로 남겨 둔다(연간·보고서는 탭에서만 본다). -->
    <div id="dlg-more"></div>
  </div>
  <div class="pane" id="p-fin"></div>
  <div class="pane" id="p-year"></div>
  <div class="pane" id="p-about"></div>
  <div class="pane" id="p-call"></div>
  <div class="pane" id="p-doc"></div>
</div></dialog>

<script id="data" type="application/json">__DATA__</script>
<script type="module">
const D = JSON.parse(document.getElementById('data').textContent);

// ---- 시세 갱신 --------------------------------------------------------
// 브리핑 본문(뉴스·개요·실적·차트)은 하루 한 번 만들지만, 현재가·등락률·
// 시가총액은 한 시간마다 따로 갱신된다. 페이지를 열 때 그 파일을 먼저 읽어
// 숫자만 덮어쓰고 그린다 — 못 받아오면 아침에 만든 값 그대로 그린다.
// 차트는 일봉이라 손대지 않는다.
const QUOTES_URL='https://raw.githubusercontent.com/animsam09-star/'
                +'Daily-Express/data/quotes.json';
let QUOTED='';
async function applyQuotes(D){
  let q;
  try{
    const ctl=new AbortController();
    const t=setTimeout(()=>ctl.abort(), 4000);   // 느리면 그냥 포기한다
    const r=await fetch(QUOTES_URL, {signal:ctl.signal, cache:'no-cache'});
    clearTimeout(t);
    if(!r.ok) return;
    q=(await r.json())[D.market];
  }catch(e){ return; }
  if(!q || !q.quotes) return;
  // 브리핑보다 오래된 시세는 절대 적용하지 않는다.
  // 한국 마감 브리핑은 15:30 종가로 만드는데, 시세 갱신 cron(15:05)이
  // GitHub 지연으로 15:22 에 돌면 그 장중 값이 종가를 덮어썼다 —
  // 푸터에는 '당일 종가'라고 적혀 있는데 실제로는 장중 시세였다.
  if(q.ts && D.built && q.ts <= D.built) return;
  const px=q.quotes;

  for(const s of (D.summary||[])){
    const v=s.sym?px[s.sym]:null;
    if(!v || v.price==null) continue;
    s.value=v.price;
    // 지수·프록시는 %, 환율은 원 차이로 표기한다 — 카드가 쓰는 단위에 맞춘다
    if(s.chg_unit==='%'){ if(v.chg_pct!=null) s.chg=v.chg_pct; }
    else if(v.chg!=null){ s.chg=v.chg; }
  }

  for(const sec of (D.sectors||[])){
    for(const h of (sec.holdings||[])){
      const v=px[h.ticker];
      if(!v) continue;
      if(v.price!=null) h.price=v.price;
      if(v.chg_pct!=null) h.chg_pct=v.chg_pct;
      if(v.market_cap) h.market_cap=v.market_cap;
    }
    // 미국 섹터는 SPDR ETF 자체의 등락률, 한국 섹터는 테마 20종목 시총가중.
    const etf=px[sec.symbol];
    if(etf && etf.chg_pct!=null){ sec.chg_pct=etf.chg_pct; continue; }
    let num=0, den=0;
    for(const [code, w] of (sec.index||[])){
      const v=px[code];
      if(!v || v.chg_pct==null || !w) continue;
      num+=v.chg_pct*w; den+=w;
    }
    if(den) sec.chg_pct=Math.round(num/den*100)/100;
  }
  QUOTED=q.at||'';
}
await applyQuotes(D);
const UP='#e34948', DOWN='#2a78d6';               // 마크용 상승/하락
const MA=[[20,'#eb6834'],[60,'#1baf7a'],[120,'#4a3aa7'],[224,'#8a6d3b'],[5,'#d44b9a']];  // 검증된 categorical 슬롯
// 봉 단위(일/주/월)별 이동평균. 어느 단위에서나 '한 달 남짓 / 반년 / 1~2년'을
// 보도록 창을 맞췄다. 색은 위 MA 와 같은 슬롯을 그대로 쓴다.
// 224일선(약 11개월)은 주봉 45주, 월봉 11개월로 옮겼다. 셋째 칸은 MA 색 슬롯 —
// 224일 상당 선은 단위가 바뀌어도 같은 색(갈색)으로 보이게 한다.
const MA_TF={d:[[5,'5일',4],[20,'20일',0],[60,'60일',1],[120,'120일',2],[224,'224일',3]],
             w:[[13,'13주',0],[26,'26주',1],[45,'45주',3],[52,'52주',2]],
             m:[[6,'6개월',0],[11,'11개월',3],[12,'12개월',1],[24,'24개월',2]]};
const TF_NAME={d:'일봉', w:'주봉', m:'월봉'};
// 골든크로스(단기선이 장기선을 위로 뚫음 ▲)·데드크로스(아래로 ▼) 표시.
// 조합은 고를 수 있다 — 한국 단기 5·20, 스윙 20·60, 미국 표준 50·200.
// 일봉에서만 그린다(주·월봉의 '20' 은 20주·20개월이라 뜻이 달라진다).
const CROSS_SETS={'5·20':[5,20],'20·60':[20,60],'50·200':[50,200]};
let CROSS='20·60';
let CROSS_USER=false;     // 사람이 직접 고르면 종목마다 바꾸지 않는다

// ---- 이 종목에 잘 맞은 신호(최근 2년 일봉). 종목마다 맞는 선이 다르다 —
// 어떤 종목은 20·60 크로스가, 어떤 종목은 60일선 지지가 잘 들었다. 과거
// 성적을 세어 보여 주고, 크로스 표시는 가장 잘 맞은 조합으로 시작한다.
const FIT_H=20;           // 크로스 성적: 신호 뒤 20거래일 수익률
const FIT_SUP=10;         // 지지선 성적: 닿은 뒤 10거래일
function fitStats(ohlc){
  const c=ohlc.map(r=>r[4]), lo=ohlc.map(r=>r[3]), n=c.length;
  if(n<260) return null;
  let bs=0,bn=0; for(let i=0;i+FIT_H<n;i++){bs+=c[i+FIT_H]/c[i]-1;bn++;}
  const base=bn?bs/bn:0;
  const agg=a=>({n:a.length, hit:a.filter(x=>x.hit).length,
                 avg:a.length?a.reduce((t,x)=>t+x.r,0)/a.length:null});
  const pairs=Object.entries(CROSS_SETS).map(([k,[a,b]])=>{
    const sa=ma(c,a), sb=ma(c,b), g=[], d=[];
    for(let i=1;i+FIT_H<n;i++){
      if(sa[i]==null||sb[i]==null||sa[i-1]==null||sb[i-1]==null) continue;
      const p=sa[i-1]-sb[i-1], q=sa[i]-sb[i], r=c[i+FIT_H]/c[i]-1;
      if(p<=0&&q>0) g.push({r,hit:r>0});
      else if(p>=0&&q<0) d.push({r,hit:r<0});
    }
    const G=agg(g), Dd=agg(d);
    // 점수: 골든 뒤 평균 − 데드 뒤 평균. 둘 다 있어야 비교가 된다.
    const score=(G.n&&Dd.n&&G.n+Dd.n>=3)?(G.avg-Dd.avg):null;
    return {k,G,D:Dd,score};
  });
  const sups=[20,60,120,224].map(w=>{
    const m=ma(c,w), ev=[]; let last=-99;
    let live=null;
    for(let i=w+1;i<n;i++){
      if(m[i]==null||m[i-1]==null) continue;
      // 위에서 내려와 선에 닿은 날(저가가 선 +1% 안쪽, 전날 종가는 선 위)
      if(c[i-1]>m[i-1] && lo[i]<=m[i]*1.01 && i-last>=FIT_SUP){
        last=i;
        let held=true;
        const end=Math.min(i+FIT_SUP, n-1);
        for(let k=i;k<=end;k++) if(c[k]<m[k]*0.97){held=false;break;}
        // 아직 FIT_SUP 일이 안 지난 최근 접촉은 '진행 중'으로 따로 둔다. 다만 이미
        // 무너졌으면 결과가 정해진 것이라 비율에도 넣는다(VLO: 3/3 이 아니라 3/4).
        if(i+FIT_SUP<n) ev.push({r:c[i+FIT_SUP]/c[i]-1, hit:held});
        else {
          live={d:ohlc[i][0], broke:!held, gap:m[n-1]?c[n-1]/m[n-1]-1:null, days:n-1-i};
          if(!held) ev.push({r:c[n-1]/c[i]-1, hit:false});
        }
      }
    }
    return {w, ...agg(ev), live};
  });
  // 저항선 — 지지선을 뒤집은 것. 아래에서 올라와 선에 닿은 날(고가가 선 −1% 안쪽,
  // 전날 종가는 선 아래)을 잡고, 그 뒤 FIT_SUP 일 동안 선 위 3% 넘게 올라서지
  // 못했으면 '막혔다'. r 은 닿은 날 대비 FIT_SUP 일 뒤 등락.
  const hi=ohlc.map(r=>r[2]);
  const ress=[20,60,120,224].map(w=>{
    const m=ma(c,w), ev=[]; let last=-99, live=null;
    for(let i=w+1;i<n;i++){
      if(m[i]==null||m[i-1]==null) continue;
      if(c[i-1]<m[i-1] && hi[i]>=m[i]*0.99 && i-last>=FIT_SUP){
        last=i;
        let held=true;
        const end=Math.min(i+FIT_SUP, n-1);
        for(let k=i;k<=end;k++) if(c[k]>m[k]*1.03){held=false;break;}
        if(i+FIT_SUP<n) ev.push({r:c[i+FIT_SUP]/c[i]-1, hit:held});
        else {
          live={d:ohlc[i][0], broke:!held, gap:m[n-1]?c[n-1]/m[n-1]-1:null, days:n-1-i};
          if(!held) ev.push({r:c[n-1]/c[i]-1, hit:false});
        }
      }
    }
    return {w, ...agg(ev), live};
  });
  const okP=pairs.filter(p=>p.score!=null).sort((a,b)=>b.score-a.score);
  const okS=sups.filter(x=>x.n>=3).sort((a,b)=>b.hit/b.n-a.hit/a.n || b.n-a.n);
  const okR=ress.filter(x=>x.n>=3).sort((a,b)=>b.hit/b.n-a.hit/a.n || b.n-a.n);
  return {base, pairs, sups, ress,
          bestPair: okP.length && okP[0].score>0 ? okP[0].k : null,
          bestSup: okS.length && okS[0].hit/okS[0].n>=0.6 ? okS[0].w : null,
          bestRes: okR.length && okR[0].hit/okR[0].n>=0.6 ? okR[0].w : null};
}
function fitHtml(st){
  if(!st) return '';
  const pc=x=>x==null?'–':sgn(x*100)+'%';
  // 최근 접촉(아직 집계 전)의 지금 상태. 과거 성적이 좋아도 이번에 무너지고
  // 있으면 그게 먼저 보여야 한다(VLO: 120일선 4/4 였는데 이번에 뚫렸다).
  const liveTxt=x=>!x.live ? '' : x.live.broke
    ? ` — <b style="color:var(--down-t)">⚠ 이번에는 무너졌다</b>: ${x.live.d}에 닿은 뒤 선 아래로 3% 넘게 빠졌다(지금 선 대비 ${pc(x.live.gap)}, 비율에 실패 1회로 반영)`
    : x.live.gap!=null && x.live.gap<0
    ? ` — <b>이번엔 선 아래로 내려왔다</b>: ${x.live.d}에 닿은 뒤 지금 선 대비 ${pc(x.live.gap)}. 3% 넘게 빠지면 이탈로 확정한다(아직 집계 전)`
    : ` — 이번에도 ${x.live.d}에 닿아 ${x.live.days}일째 선 위에서 버티는 중(선 대비 ${pc(x.live.gap)}, 아직 집계 전)`;
  const liveRes=x=>!x.live ? '' : x.live.broke
    ? ` — <b style="color:var(--up-t)">이번에는 뚫었다</b>: ${x.live.d}에 닿은 뒤 선 위로 3% 넘게 올라섰다(지금 선 대비 ${pc(x.live.gap)}, 비율에 반영)`
    : x.live.gap!=null && x.live.gap>0
    ? ` — <b>이번엔 선 위로 올라섰다</b>: ${x.live.d}에 닿은 뒤 지금 선 대비 ${pc(x.live.gap)}. 3% 넘게 올라서면 돌파로 확정한다(아직 집계 전)`
    : ` — 이번에도 ${x.live.d}에 닿아 ${x.live.days}일째 선 아래에서 막혀 있다(선 대비 ${pc(x.live.gap)}, 아직 집계 전)`;
  const rate=a=>a.n?`${a.hit}/${a.n}`:'–';
  const bp=st.pairs.find(p=>p.k===st.bestPair), bsup=st.sups.find(x=>x.w===st.bestSup);
  const bres=(st.ress||[]).find(x=>x.w===st.bestRes);
  const head=[
    bp ? `크로스는 <b>${bp.k}</b> 조합이 가장 잘 맞았다(골든 뒤 ${FIT_H}일 ${pc(bp.G.avg)}, 데드 뒤 ${pc(bp.D.avg)})`
       : '크로스는 뚜렷하게 맞은 조합이 없다',
    bsup ? `지지선은 <b>${bsup.w}일선</b>(닿은 뒤 버틴 비율 ${bsup.hit}/${bsup.n}${
             bsup.n<6?' — 표본이 적어 우연일 수 있다':''})${liveTxt(bsup)}`
         : '지지선은 뚜렷하게 버틴 선이 없다',
    bres ? `저항선은 <b>${bres.w}일선</b>(닿은 뒤 막힌 비율 ${bres.hit}/${bres.n}${
             bres.n<6?' — 표본이 적어 우연일 수 있다':''})${liveRes(bres)}`
         : '저항선은 뚜렷하게 막힌 선이 없다'].join(' · ');
  return `<details><summary>이 종목에 잘 맞은 신호(최근 2년) — ${head}</summary>
    <table><thead><tr><th>크로스</th><th>골든 뒤 ${FIT_H}일(적중)</th>
      <th>데드 뒤 ${FIT_H}일(적중)</th><th>차이</th></tr></thead><tbody>${
      st.pairs.map(p=>`<tr class="${p.k===st.bestPair?'best':''}"><td>${p.k}${p.k===st.bestPair?' ★':''}</td>
        <td>${pc(p.G.avg)} (${rate(p.G)})</td><td>${pc(p.D.avg)} (${rate(p.D)})</td>
        <td>${p.score==null?'–':sgn(p.score*100)+'%p'}</td></tr>`).join('')}</tbody></table>
    <table><thead><tr><th>지지선</th><th>닿은 횟수</th><th>버틴 비율</th>
      <th>${FIT_SUP}일 뒤 평균</th><th>이번 접촉</th></tr></thead><tbody>${
      st.sups.map(x=>`<tr class="${x.w===st.bestSup?'best':''}"><td>${x.w}일선${x.w===st.bestSup?' ★':''}</td>
        <td>${x.n}</td><td>${x.n?Math.round(x.hit/x.n*100)+'%':'–'}</td><td>${pc(x.avg)}</td>
        <td>${!x.live?'–':x.live.broke?`<span style="color:var(--down-t)">무너짐(${pc(x.live.gap)})</span>`
                                      :x.live.gap<0?`선 아래로 내려옴(${pc(x.live.gap)})`:`버티는 중(${pc(x.live.gap)})`}</td></tr>`).join('')}</tbody></table>
    <table><thead><tr><th>저항선</th><th>닿은 횟수</th><th>막힌 비율</th>
      <th>${FIT_SUP}일 뒤 평균</th><th>이번 접촉</th></tr></thead><tbody>${
      (st.ress||[]).map(x=>`<tr class="${x.w===st.bestRes?'best':''}"><td>${x.w}일선${x.w===st.bestRes?' ★':''}</td>
        <td>${x.n}</td><td>${x.n?Math.round(x.hit/x.n*100)+'%':'–'}</td><td>${pc(x.avg)}</td>
        <td>${!x.live?'–':x.live.broke?`<span style="color:var(--up-t)">뚫음(${pc(x.live.gap)})</span>`
                                      :x.live.gap>0?`선 위로 올라섬(${pc(x.live.gap)})`:`막히는 중(${pc(x.live.gap)})`}</td></tr>`).join('')}</tbody></table>
    <div style="color:var(--muted);margin-top:4px">같은 기간 아무 날이나 샀을 때 ${FIT_H}일 평균 ${pc(st.base)}.
      적중 = 골든 뒤 올랐거나 데드 뒤 내린 횟수. 버팀 = 위에서 내려와 닿은 뒤 ${FIT_SUP}일 동안 선 아래 3% 넘게 무너지지 않음.
      막힘 = 아래에서 올라와 닿은 뒤 ${FIT_SUP}일 동안 선 위 3% 넘게 올라서지 못함.
      '이번 접촉'은 닿은 지 ${FIT_SUP}일이 안 된 최근 접촉이다. 이미 무너졌거나 뚫었으면 결과가 정해진 것이라 비율에 넣고, 아직 버티는(막히는) 중이면 결과가 나올 때까지 빼 둔다.
      표본이 적어 참고용이다 — 4번 중 4번 버텼어도 '확률 100%'가 아니라 '지금까지 4번 그랬다'는 기록일 뿐이다.</div></details>`;
}

// 일봉을 주봉/월봉으로 묶는다. 시가는 구간 첫 봉, 종가는 마지막 봉,
// 고·저는 구간 전체의 최대·최소, 거래량은 합. 라벨은 구간의 '마지막' 날짜다 —
// 지수 대비 상대강도가 일별 지수 시계열을 날짜로 찾아 쓰기 때문에, 실제로
// 존재하는 거래일이어야 맞아떨어진다.
function aggBars(ohlc, tf){
  if(tf==='d' || !ohlc || !ohlc.length) return ohlc||[];
  const key = tf==='m'
    ? iso => iso.slice(0,7)
    : iso => {                                  // ISO 주차(목요일 기준)
        const d=new Date(iso+'T00:00:00Z');
        d.setUTCDate(d.getUTCDate()+4-(d.getUTCDay()||7));
        const y0=Date.UTC(d.getUTCFullYear(),0,1);
        return d.getUTCFullYear()+'W'+Math.ceil(((d-y0)/86400000+1)/7);
      };
  const out=[]; let cur=null;
  for(const r of ohlc){
    const k=key(r[0]);
    if(k!==cur){ out.push([r[0], r[1], r[2], r[3], r[4], r[5]||0]); cur=k; }
    else { const b=out[out.length-1];
           b[0]=r[0]; b[2]=Math.max(b[2],r[2]); b[3]=Math.min(b[3],r[3]);
           b[4]=r[4]; b[5]+=r[5]||0; }
  }
  return out;
}

// 구름대는 26봉 앞으로 밀려 그려지므로 '미래 라벨'이 필요하다. 일봉은 다음
// 영업일, 주봉은 7일 뒤, 월봉은 다음 달 — 봉 단위를 따라간다.
function nextLabel(iso, tf){
  const d=new Date(iso+'T00:00:00Z');
  if(tf==='m'){ d.setUTCMonth(d.getUTCMonth()+1); }
  else if(tf==='w'){ d.setUTCDate(d.getUTCDate()+7); }
  else { do { d.setUTCDate(d.getUTCDate()+1); }
         while(d.getUTCDay()===0 || d.getUTCDay()===6); }
  return d.toISOString().slice(0,10);
}
if(typeof Chart!=='undefined'){
  // 줌 플러그인은 UMD 자동 등록에 의존하지 않고 명시적으로 붙인다
  if(window.ChartZoom) { try{ Chart.register(window.ChartZoom); }catch(e){} }
  Chart.defaults.font.family=getComputedStyle(document.body).fontFamily;
  Chart.defaults.color='#898781';                 // 축·눈금은 muted 잉크
  Chart.defaults.borderColor='#e1e0d9';           // 격자는 hairline
}
const fmt=(v,d=2)=>v==null?'–':v.toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
const sgn=v=>v==null?'–':(v>=0?'+':'')+fmt(v,Math.abs(v)>=100?0:2);
const cls=v=>v==null?'':(v>=0?'up':'down');
// 자릿수 구분점은 fmt 가 넣는다. toFixed 로 만들면 '1060억달러'처럼 붙어 나온다
// (조 단위도 삼성전자 시총 1,572조원처럼 네 자리가 된다).
const capF=(v,cur)=>{if(!v)return'';
  const jo=cur==='₩'?'조원':'조달러', eok=cur==='₩'?'억원':'억달러';
  if(v>=1e15) return fmt(v/1e12,0)+jo;   // 1,000조 넘으면 소수점은 군더더기
  if(v>=1e12) return fmt(v/1e12,1)+jo;
  if(v>=1e10) return fmt(v/1e8,0)+eok;   // 100억 이상은 정수 억으로 충분하다
  return fmt(v/1e8,1)+eok;};            // 그 아래는 소수점 한 자리 — '0억'을 막는다

// 분기 실적은 표 전체가 한 단위여야 읽힌다. 셀마다 단위를 고르면 매출은 억,
// 순이익은 백만으로 찍혀 세로 비교가 안 된다. 가장 큰 값으로 단위를 정하고
// 단위는 라벨에 한 번만 적는다(리서치 표가 '단위: 백만달러'를 쓰는 이유다).
// 달러는 1억 달러 언저리 기업이 흔해 백만 달러까지 내려간다 — 억으로 쓰면
// 매출 7억·영업이익 1억·순이익 0억처럼 한 표가 통째로 뭉개진다.
// 원화는 억원이 자연스러운 최소 단위라 거기서 멈춘다(5억원을 '500백만원'
// 이라고 쓰지는 않는다).
const finUnit=(vals,cur)=>{
  const krw=cur==='₩';
  const m=Math.max(0,...vals.filter(v=>v!=null).map(Math.abs));
  if(m>=1e12) return {d:1e12,u:krw?'조원':'조달러',p:1};
  if(m>=1e10) return {d:1e8, u:krw?'억원':'억달러',p:0};
  if(krw)     return {d:1e8, u:'억원',p:1};
  return {d:1e6, u:'백만달러',p:0};};

document.getElementById('title').textContent=D.title;
document.getElementById('updated').textContent='업데이트 '+D.updated
  +(QUOTED?' · 시세 '+QUOTED:'');
const oth=document.getElementById('other');
oth.textContent=D.other.label; oth.href=D.other.href;

function ma(vals,w){const o=[];let acc=0;
  for(let i=0;i<vals.length;i++){acc+=vals[i];if(i>=w)acc-=vals[i-w];
    o.push(i>=w-1?acc/w:null);}return o;}

// 마우스를 댄 시점이 어디인지 눈으로 보이게 하는 십자선. 툴팁 숫자만으로는
// '급등한 날이 여기'가 보이지 않는다 — 세로 점선과 종가 위 점을 직접 그린다.
// values(i) 는 그 시점의 기준 가격(캔들은 종가, 라인은 값)을 돌려준다.
function crosshair(values){
  return {id:'crosshair', afterDatasetsDraw(chart){
    const act=chart.tooltip&&chart.tooltip.getActiveElements
      ? chart.tooltip.getActiveElements() : [];
    if(!act.length) return;
    const i=act[0].index, x=act[0].element.x;
    const {ctx, chartArea:{top,bottom}}=chart;
    ctx.save();
    ctx.strokeStyle='rgba(11,11,11,.45)'; ctx.lineWidth=1; ctx.setLineDash([3,3]);
    ctx.beginPath(); ctx.moveTo(x,top); ctx.lineTo(x,bottom); ctx.stroke();
    const v=values(i);
    if(v!=null){
      const y=chart.scales.y.getPixelForValue(v);
      ctx.setLineDash([]);
      ctx.beginPath(); ctx.moveTo(chartArea_left(chart),y); ctx.lineTo(x,y);
      ctx.strokeStyle='rgba(11,11,11,.22)'; ctx.stroke();
      ctx.beginPath(); ctx.arc(x,y,3.2,0,Math.PI*2);
      ctx.fillStyle='#0b0b0b'; ctx.fill();
      ctx.strokeStyle='#fff'; ctx.lineWidth=1.4; ctx.stroke();
    }
    ctx.restore();
  }};
}
const chartArea_left=chart=>chart.chartArea.left;
const VOL_SPIKE=3;                 // 거래량 급증 기준(직전 20봉 평균의 몇 배)
// 실적 발표일 표식 — 봉 아래에 'E' 배지를 그린다(Chart.js 점 모양에는 글자가 없다)
const earnBadges={id:'earnBadges', afterDatasetsDraw(chart){
  const {ctx}=chart;
  chart.data.datasets.forEach((d,di)=>{
    if(!d.earnBadge || !chart.isDatasetVisible(di)) return;
    chart.getDatasetMeta(di).data.forEach((pt,i)=>{
      if(d.data[i]==null || pt.skip) return;
      const {x,y}=pt; if(x<chart.chartArea.left||x>chart.chartArea.right) return;
      ctx.save();
      ctx.fillStyle='#0b0b0b'; ctx.beginPath();
      ctx.roundRect ? ctx.roundRect(x-7,y-7,14,14,3) : ctx.rect(x-7,y-7,14,14);
      ctx.fill();
      ctx.fillStyle='#fff'; ctx.font='bold 10px system-ui,sans-serif';
      ctx.textAlign='center'; ctx.textBaseline='middle'; ctx.fillText('E',x,y+0.5);
      ctx.restore();
    });
  });
}};

// 개별 종목은 캔들(일봉)로 그린다. Chart.js 에 캔들 타입이 없어 막대 두 벌로
// 만든다 — 얇은 막대가 고가~저가(꼬리), 굵은 막대가 시가~종가(몸통).
// grouped:false 라야 두 막대가 나란히 서지 않고 겹쳐 그려진다.
function candleChart(canvas, ohlc, {unit='', span=null, tf='d', earn=[], ticker='', rs=true}={}){
 try{
  const labels=ohlc.map(r=>r[0]), n=ohlc.length;
  const col=r=>r[4]>=r[1]?UP:DOWN;            // 종가>=시가 면 상승(빨강)
  // 시가와 종가가 같은 날(도지)은 몸통 높이가 0 이라 아무것도 안 보인다.
  // 전체 가격 범위의 0.06% 만큼 최소 두께를 준다 — 실제 봉과 구분되는 실선.
  const lo=Math.min(...ohlc.map(r=>r[3])), hi=Math.max(...ohlc.map(r=>r[2]));
  const eps=Math.max((hi-lo)*0.0006, 1e-9);
  const body=r=>{const a=Math.min(r[1],r[4]), b=Math.max(r[1],r[4]);
    return b-a<eps ? [a-eps/2, b+eps/2] : [a,b];};
  // 일목균형표 구름대 — 선행스팬을 26봉 앞으로 밀어 그리므로 미래 라벨이
  // 필요하다(주말을 건너뛴 영업일). 텔레그램 차트와 같은 표준 설정(9/26/52).
  const AHEAD=26, hi9=[],lo9=[],future=[];
  const mid=(from,to)=>{let h=-Infinity,l=Infinity;
    for(let i=from;i<=to;i++){h=Math.max(h,ohlc[i][2]);l=Math.min(l,ohlc[i][3]);}
    return (h+l)/2;};
  const spanA=[], spanB=[];
  for(let i=0;i<n;i++){
    spanA.push(i>=25 ? (mid(i-8,i)+mid(i-25,i))/2 : null);   // (전환9+기준26)/2
    spanB.push(i>=51 ? mid(i-51,i) : null);                  // 52기간 중간
  }
  // 26봉 앞으로 이동: 앞쪽 26칸을 비우고 뒤쪽에 미래 라벨을 붙인다
  const pad=Array(AHEAD).fill(null);
  const cloudA=pad.concat(spanA), cloudB=pad.concat(spanB);
  let cur=labels[n-1];
  while(future.length<AHEAD){ cur=nextLabel(cur, tf); future.push(cur); }
  labels.push(...future);

  const ds=[
    // 구름: 선행1이 선행2보다 위면 양운(붉은), 아래면 음운(푸른)
    {type:'line', label:'일목 구름대', data:cloudA, borderColor:'transparent',
     pointRadius:0, pointHitRadius:0, tension:0, order:9,
     fill:{target:'+1', above:'rgba(227,73,72,.16)', below:'rgba(42,120,214,.16)'}},
    {type:'line', label:'__spanB', data:cloudB, borderColor:'transparent',
     pointRadius:0, pointHitRadius:0, tension:0, order:9, fill:false},
    {label:'고저', data:ohlc.map(r=>[r[3],r[2]]), backgroundColor:ohlc.map(col),
     barPercentage:0.14, categoryPercentage:0.95, grouped:false, order:2},
    {label:'시종', data:ohlc.map(body), backgroundColor:ohlc.map(col),
     barPercentage:0.72, categoryPercentage:0.95, grouped:false, order:1},
  ];
  // 지수 대비 상대강도 — 구간 시작을 100 으로 잡은 (종목/지수) 비율.
  // 절대 주가만 보면 시장이 밀어올린 것인지 이 종목이 잘한 것인지 모른다.
  // 섹터 카드 차트와 같은 방식·같은 색(보라 파선, 우측 축)을 쓴다.
  let hasRS = false;
  const bench = (D.bench || {}).series || [];
  // 지수 대비 상대강도는 종목에만 — 금리·환율·지수 자신에게는 뜻이 없다
  if(rs && bench.length > 30){
    const bm = new Map(bench);
    const rs = []; let base = null;
    for(const r of ohlc){
      const bv = bm.get(r[0]);
      if(bv == null || !bv){ rs.push(null); continue; }
      const q = r[4] / bv;
      if(base == null) base = q;
      rs.push(q / base * 100);
    }
    if(base != null && rs.filter(x => x != null).length > 30){
      hasRS = true;
      ds.push({type:'line', label:((D.bench||{}).label || '지수') + ' 대비(우)',
        data:rs, yAxisID:'y2', borderColor:'#8e44ad', borderWidth:1.2,
        borderDash:[4,3], pointRadius:0, pointHitRadius:0, tension:0, order:3});
    }
  }
  const closes=ohlc.map(r=>r[4]);
  (MA_TF[tf]||MA_TF.d).forEach(([w,name,slot])=>{ if(closes.length>w)
    ds.push({type:'line', label:name, data:ma(closes,w), borderColor:MA[slot][1],
             borderWidth:1.1, pointRadius:0, pointHitRadius:0, tension:0, order:0}); });
  const pair = tf==='d' ? CROSS_SETS[CROSS] : null;
  if(pair && closes.length>pair[1]+1){
    const [a,b]=pair, sa=ma(closes,a), sb=ma(closes,b);
    // 차트에 없는 선(50·200일)은 고른 경우에만 가는 점선으로 같이 그린다
    const shown=new Set((MA_TF.d).map(x=>x[0]));
    [a,b].forEach((w,k)=>{ if(!shown.has(w))
      ds.push({type:'line', label:w+'일', data:k?sb:sa, borderColor:k?'#2f6f4f':'#c0392b',
               borderWidth:1, borderDash:[5,3], pointRadius:0, pointHitRadius:0,
               tension:0, order:0}); });
    const gold=Array(n).fill(null), dead=Array(n).fill(null);
    for(let i=1;i<n;i++){
      if(sa[i]==null||sb[i]==null||sa[i-1]==null||sb[i-1]==null) continue;
      const p=sa[i-1]-sb[i-1], c=sa[i]-sb[i];
      // 표식은 봉 바깥에 둔다 — 골든은 저가 아래, 데드는 고가 위
      if(p<=0 && c>0) gold[i]=ohlc[i][3]*0.985;
      else if(p>=0 && c<0) dead[i]=ohlc[i][2]*1.015;
    }
    // 색은 캔들(빨강·파랑)과 겹치지 않게 금색·보라로, 테두리는 진하게 둔다
    const mk=(label,data,color,edge,rot)=>({type:'line', label, data, showLine:false,
      pointStyle:'triangle', rotation:rot, pointRadius:8, pointHoverRadius:9,
      pointHitRadius:6, backgroundColor:color, borderColor:edge, borderWidth:1.5,
      order:-1, cross:true});
    ds.push(mk(`골든크로스(${a}·${b})`, gold, '#f5b800', '#6b4e00', 0));
    ds.push(mk(`데드크로스(${a}·${b})`, dead, '#8e44ad', '#3d1458', 180));
  }
  // ---- 사건 표시. 툴팁 문구는 데이터셋의 tips[i] 에 둔다.
  const evt=(label,data,tips,extra)=>({type:'line', label, data, tips, showLine:false,
    pointHitRadius:7, order:-2, evt:true, ...extra});
  // 거래량 급증 — 직전 20봉 평균의 3배 이상. 일봉에서만(주·월봉 합계는 기준이 다르다).
  if(tf==='d'){
    const vol=ohlc.map(r=>r.length>5?r[5]:0), spike=Array(n).fill(null), tipV=[];
    let acc=0;
    for(let i=0;i<n;i++){
      if(i>=20){ const avg=acc/20;
        if(avg>0 && vol[i]>=avg*VOL_SPIKE){ spike[i]=ohlc[i][2]*1.03;
          tipV[i]=`거래량 급증 ${(vol[i]/avg).toFixed(1)}배(직전 20일 평균 대비)`; } }
      acc+=vol[i]; if(i>=20) acc-=vol[i-20];
    }
    if(spike.some(v=>v!=null))
      ds.push(evt('거래량 급증', spike, tipV, {pointStyle:'rectRot', pointRadius:4.5,
        pointHoverRadius:6, backgroundColor:'#f39c12', borderColor:'#fff', borderWidth:1}));
  }
  // 실적 발표일 E — SEC 실적 8-K 접수일(외국 회사는 실적 6-K). 주·월봉에서는 그 날이 든 봉에 찍는다.
  if(earn && earn.length){
    const e=Array(n).fill(null), tipE=[];
    const lastD=labels[n-1];
    for(const ev of earn){
      if(!ev.d || ev.d>lastD) continue;
      const i=labels.findIndex((l,k)=>k<n && l>=ev.d);
      if(i<0) continue;
      e[i]=ohlc[i][3]*0.965;
      // src 가 있으면 실적 공시를 못 찾아 분기 보고서(10-Q·10-K) 제출일로 찍은 것
      const lines=[ev.src ? `분기 보고서 제출 ${ev.d} (${ev.src}) — 실적 발표는 며칠 앞설 수 있다`
                          : `실적 발표 ${ev.d}${ev.q?` (분기말 ${ev.q})`:''}`];
      if(ev.eps!=null){
        const g=ev.eps_py>0 ? ` · 전년 ${fmt(ev.eps_py,2)}, ${sgn((ev.eps/ev.eps_py-1)*100)}%` : '';
        lines.push(`조정 EPS ${fmt(ev.eps,2)}${g}`);
      }
      if(ev.rev!=null && ev.rev_py>0)
        lines.push(`매출 전년 대비 ${sgn((ev.rev/ev.rev_py-1)*100)}%`);
      // 컨센서스는 최근 발표분만 있다(실적 카드와 같은 출처)
      const c=(D.earnings||[]).find(r=>r.ticker===ticker && r.kind==='done' && r.date
        && Math.abs((new Date(r.date)-new Date(ev.d))/864e5)<=3);
      if(c && c.eps!=null && c.eps_est)
        lines.push(`컨센서스 EPS ${fmt(c.eps_est,2)} 대비 ${sgn((c.eps/c.eps_est-1)*100)}%`);
      // 장 전·후 발표를 모르므로 전날 종가 → 다음 봉 종가(이틀)로 반응을 본다
      if(tf==='d' && i>0 && i+1<n)
        lines.push(`발표 전후 이틀 등락 ${sgn((ohlc[i+1][4]/ohlc[i-1][4]-1)*100)}%`);
      tipE[i]=lines;
    }
    if(e.some(v=>v!=null))
      ds.push(evt('실적 발표(E)', e, tipE, {pointStyle:'circle', pointRadius:0,
        pointHoverRadius:0, backgroundColor:'#0b0b0b', earnBadge:true}));
  }
  // 2년치를 다 싣고 x 축 범위(인덱스)로 보이는 기간을 정한다. 휠을 굴리면
  // 범위가 좁아지고(줌인) 넓어지며(줌아웃), 그에 따라 y 축도 자동으로 다시
  // 잡힌다 — 네이버 차트와 같은 조작감.
  const total=labels.length;                  // 캔들 + 미래 26봉
  const x0=span?Math.max(0,n-span):0;
  // 미래 칸(구름 선행분)은 보이는 구간의 1/4 까지만. 26칸을 통째로 붙이면
  // 짧은 구간에서 오른쪽이 텅 비고 봉이 왼쪽에 몰린다.
  const x1=Math.min(total-1, n-1+Math.min(AHEAD, Math.max(4, Math.round((span||n)*0.25))));
  // 축을 안 적은 데이터셋은 Chart.js 가 scales 에서 먼저 나오는 y축에 붙인다.
  // yv 를 먼저 두면 가격까지 거래량 축으로 끌려가 캔들이 화면 밖으로 밀린다
  // (실측: y 가 0~1 로 비고 캔들이 통째로 사라졌다). 명시해서 못 박는다.
  ds.forEach(d => { if(!d.yAxisID) d.yAxisID = 'y'; });
  return new Chart(canvas,{type:'bar',data:{labels,datasets:ds},
    plugins:[crosshair(i=>ohlc[i]?ohlc[i][4]:null), earnBadges],options:{
    responsive:true,maintainAspectRatio:false,animation:false,
    interaction:{mode:'index',intersect:false},
    plugins:{legend:{display:true,labels:{boxWidth:14,font:{size:10},
        // 캔들(고저·시종)은 봉마다 색이 달라 범례에 단색으로 뜨면 오해를 준다
        filter:it=>!['고저','시종','__spanB'].includes(it.text)}},
      // 주가를 먼저 읽게 한다 — 이동평균이 위에 오면 그날 얼마였는지가 묻힌다
      tooltip:{itemSort:(a,b)=>(a.dataset.label==='시종'?0:1)-(b.dataset.label==='시종'?0:1),
        callbacks:{title:it=>it[0].label,label:c=>{
        const lb=c.dataset.label;
        if(lb==='__spanB'||lb==='고저'||lb==='일목 구름대') return null;
        if(lb==='시종'){const r=ohlc[c.dataIndex]; if(!r) return null;
          // 급등·급락한 날을 찾으려고 짚어 보는 것이므로 등락률을 맨 앞에 둔다
          const prev=ohlc[c.dataIndex-1];
          const g=prev&&prev[4]?((r[4]/prev[4]-1)*100):null;
          return [`종가 ${fmt(r[4])}${unit}${g==null?'':`  (${sgn(g)}%)`}`,
                  `시 ${fmt(r[1])}  고 ${fmt(r[2])}  저 ${fmt(r[3])}`];}
        if(c.dataset.cross) return c.parsed.y==null?null:'◆ '+lb;
        if(c.dataset.evt) return c.parsed.y==null?null:(c.dataset.tips||[])[c.dataIndex]||lb;
        return c.parsed.y==null?null:lb+': '+fmt(c.parsed.y);}}},
      zoom:{limits:{x:{min:0, max:total-1, minRange:10}},
            pan:{enabled:true, mode:'x', modifierKey:null},
            zoom:{wheel:{enabled:true, speed:0.12}, pinch:{enabled:true},
                  mode:'x',
                  // 확대·축소할 때마다 프리셋 버튼 선택을 해제한다
                  onZoomComplete:({chart})=>{
                    document.querySelectorAll('#dlg-segs button[data-tf].on')
                      .forEach(b=>b.classList.remove('on'));
                    chart.update('none');
                    if(typeof syncVol==='function') syncVol();}}}},
    scales:{x:{min:x0, max:x1, ticks:{maxTicksLimit:8,font:{size:10}},
               grid:{display:false}, stacked:false},
            // 금리(4.85%)처럼 값이 작으면 소수 둘째 자리까지 — 0자리로 찍으면
            // 축이 5·5·5 로 뭉개진다
            y:{ticks:{font:{size:10},callback:(v,i,t)=>{
                 // 소수 자릿수는 눈금 간격에 맞춘다 — 5단위 눈금에 30.00 처럼 쓰지 않는다.
                 // 금리처럼 0.05 간격이면 둘째 자리까지.
                 const st=t.length>1?Math.abs(t[1].value-t[0].value):1;
                 return fmt(v, st>=1?0:st>=0.1?1:2);}},grid:{color:'#e1e0d9'},
               beginAtZero:false, afterFit:s=>{s.width=AX_L;}},
            ...(hasRS ? {y2:{position:'right', grid:{display:false},
                             ticks:{font:{size:9}, color:'#8e44ad',
                                    callback:v=>fmt(v,0)},
                             afterFit:s=>{s.width=AX_R;}}} : {})}}});
 }catch(e){console.error('candleChart:',e);return null;}
}

// ---- 거래량 (캔들 아래 별도 차트)
// 가격 차트에 겹쳐 그렸더니 축이 뒤섞여 캔들이 화면 밖으로 밀렸다.
// 라벨과 x 범위를 캔들과 똑같이 맞춰 두 차트가 같은 날짜에 세로로 정렬된다.
// 캔들과 거래량의 세로 정렬 — 두 차트의 x 칸(인덱스)은 같아도 양옆 축 폭이
// 다르면(캔들: 가격 축 + 오른쪽 S&P 대비 축, 거래량: '1,000만주' 축만) 그래프
// 영역 폭이 달라 막대가 캔들과 몇 칸씩 어긋나 보인다. 축 폭을 고정해 맞춘다.
const AX_L=60, AX_R=34;
function volChart(canvas, ohlc, labels, x0, x1, rightAxis=false){
 try{
  const vols = ohlc.map(r => r.length > 5 ? r[5] : 0);
  if(!vols.some(v => v > 0)) return null;      // 지수·환율은 거래량이 안 온다
  const col = r => r[4] >= r[1] ? UP : DOWN;
  const unitVol = v => v >= 1e8 ? (v/1e8).toFixed(1)+'억주'
                     : v >= 1e4 ? Math.round(v/1e4).toLocaleString()+'만주'
                     : Math.round(v).toLocaleString()+'주';
  // 거래량 급증(직전 20봉 평균의 VOL_SPIKE 배 이상)은 주황으로 칠한다 — 캔들 위 ◆ 와 같은 날
  const hot = vols.map((v,i)=>{ if(i<20) return false;
    let a=0; for(let k=i-20;k<i;k++) a+=vols[k]; a/=20;
    return a>0 && v>=a*VOL_SPIKE; });
  return new Chart(canvas,{type:'bar',
    data:{labels, datasets:[{label:'거래량', data:vols,
      backgroundColor: ohlc.map((r,i) => hot[i] ? '#f39c12' : col(r) + '88'),
      barPercentage:0.72, categoryPercentage:0.95, grouped:false}]},
    options:{responsive:true, maintainAspectRatio:false,
      interaction:{mode:'index', intersect:false},
      plugins:{legend:{display:false},
        tooltip:{callbacks:{title:i=>i[0].label,
                            label:c=>'거래량 ' + unitVol(c.parsed.y)}}},
      scales:{x:{min:x0, max:x1, ticks:{display:false}, grid:{display:false}},
              y:{beginAtZero:true, ticks:{font:{size:9}, maxTicksLimit:3,
                                          callback:v=>unitVol(v)},
                 grid:{color:'#e1e0d9'}, afterFit:s=>{s.width=AX_L;}},
              // 캔들에 오른쪽 축이 있으면 같은 폭의 빈 축을 둔다
              ...(rightAxis ? {yr:{position:'right', grid:{display:false},
                                   ticks:{display:false}, border:{display:false},
                                   afterFit:s=>{s.width=AX_R;}}} : {})}}});
 }catch(e){console.error('volChart:',e);return null;}
}

// 차트 하나가 실패해도(라이브러리 미로드 등) 표·카드는 계속 보여야 한다
function lineChart(canvas, series, {label='종가', withMA=true, unit='', color='#1a1a1a',
                                    hlc=null, bench=null, benchLabel='지수'}={}){
 try{
  const labels=series.map(p=>p[0]), vals=series.map(p=>p[1]);
  const ds=[{label, data:vals, borderColor:color, borderWidth:1.7,
             pointRadius:0, pointHitRadius:8, tension:0, order:1}];
  if(withMA) for(const [w,c] of MA) if(w>=20 && vals.length>w)
    ds.push({label:w+'일',data:ma(vals,w),borderColor:c,borderWidth:1,
             pointRadius:0,pointHitRadius:0,tension:0,order:2});

  // 일목균형표 구름대 — 텔레그램 차트와 같은 표준 설정(9/26/52, 26봉 선행).
  // 고저종이 있어야 그린다(한국 섹터 지수는 계산값이라 없다).
  if(hlc && hlc.length>78){
    const n=hlc.length, mid=(from,to)=>{let h=-Infinity,l=Infinity;
      for(let i=from;i<=to;i++){h=Math.max(h,hlc[i][1]);l=Math.min(l,hlc[i][2]);}
      return (h+l)/2;};
    const spanA=[], spanB=[];
    for(let i=0;i<n;i++){
      spanA.push(i>=25?(mid(i-8,i)+mid(i-25,i))/2:null);
      spanB.push(i>=51?mid(i-51,i):null);
    }
    const AHEAD=26, pad=Array(AHEAD).fill(null);
    let d=new Date(labels[labels.length-1]);
    for(let k=0;k<AHEAD;k++){
      do{ d=new Date(d.getTime()+86400000); }while(d.getUTCDay()===0||d.getUTCDay()===6);
      labels.push(d.toISOString().slice(0,10));
    }
    ds.push({label:'일목 구름대', data:pad.concat(spanA), borderColor:'transparent',
             pointRadius:0, pointHitRadius:0, tension:0, order:9,
             fill:{target:'+1', above:'rgba(227,73,72,.16)', below:'rgba(42,120,214,.16)'}});
    ds.push({label:'__spanB', data:pad.concat(spanB), borderColor:'transparent',
             pointRadius:0, pointHitRadius:0, tension:0, order:9, fill:false});
  }

  // 지수 대비 상대강도(우측 축) — 구간 시작을 100 으로 잡은 (종목/지수) 비율.
  // 절대 주가만 보면 시장이 밀어올린 것인지 섹터가 잘한 것인지 알 수 없다.
  let hasRS=false;
  if(bench && bench.length>30){
    const bm=new Map(bench);
    const rs=[]; let base=null;
    for(const [d0,v] of series){
      const b=bm.get(d0);
      if(b==null||!b){ rs.push(null); continue; }
      const r=v/b; if(base==null) base=r;
      rs.push(r/base*100);
    }
    if(base!=null && rs.filter(x=>x!=null).length>30){
      hasRS=true;
      ds.push({label:benchLabel+' 대비(우)', data:rs, borderColor:'#8e44ad',
               borderWidth:1.2, borderDash:[4,3], pointRadius:0, pointHitRadius:0,
               tension:0, yAxisID:'y2', order:3});
    }
  }

  const scales={x:{ticks:{maxTicksLimit:8,font:{size:10}},grid:{display:false}},
                y:{ticks:{font:{size:10},callback:v=>fmt(v,0)},grid:{color:'#e1e0d9'}}};
  if(hasRS) scales.y2={position:'right', grid:{display:false},
                       ticks:{font:{size:9}, color:'#8e44ad', callback:v=>fmt(v,0)}};
  return new Chart(canvas,{type:'line',data:{labels,datasets:ds},
    plugins:[crosshair(i=>vals[i]!=null?vals[i]:null)],options:{
    responsive:true,maintainAspectRatio:false,interaction:{mode:'index',intersect:false},
    plugins:{legend:{display:withMA,labels:{boxWidth:14,font:{size:10},
        filter:i=>i.text!=='__spanB'}},
      tooltip:{callbacks:{label:c=>{
        if(c.dataset.label==='__spanB'||c.dataset.label==='일목 구름대') return null;
        return c.parsed.y==null?null:c.dataset.label+': '+fmt(c.parsed.y)+
          (c.dataset.yAxisID==='y2'?'':unit);}}}},
    scales}});
 }catch(e){console.error('lineChart:',e);return null;}
}

// ---- 요약 카드 (스파크라인 + 클릭 → 2년 차트 모달)
function spark(series, chg){
  const pts=(series||[]).slice(-90);              // 최근 약 3개월
  if(pts.length<2) return '';
  const vs=pts.map(p=>p[1]), mn=Math.min(...vs), mx=Math.max(...vs), rg=(mx-mn)||1;
  const W=100, H=30, X=i=>(i/(vs.length-1)*W), Y=v=>(H-2-(v-mn)/rg*(H-4));
  const d=vs.map((v,i)=>`${i?'L':'M'}${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join('');
  // 끝점 마커는 찍지 않는다 — 좁은 스파크라인에서 점이 선을 덮어 마지막 구간의
  // 방향이 안 보였다. 현재값과 등락은 바로 위에 숫자로 있다.
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
    <path d="${d}" fill="none" stroke="${(chg??0)>=0?UP:DOWN}" stroke-width="1.3"
      vector-effect="non-scaling-stroke"/></svg>`;
}
const cards=document.getElementById('cards');
D.summary.forEach((s,i)=>{
  const el=document.createElement('div');el.className='card';
  el.innerHTML=`<div class="lb">${s.label}</div>
    <div class="v">${fmt(s.value, s.unit==='%'?(s.label.includes('국채')?3:2):s.unit==='bp'?1:s.unit==='원'?1:2)}${s.unit}</div>
    <div class="c ${cls(s.chg)}">${sgn(s.chg)}${s.chg_unit}</div>${spark(s.series,s.chg)}`;
  // 지수·환율은 ohlc 가 있어 캔들 + 일목균형표로 열리고, 금리는 라인으로 열린다
  if(s.series.length||s.ohlc.length) el.onclick=()=>openDlg(s.label,
    `${fmt(s.value)}${s.unit} (${sgn(s.chg)}${s.chg_unit})`, null, s.series,
    s.unit, '', s.ohlc, null, s.ohlc_m);
  cards.appendChild(el);
});

// ---- 섹터 막대 (호버 수치, 당일/기간 전환)
try{
  const PERIODS=[['d','당일',s=>s.chg_pct],['m1','1M',s=>s.returns.m1],
    ['m3','3M',s=>s.returns.m3],['m6','6M',s=>s.returns.m6],
    ['m12','12M',s=>s.returns.m12]];
  let barChart=null;
  function drawBar(key){
    const per=PERIODS.find(p=>p[0]===key);
    // 순서는 시가총액 순으로 고정한다(payload 순서 그대로). 기간을 바꿔도
    // 자리가 그대로라 어제 화면·다른 기간과 눈으로 대조할 수 있다.
    const secs=D.sectors;
    const vals=secs.map(s=>per[2](s));
    if(barChart)barChart.destroy();
    barChart=new Chart(document.getElementById('secbar'),{type:'bar',data:{
      labels:secs.map(s=>s.name+(s.symbol!==s.name?` (${s.symbol})`:'')),
      datasets:[{data:vals,
        backgroundColor:vals.map(v=>(v??0)>=0?UP:DOWN),borderRadius:3,
        maxBarThickness:26}]},
      options:{indexAxis:'y',responsive:true,maintainAspectRatio:false,
        plugins:{legend:{display:false},
          tooltip:{callbacks:{label:c=>`${per[1]} ${sgn(c.parsed.x)}%`}}},
        scales:{x:{ticks:{callback:v=>sgn(v)+'%',font:{size:10}},grid:{color:'#e1e0d9'}},
                y:{ticks:{font:{size:11}},grid:{display:false}}},
        onClick:(e,els)=>{if(els.length){const s=secs[els[0].index];
          document.getElementById('sec-'+s.symbol)?.scrollIntoView({behavior:'smooth'});}}}});
    document.querySelectorAll('#secbar-segs button').forEach(b=>
      b.classList.toggle('on',b.dataset.k===key));
  }
  const segs=document.getElementById('secbar-segs');
  PERIODS.forEach(([k,label])=>{
    const b=document.createElement('button');
    b.textContent=label;b.dataset.k=k;b.onclick=()=>drawBar(k);
    segs.appendChild(b);
  });
  drawBar('d');
}catch(e){console.error('secbar:',e);}

// ---- 섹터 2년 상대성과 (텔레그램 sectors_2y 와 같은 내용)
try{
  const usable=D.sectors.filter(s=>(s.series||[]).length>30);
  if(usable.length){
    // 성과 좋은 순으로 색을 배분해야 범례가 읽힌다
    const perf=s=>s.series[s.series.length-1][1]/s.series[0][1]*100;
    const sorted=[...usable].sort((a,b)=>perf(b)-perf(a));
    // 날짜 합집합으로 축을 맞춘다(섹터마다 거래일이 미묘하게 다르다)
    const allD=[...new Set(sorted.flatMap(s=>s.series.map(p=>p[0])))].sort();
    const hue=i=>`hsl(${Math.round(i*(360/sorted.length))},68%,45%)`;
    new Chart(document.getElementById('sectrend'),{type:'line',
      data:{labels:allD, datasets:sorted.map((s,i)=>{
        const m=new Map(s.series), base=s.series[0][1];
        return {label:`${s.name} ${fmt(perf(s),0)}`,
          data:allD.map(d=>m.has(d)?m.get(d)/base*100:null),
          borderColor:hue(i), borderWidth:1.35, pointRadius:0, pointHitRadius:6,
          tension:0, spanGaps:true};})},
      options:{responsive:true,maintainAspectRatio:false,
        interaction:{mode:'index',intersect:false},
        plugins:{legend:{position:'right',labels:{boxWidth:12,font:{size:10.5}}},
          tooltip:{callbacks:{label:c=>c.parsed.y==null?null:
            c.dataset.label.replace(/ [-\d.]+$/,'')+': '+fmt(c.parsed.y,1)}}},
        scales:{x:{ticks:{maxTicksLimit:8,font:{size:10}},grid:{display:false}},
                y:{ticks:{font:{size:10}},grid:{color:'#e1e0d9'}}}}});
  }
}catch(e){console.error('sectrend:',e);}

// ---- 외국인 수급 (한국판)
if(D.flows){
  document.getElementById('flows-sec').style.display='block';
  const fl=document.getElementById('flowlines');
  const toJo=v=>v==null?'–':(v>=0?'+':'')+(Math.abs(v)>=1e4?fmt(v/1e4,2)+'조':fmt(v,0)+'억');
  for(const [mkt,f] of Object.entries(D.flows)){
    const w=f.windows||{};
    const line=document.createElement('div');line.className='flowline';
    line.innerHTML=`<b>${mkt}</b><span><span class="t">당일</span> ${toJo((f.today||{})['외국인'])}</span>`+
      ['3M','6M','12M','24M'].filter(k=>w[k]!=null)
        .map(k=>`<span><span class="t">${k}</span> ${toJo(w[k])}</span>`).join('');
    fl.appendChild(line);
  }
  // 두 시장의 거래일이 미묘하게 달라 날짜 합집합에 맞춰 정렬한다
  const allDates=[...new Set(Object.values(D.flows)
    .flatMap(f=>f.foreign_cum.map(p=>p[0])))].sort();
  const dsets=[],colors=['#2a78d6','#eb6834'];let li=0;  // 시장별 고정 색(엔티티), 등락색 재사용 금지
  for(const [mkt,f] of Object.entries(D.flows)){
    if(!f.foreign_cum.length)continue;
    const m=new Map(f.foreign_cum);
    dsets.push({label:mkt,data:allDates.map(d=>m.has(d)?m.get(d)/1e4:null),
      borderColor:colors[li++%2],borderWidth:1.7,pointRadius:0,pointHitRadius:8,
      tension:0,spanGaps:true});
  }
  try{
  if(dsets.length) new Chart(document.getElementById('flowchart'),{type:'line',
    data:{labels:allDates,datasets:dsets},options:{responsive:true,maintainAspectRatio:false,
      interaction:{mode:'index',intersect:false},
      plugins:{legend:{labels:{boxWidth:14,font:{size:11}}},
        tooltip:{callbacks:{label:c=>c.parsed.y==null?null:
          c.dataset.label+': '+(c.parsed.y>=0?'+':'')+fmt(c.parsed.y,2)+'조'}},
        title:{display:true,text:'외국인 누적 순매수 2년 (조원)',align:'start',
               font:{size:13,weight:'bold'},color:'#1a1a1a'}},
      scales:{x:{ticks:{maxTicksLimit:8,font:{size:10}},grid:{display:false}},
              y:{ticks:{font:{size:10}},grid:{color:'#e1e0d9'}}}}});
  }catch(e){console.error('flowchart:',e);}
}

// ---- 섹터 상세
const spans=r=>['m1','m3','m6','m12'].map((k,i)=>
  r[k]==null?'':`${['1M','3M','6M','12M'][i]} ${sgn(r[k])}`).filter(Boolean).join('  ');
const secWrap=document.getElementById('sectors');
D.sectors.forEach(s=>{
  const div=document.createElement('div');div.className='panel';div.id='sec-'+s.symbol;
  // 시총 상위와 주도주는 뽑은 기준이 아예 다르다. 한 표에 섞어 놓으면
  // 주도주가 시총 순위 뒤에 붙은 것처럼 읽히므로 구분선으로 갈라 놓는다.
  const grp=t=>`<tr class="grp"><td colspan="5">${t}</td></tr>`;
  let opened=false;
  // 스크리닝(추세·반등)은 관심종목 카드에서만 보여준다. 섹터 표에도 넣으면
  // 같은 종목이 한 페이지에 두 번 나오고, 시총 상위 표가 길어져 읽기 어렵다.
  // 데이터 자체는 s.holdings 에 남는다 — 관심종목 카드가 여기서 찾아 쓴다.
  const SCREENED=['trend','rebound','early'];
  const rows=s.holdings.filter(h=>!SCREENED.includes(h.pick)).map((h,i)=>{
    let head=i===0?grp('시가총액 상위'):'';
    if(h.pick&&!opened){opened=true; head=grp('주도주 · 최근 3개월 상승률 상위');}
    const note=h.note?`<tr class="note-row"><td colspan="5">↳ ${h.note}
      ${h.note_url?` <a href="${h.note_url}" target="_blank" rel="noopener">기사</a>`:''}</td></tr>`:'';
    // 뽑힌 이유(관심종목 카드와 같은 형식) — 주도주 등 pick 이 붙은 줄만
    const why=h.why?`<tr class="note-row why"><td colspan="5">${h.why.split('\n').map((l,k)=>
      k===0?`<b>${l}</b>`:`· ${l}`).join('<br>')}</td></tr>`:'';
    const tag = h.pick==='momentum'
      ? {t:'시총 상위는 아니지만 최근 3개월 상승률이 높고 최근 한 달도 꺾이지 않은 종목',
         s:(h.returns.m3!=null?`3M ${sgn(h.returns.m3)}`:'주도주')}
      : (h.pick||h.pin) ? {t:'항상 표시하도록 지정한 종목', s:'관심'} : null;
    return head+`<tr class="stk${h.pick?' extra':''}" data-t="${h.ticker}">
      <td>${h.name} <span style="color:var(--sub);font-weight:400">${h.ticker}</span>${
        tag?`<span class="badge" title="${tag.t}">${tag.s}</span>`:''}</td>
      <td class="${cls(h.chg_pct)}">${sgn(h.chg_pct)}%</td>
      <td>${h.price==null?'–':(D.currency==='₩'?Math.round(h.price).toLocaleString()+'원':'$'+fmt(h.price))}</td>
      <td>${capF(h.market_cap,D.currency)}</td>
      <td style="color:var(--sub);font-size:12px">${spans(h.returns)}</td></tr>`+why+note;
  }).join('');
  div.innerHTML=`<div class="sechead">
      <b class="${cls(s.chg_pct)}">${s.chg_pct>=0?'▲':'▼'} ${s.name}${s.symbol!==s.name?` (${s.symbol})`:''} ${sgn(s.chg_pct)}%</b>
      <span class="spans">${spans(s.returns)}</span></div>
    <div class="secnote${s.note?'':' empty'}" title="${
      (s.note||'').replace(/"/g,'&quot;')}">${s.note?'💬 '+s.note:''}</div>
    <div class="chartbox mini">${s.series.length?`<canvas id="c-${s.symbol}"></canvas>`:''}</div>
    <div class="tablewrap"><table>
      <thead><tr><th>종목</th><th>등락<span class="unit">전일비</span></th>
        <th>주가</th><th>시총</th>
        <th>기간수익률<span class="unit">1·3·6·12개월 전 대비</span></th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
  secWrap.appendChild(div);
  // 텔레그램 섹터 차트와 같은 구성: 종가 + 이동평균 + 구름대 + 지수 대비 상대강도
  if(s.series.length) lineChart(document.getElementById('c-'+s.symbol), s.series,
    {withMA:true, color:'#0b0b0b', label:s.name, hlc:s.hlc,
     bench:(D.bench||{}).series, benchLabel:(D.bench||{}).label||'지수'});
  div.querySelectorAll('tr.stk').forEach(tr=>tr.onclick=()=>{
    const h=s.holdings.find(x=>x.ticker===tr.dataset.t);
    if(!h)return;
    const meta=[h.price!=null?(D.currency==='₩'?Math.round(h.price).toLocaleString()+'원':'$'+fmt(h.price)):null,
                capF(h.market_cap,D.currency)].filter(Boolean).join(' · ');
    openDlg(`${h.name} (${h.ticker})`,
      `${sgn(h.chg_pct)}%  ·  ${meta}`, h.returns, null,
      '', h.note?`↳ ${h.note}`:'', h.ohlc, h, h.ohlc_m);
  });
});

// ---- 실적 발표·컨콜 — 들고 있는 종목 중 최근에 발표했거나 곧 발표할 것.
// 숫자는 실적 캘린더(컨센서스 포함), 종목 데이터는 D.sectors 에서 찾아 쓴다.
// 어닝콜은 별도 일정표가 없다 — 미국 기업은 발표 당일에 콜을 하므로
// 같은 줄에 전문 링크를 달아 둔다.
(function(){
  const E = D.earnings || [];
  if(!E.length) return;
  const find = t => {
    for(const s of D.sectors){
      const h=(s.holdings||[]).find(x=>x.ticker===t);
      if(h) return h;
    }
    return null;
  };
  const rows = E.map(r => ({...r, h:find(r.ticker)})).filter(r => r.h);
  if(!rows.length) return;
  document.getElementById('earn-h').hidden = false;
  const nDone = rows.filter(r=>r.kind==='done').length;
  document.querySelector('#earn-h .hint').textContent =
    `— 발표 ${nDone}건 · 예정 ${rows.length-nDone}건`;

  const money = v => {
    if(v==null) return '–';
    const a=Math.abs(v);
    if(a>=1e12) return (v/1e12).toFixed(1)+'조달러';
    if(a>=1e8)  return Math.round(v/1e8).toLocaleString()+'억달러';
    return Math.round(v/1e6).toLocaleString()+'백만달러';
  };
  // 컨센서스 대비. 추정치가 0이거나 적자면 % 가 거짓말이 되므로 뺀다.
  const vs = (act,est) => (act==null||!est||est<=0) ? ''
    : `<span class="yoy ${cls(act/est-1)}">${sgn((act/est-1)*100)}%</span>`;
  const WD=['일','월','화','수','목','금','토'];
  const day = d => {
    const t=new Date(d+'T00:00:00Z');
    return isNaN(t) ? d : `${t.getUTCMonth()+1}/${t.getUTCDate()} (${WD[t.getUTCDay()]})`;
  };
  // 발표에 대한 반응. 장전 발표면 그날, 장후면 다음 거래일이 반응일이다.
  // 카드에 '등락' 만 적으면 그게 오늘 등락인지 발표 반응인지 알 수가 없다.
  const react = (h, r) => {
    const o = h.ohlc || [];
    if(!o.length || !r.date) return null;
    let i = o.findIndex(x => x[0] >= r.date);
    if(i < 0) return null;                   // 아직 캔들이 안 왔다
    if(r.when === '장후') i += 1;            // 장 끝난 뒤 발표 -> 다음 날이 반응
    if(i <= 0 || i >= o.length) return null; // 반응일이 아직 오지 않았다
    const prev = o[i-1][4], c = o[i][4];
    return prev ? (c/prev - 1) * 100 : null;
  };
  // 어닝콜 전문. 보고서 탭과 같은 주소 규칙을 쓴다.
  const call = h => {
    const lo=(h.ticker||'').toLowerCase();
    const ex=/nasdaq/i.test(h.exchange||'') ? 'nasdaq' : 'nyse';
    return `<a href="https://www.fool.com/quote/${ex}/${lo}/" target="_blank"
      rel="noopener" onclick="event.stopPropagation()">전문</a>`;
  };

  const div=document.createElement('div');
  div.className='panel';
  // 실적 시즌에는 3주 창에 수십 줄이 들어온다 — 카드가 화면을 통째로
  // 밀어내지 않게 높이를 묶고 안에서 넘긴다.
  div.innerHTML = `<div class="tablewrap" style="max-height:380px;overflow-y:auto">
    <table>
    <thead><tr><th>종목</th><th>시점</th>
      <th>매출<span class="unit">컨센서스 대비</span></th>
      <th>EPS<span class="unit">컨센서스 대비</span></th>
      <th>발표후<span class="unit">발표 직후 거래일 등락</span></th>
      <th>컨콜</th></tr></thead><tbody>${
    rows.map((r,i)=>{
      // 날짜가 바뀔 때마다 구분선. 예정은 하나로 묶는다 — 아직 숫자가 없어
      // 날짜별로 쪼개 봐야 읽을 것이 없다.
      const k = r.kind==='done' ? r.date : 'up';
      const prev = i ? (rows[i-1].kind==='done'?rows[i-1].date:'up') : null;
      const head = k!==prev
        ? `<tr class="grp"><td colspan="6">${
            r.kind==='done' ? day(r.date)+' 발표' : '발표 예정'}</td></tr>` : '';
      const h=r.h;
      const rx = r.kind==='done' ? react(h, r) : null;
      // 기사에서 뽑은 컨센 상회/하회 판정. 숫자가 안 와도 이건 뜰 수 있다.
      // 예정 줄에는 붙이지 않는다 — 아직 발표가 없었으니 판정도 없다.
      const v = r.kind==='done' ? (h.earn||'').trim() : '';
      const vk = /^상회/.test(v) ? 'up' : /^하회/.test(v) ? 'down' : '';
      return head+`<tr class="stk" data-t="${h.ticker}">
        <td>${h.name} <span style="color:var(--sub);font-weight:400">${h.ticker}</span>${
          v?`<span class="badge ${vk}">${v.split(/[\s—-]/)[0]}</span>`:''}</td>
        <td style="color:var(--sub);font-size:12px">${
          r.kind==='done' ? (r.when||'') : day(r.date)+(r.when?' '+r.when:'')}</td>
        <td>${money(r.rev)}${vs(r.rev,r.rev_est)}</td>
        <td>${r.eps==null?'–':fmt(r.eps,2)}${vs(r.eps,r.eps_est)}</td>
        <td class="${cls(rx)}">${rx==null?'–':sgn(rx)+'%'}</td>
        <td style="font-size:12px">${call(h)}</td></tr>`
        + (r.kind==='done' && (v || h.note)
            ? `<tr class="note-row"><td colspan="6">↳ ${v || h.note}${
                (v?h.earn_url:h.note_url)
                  ? ` <a href="${v?h.earn_url:h.note_url}" target="_blank" rel="noopener">기사</a>`
                  : ''}</td></tr>` : '');
    }).join('')}</tbody></table></div>
    <div class="sub" style="padding:8px 10px 2px">매출·EPS 옆 수치는 컨센서스 대비.
      '발표후' 는 장전 발표면 그날, 장후 발표면 다음 거래일의 종가 등락이다.
      종목 이름 옆 꼬리표와 ↳ 줄은 기사에서 읽은 컨센서스 상회·하회 판정이다.
      영업이익·순이익은 종목을 눌러 분기 실적 표에서 본다.</div>`;
  document.getElementById('earnwrap').appendChild(div);
  div.querySelectorAll('tr.stk').forEach(tr=>tr.onclick=()=>{
    const h=find(tr.dataset.t);
    if(!h) return;
    const meta=[h.price!=null?'$'+fmt(h.price):null,
                capF(h.market_cap,D.currency)].filter(Boolean).join(' · ');
    openDlg(`${h.name} (${h.ticker})`, `${sgn(h.chg_pct)}%  ·  ${meta}`,
            h.returns, null, '', h.note?`↳ ${h.note}`:'', h.ohlc, h, h.ohlc_m);
  });
})();

// ---- 관심종목 — 섹터 시총 상위 규칙에 안 걸리는 종목을 한곳에 모은다.
// 종목 데이터는 D.sectors 안에 이미 있으므로 티커로 찾아 쓴다(중복 저장 X).
(function(){
  const W = D.watch || [];
  if(!W.length) return;
  const find = t => {
    for(const s of D.sectors){
      const h = (s.holdings||[]).find(x => x.ticker === t);
      if(h) return {h, s};
    }
    return null;
  };
  const found = W.map(w => ({...find(w.ticker), sector: w.sector, kind: w.kind}))
                 .filter(x => x.h);
  if(!found.length) return;
  document.getElementById('watch-h').hidden = false;
  // 설명은 카드에 실제로 들어온 갈래로 쓴다. 미국·국내가 이 템플릿을 함께
  // 쓰는데 국내에는 손으로 지정한 목록도 추세·반등도 없다 — 고정 문구를
  // 박아 두면 한쪽에서 거짓말이 된다.
  const HINT={watch:'손으로 지정', early:'초동', trend:'추세', rebound:'반등'};
  const kinds=Object.keys(HINT).filter(k=>found.some(f=>f.kind===k));
  document.querySelector('#watch-h .hint').textContent =
    '— ' + kinds.map(k=>HINT[k]).join(' · ') + (kinds.length>1?' 순':'');
  const div = document.createElement('div');
  div.className = 'panel';
  const px = h => h.price == null ? '–'
      : (D.currency === '₩' ? Math.round(h.price).toLocaleString() + '원'
                            : '$' + fmt(h.price));
  const GRP = {watch:'늘 보는 종목 · 손으로 지정',
               early:'초동 · 아직 안 간 종목 (오늘 스크리닝)',
               trend:'추세 상승 · 오늘 스크리닝',
               rebound:'바닥 반등 · 오늘 스크리닝'};
  const TIP = {
    early:'돌파 직전 60봉이 1년 평균보다 조용했고(변동폭 1.1배 이하), 최근 30봉 안에 50일선을 되찾았으며, 최근 20봉 거래량이 직전 60봉의 1.3배 이상 붙은 종목. 3개월 등락률이 −10~+40% 구간이라 아직 크게 가지 않았다',
    trend:'종가가 50일선·200일선 위(정배열)이고 3개월 +20% 이상, 최근 한 달도 안 꺾인 종목',
    rebound:'1년 등락률이 마이너스라 아직 200일선 아래인데, 50일선을 되찾고 그 50일선이 상승 전환했으며 최근 거래량까지 늘어난 종목'};
  const BADGE = {early:'초동', trend:'추세', rebound:'반등'};
  div.innerHTML = `<div class="tablewrap"><table>
      <thead><tr><th>종목</th><th>섹터</th><th>등락<span class="unit">전일비</span></th>
      <th>주가</th><th>시총</th>
      <th>기간수익률<span class="unit">1·3·6·12개월 전 대비</span></th></tr></thead><tbody>${
      found.map(({h, sector, kind}, i) => {
        // 셋은 고른 기준이 아예 다르다. 구분선 없이 붙여 놓으면 고정 목록에
        // 오늘 뽑힌 종목이 슬쩍 섞인 것처럼 읽힌다.
        const head = (i===0 || found[i-1].kind!==kind)
          ? `<tr class="grp"><td colspan="6">${GRP[kind]||''}</td></tr>` : '';
        return head+`<tr class="stk${kind!=='watch'?' extra':''}" data-t="${h.ticker}">
        <td>${h.name} <span style="color:var(--sub);font-weight:400">${h.ticker}</span>${
          kind!=='watch'?`<span class="badge" title="${TIP[kind]}">${
            BADGE[kind]||''}</span>`:''}</td>
        <td style="color:var(--sub);font-size:12px">${sector}</td>
        <td class="${cls(h.chg_pct)}">${sgn(h.chg_pct)}%</td>
        <td>${px(h)}</td>
        <td>${capF(h.market_cap, D.currency)}</td>
        <td style="color:var(--sub);font-size:12px">${spans(h.returns)}</td></tr>`
        + (h.why ? `<tr class="note-row why"><td colspan="6">${h.why.split('\n').map((l,k)=>
            k===0 ? `<b>${l}</b>` : `· ${l}`).join('<br>')}</td></tr>` : '')
        + (h.note ? `<tr class="note-row"><td colspan="6">↳ ${h.note}${
            h.note_url ? ` <a href="${h.note_url}" target="_blank" rel="noopener">기사</a>` : ''
          }</td></tr>` : '');
      }).join('')}</tbody></table></div>`;
  document.getElementById('watchwrap').appendChild(div);
  div.querySelectorAll('tr.stk').forEach(tr => tr.onclick = () => {
    const f = found.find(x => x.h.ticker === tr.dataset.t);
    if(!f) return;
    const h = f.h;
    const meta = [h.price != null ? px(h) : null,
                  capF(h.market_cap, D.currency)].filter(Boolean).join(' · ');
    openDlg(`${h.name} (${h.ticker})`, `${sgn(h.chg_pct)}%  ·  ${meta}`,
            h.returns, null, '', [h.why ? h.why.split('\n')[0] : '', h.note ? `↳ ${h.note}` : '']
              .filter(Boolean).join('  '), h.ohlc, h, h.ohlc_m);
  });
})();

// ---- 상세 모달 (지수 차트와 같은 형식: 2년 + 이동평균)
let dlgChart=null, dlgVol=null;
// 캔들의 x 범위(프리셋·휠 줌)를 거래량 차트에 그대로 옮긴다.
function syncVol(){
  if(!dlgVol || !dlgChart) return;
  dlgVol.options.scales.x.min = dlgChart.options.scales.x.min;
  dlgVol.options.scales.x.max = dlgChart.options.scales.x.max;
  dlgVol.update('none');
}

// 드래그로 좌우 이동. 줌 플러그인의 pan 은 Hammer.js 가 함께 로드돼야 도는데
// 동봉본에는 없어서 pan:{enabled:true} 를 켜 둬도 드래그가 먹지 않았다
// (실측: 200px 를 끌어도 x 축 min/max 가 그대로였다). 의존성을 하나 더
// 늘리는 대신, 휠 줌이 하는 일과 같게 x 축 범위만 직접 옮긴다.
function enablePan(chart, limit, after){
  const cv=chart.canvas;
  cv.style.cursor='grab';
  let from=null;
  const grab=(cx)=>{
    const sc=chart.scales.x;
    if(!sc) return;
    from={x:cx, min:sc.min, max:sc.max,
          // 1px 를 끌 때 몇 봉이 움직이는가 — 확대할수록 조금씩 움직인다
          per:(sc.max-sc.min)/Math.max(1, sc.width)};
    cv.style.cursor='grabbing';
  };
  const drag=(cx)=>{
    if(!from) return;
    const d=(cx-from.x)*from.per;            // 오른쪽으로 끌면 과거로 간다
    let lo=from.min-d, hi=from.max-d;
    const span=hi-lo;
    if(lo<0){ lo=0; hi=span; }               // 양 끝에서는 더 안 밀린다
    if(hi>limit){ hi=limit; lo=limit-span; }
    chart.options.scales.x.min=lo; chart.options.scales.x.max=hi;
    chart.update('none');
    if(after) after();
  };
  const drop=()=>{ if(!from) return; from=null; cv.style.cursor='grab'; };

  const onDown=e=>{ if(e.button===0){ grab(e.clientX); e.preventDefault(); } };
  const onMove=e=>drag(e.clientX);
  const onTouchStart=e=>{ if(e.touches.length===1) grab(e.touches[0].clientX); };
  const onTouchMove=e=>{
    if(!from || e.touches.length!==1) return;
    // 세로로 긁는 건 페이지 스크롤로 넘긴다 — 차트가 스크롤을 잡아먹으면
    // 휴대폰에서 페이지가 막힌다.
    e.preventDefault();
    drag(e.touches[0].clientX);
  };
  cv.addEventListener('mousedown', onDown);
  window.addEventListener('mousemove', onMove);
  window.addEventListener('mouseup', drop);
  cv.addEventListener('touchstart', onTouchStart, {passive:true});
  cv.addEventListener('touchmove', onTouchMove, {passive:false});
  window.addEventListener('touchend', drop);
  // 캔버스는 모달을 다시 열어도 같은 것을 재사용한다. 차트를 새로 그릴 때
  // 이전 핸들러를 떼지 않으면 겹쳐 쌓여 한 번 끌 때 여러 번 움직인다.
  chart.__offPan=()=>{
    cv.removeEventListener('mousedown', onDown);
    window.removeEventListener('mousemove', onMove);
    window.removeEventListener('mouseup', drop);
    cv.removeEventListener('touchstart', onTouchStart);
    cv.removeEventListener('touchmove', onTouchMove);
    window.removeEventListener('touchend', drop);
  };
}
// 분기 실적 표 — 매출·영업이익·순이익을 조/억 단위로. 전년 동기가 있으면
// 매출 증감률을 함께 보여준다(직전 분기 대비는 계절성 탓에 오해를 부른다).
function aboutHtml(h){
  const p=h.profile||{};
  // 한글로 다시 쓴 개요가 있으면 그걸 쓴다. 없으면 원문 요약으로 물러선다
  // (미국은 그게 영문이라 읽기 나쁘지만, 아예 비는 것보다는 낫다).
  const body=p.summary_ko || p.summary;
  if(!body) return '<div class="about"><p>기업 개요가 없습니다.</p></div>';
  const meta=[p.industry, p.employees?`임직원 ${p.employees.toLocaleString()}명`:''
    ].filter(Boolean).join(' · ');
  // 개요는 줄바꿈으로 끊어 온다(무엇을 파는가 / 부문 / 고객 / 본사·설립).
  // 한 덩어리로 붙여 놓으면 어디까지가 한 얘기인지 읽히지 않는다.
  // 아직 새로 안 쓴 종목은 한 줄로 오므로 그때는 문단 하나가 된다.
  const lines = body.split('\n').map(x=>x.trim()).filter(Boolean);
  const inner = lines.length > 1
    ? `<ul class="blist">${lines.map(x=>`<li>${x}</li>`).join('')}</ul>`
    : `<p>${body}</p>`;
  return `<div class="about"><div class="lb">기업 개요</div>
    ${inner}${meta?`<div class="sub">${meta}</div>`:''}</div>`;
}

// 실적 표. 분기와 연간이 같은 모양이라 한 함수로 찍는다. 증감률은 분기면
// 4칸 전(전년 동기), 연간이면 1칸 전과 견준다 — 분기를 직전 분기와 견주면
// 계절성 탓에 오해를 부른다.
// 방금 발표했지만 아직 재무 데이터에 안 들어온 분기.
// 야후 fundamentals 는 10-Q 가 올라온 뒤에 갱신되는데, 실적 발표와 제출
// 사이가 보통 2~4주라 실적 시즌에는 표가 한 분기 늦게 보인다. 그 칸을
// 실적 캘린더의 발표치(매출·EPS)로 미리 채운다 — 영업이익·순이익은
// 캘린더에 없어 비운다.
function provQuarter(h){
  const qs=h.quarters||[];
  // SEC 실적 보도자료에서 읽은 최근 분기가 있으면 그게 가장 정확하다 —
  // 매출뿐 아니라 영업이익·순이익(GAAP·조정)까지 다 있다.
  const pa=h.prov_adj;
  if(pa && pa.end && (!qs.length || pa.end > qs[qs.length-1].date)){
    const ann=(D.earnings||[]).find(r=>r.ticker===h.ticker && r.kind==='done');
    return {date:pa.end, revenue:pa.revenue, op:pa.op_gaap, net:pa.net_gaap,
            op_adj:pa.op_adj, net_adj:pa.net_adj, eps_adj:pa.eps_adj,
            prov:true, announced:ann?ann.date:'', src:'sec'};
  }
  const e=(D.earnings||[]).find(r=>r.ticker===h.ticker && r.kind==='done'
                                   && (r.rev!=null || r.eps!=null));
  if(!e) return null;
  if(!qs.length) return null;
  const last=qs[qs.length-1].date;
  // 발표일이 마지막 분기말보다 35일 넘게 뒤여야 '아직 안 들어온 분기' 다
  // (그만큼 안 지났으면 캘린더가 가리키는 분기가 이미 표에 있는 것이다).
  // 130일을 넘으면 표가 두 분기 이상 밀린 것이라 어느 분기인지 못 맞힌다 —
  // 그때는 칸을 지어내지 않고 비워 둔다.
  const gap=(new Date(e.date+'T00:00:00Z') - new Date(last+'T00:00:00Z'))/86400000;
  if(!(gap>35 && gap<130)) return null;
  // 발표가 분기말 뒤 35일을 넘겨 나오는 회사도 있다(디즈니 48일). 그 발표가
  // 이미 표의 마지막 분기 것이면 같은 숫자를 다음 분기로 또 붙이게 된다
  // (실측: 9/30 분기 실적이 '12/30 잠정'으로 한 번 더 찍혔다). 매출이 마지막
  // 분기와 같거나(±1%), SEC 실적 발표일이 이 발표를 마지막 분기 것이라고
  // 하면 새 분기가 아니다.
  const lq=qs[qs.length-1];
  if(e.rev!=null && lq.revenue && Math.abs(e.rev/lq.revenue-1)<0.01) return null;
  const sec=(h.earn_dates||[]).find(x=>x.q && Math.abs((new Date(x.d)-new Date(e.date))/86400000)<=3);
  if(sec && Math.abs((new Date(sec.q)-new Date(last))/86400000)<=20) return null;
  const d=new Date(last+'T00:00:00Z'), day=d.getUTCDate();
  d.setUTCDate(1); d.setUTCMonth(d.getUTCMonth()+3);
  const lastDay=new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth()+1, 0)).getUTCDate();
  d.setUTCDate(Math.min(day, lastDay));           // 분기말이 월말이 아닌 회사도 있다
  // 분기가 끝나기 전에 그 분기 실적이 나올 수는 없다. 발표일이 다음 분기말
  // 이전이면 그 발표는 이미 표에 있는 분기 것이다 — 이게 근본 조건이다
  // (디즈니: 11/17 발표를 '12/30 분기 잠정'으로 붙였다). 52주 회계연도의
  // 며칠 어긋남은 5일까지 봐준다.
  if((new Date(e.date+'T00:00:00Z') - d)/86400000 < -5) return null;
  return {date:d.toISOString().slice(0,10), revenue:e.rev, op:null, net:null,
          eps:e.eps, prov:true, announced:e.date};
}

// 영업이익·순이익을 조정(Non-GAAP)으로 볼지 GAAP 으로 볼지. 미국 시장은
// 조정치로 이야기하므로 기본은 조정이다. 회사가 조정치를 내지 않은 칸(애플·
// 은행처럼 GAAP 만 쓰는 곳, 6-K 를 내는 외국 회사)은 GAAP 값을 쓰고 'G' 를 단다.
let FIN_BASIS='adj';
function finHtml(rows, annual, prov){
  const cur=D.currency;
  if(prov && !annual) rows=(rows||[]).concat([prov]);
  if(!rows||!rows.length)
    return `<div class="about"><p>${annual?'연간':'분기'} 실적이 없습니다.</p></div>`;
  const back=annual?1:4;
  const hasAdj=D.market!=='kr' && rows.some(q=>q.op_adj!=null || q.net_adj!=null);
  const adj=hasAdj && FIN_BASIS==='adj';
  // 칸 값과 그 값의 기준. 조정 보기인데 조정치가 없으면 GAAP 로 물러선다.
  const pick=(q,k)=>{
    if(adj && (k==='op'||k==='net')){
      const a=q[k+'_adj'];
      if(a!=null) return {v:a, b:'adj'};
      return {v:q[k], b:'gaap'};
    }
    return {v:q[k], b:'gaap'};
  };
  // 기준 값이 적자면 증감률이 거짓말이 된다(-100 -> +50 이 '-150%' 로 찍힌다).
  // 기준이 흑자이고, 두 칸이 같은 기준(조정끼리·GAAP 끼리)일 때만 센다.
  const yoy=(i,k)=>{const q=rows[i-back]; if(!q) return null;
    const a=pick(rows[i],k), b=pick(q,k);
    return a.b===b.b && b.v>0 && a.v!=null ? (a.v/b.v-1)*100 : null;};
  const U=finUnit(rows.flatMap(q=>[q.revenue,pick(q,'op').v,pick(q,'net').v]),cur);
  const cells=k=>rows.map((q,i)=>{
    const {v,b}=pick(q,k), g=yoy(i,k);
    const mark = adj && (k==='op'||k==='net') && b==='gaap' && v!=null
      ? '<sup class="gmark" title="회사가 조정치를 내지 않아 GAAP 값">G</sup>' : '';
    return `<td${q.prov?' class="prov"':''}>${v==null?'–':fmt(v/U.d,U.p)}${mark}${
      g!=null?`<span class="yoy ${cls(g)}">${sgn(g)}%</span>`:''}</td>`;}).join('');
  const lab = D.market==='kr' ? ''
    : adj ? '<span class="unit">조정(Non-GAAP)</span>' : '<span class="unit">GAAP</span>';
  const toggle = hasAdj ? `<span class="basis">${
      [['adj','조정'],['gaap','GAAP']].map(([k,n])=>
        `<button data-basis="${k}" class="${FIN_BASIS===k?'on':''}">${n}</button>`).join('')}</span>` : '';
  const epsRow = adj && rows.some(q=>q.eps_adj!=null)
    ? `<tr><th>EPS<span class="unit">조정</span></th>${rows.map(q=>
        `<td${q.prov?' class="prov"':''}>${q.eps_adj==null?'–':fmt(q.eps_adj,2)}</td>`).join('')}</tr>` : '';
  const note = D.market==='kr' ? ''
    : hasAdj
      ? (adj ? ' · 영업이익·순이익은 회사 실적 발표문의 조정(Non-GAAP) 수치, G 는 조정치가 없어 GAAP 값'
             : ' · 회계 기준(GAAP) 수치 — 인수 무형자산 상각·구조조정비 등이 포함된다')
      : ' · GAAP 기준(회사가 조정치를 내지 않거나 발표문을 받지 못함)';
  return `<div class="about finbox"><div class="lb">최근 ${rows.length}개 ${
      annual?'연간':'분기'} 실적 <span
      style="color:var(--muted);font-weight:400">(단위: ${U.u})</span>${toggle}</div>
    <div class="tablewrap"><table class="fin">
      <thead><tr><th>항목</th>${rows.map(q=>
        `<th${q.prov?' class="prov"':''}>${q.date}${q.prov?'<br>잠정':''}</th>`
        ).join('')}</tr></thead>
      <tbody>
        <tr><th>매출</th>${cells('revenue')}</tr>
        <tr><th>영업이익${lab}</th>${cells('op')}</tr>
        <tr><th>순이익${lab}</th>${cells('net')}</tr>
        ${epsRow}
      </tbody></table></div>
    <div class="sub">옆 수치는 ${annual?'전년':'전년 동기(4분기 전)'} 대비 증감률${note}${
      prov&&!annual&&prov.src!=='sec'?` · '잠정' 칸은 ${prov.announced} 발표치다 — 10-Q 가 올라오기
      전이라 재무 데이터에는 아직 없고, 영업이익·순이익은 발표문에서 받지 못한다`:''}${
      prov&&!annual&&prov.src==='sec'?` · '잠정' 칸은 SEC 에 올라온 실적 보도자료 수치다(10-Q 전)`:''
      }</div></div>`;
}

// 컨콜 탭 — 전문을 받아 미리 요약해 둔 것을 편다(전문 링크는 보고서 탭).
// 요약이 없는 종목은 왜 없는지 적는다 — 빈 탭만 보이면 고장인 줄 안다.
function callHtml(h){
  const c = (D.calls||{})[h.ticker];
  if(!c) return `<div class="about"><p>어닝콜 요약이 아직 없습니다. 전문이
    올라오면(보통 콜 다음 날) 다음 브리핑에서 요약합니다.</p>
    <div class="sub">주도주·관심종목과 최근 실적을 발표한 종목을 요약합니다.</div></div>`;
  const esc = t => (t||'').replace(/[&<>]/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[m]));
  // 사실·배경·해석을 칸으로 나눈다 — 회사를 따라가지 않던 사람도 '그게 왜
  // 중요한지' 가 읽히게. 지난 양식(제목+본문, 문+답)으로 쓴 글도 그대로 편다.
  const tag = (label, txt, cls='') => txt
    ? `<div class="ctx ${cls}"><span class="lab">${label}</span>${esc(txt)}</div>` : '';
  const it = c.intro || {};
  const intro = (it.what || (it.drivers||[]).length)
    ? `<h4>들어가기 전에</h4>${it.what?`<p class="lead">${esc(it.what)}</p>`:''}${
        (it.drivers||[]).length?`<div class="drv"><span class="lab">실적을 움직이는 변수</span><ul>${
          it.drivers.map(x=>`<li>${esc(x)}</li>`).join('')}</ul></div>`:''}` : '';
  const cm = (c.comments||[]).map(x =>
    `<div class="it"><b>${esc(x.head)}</b>${x.body?`<p>${esc(x.body)}</p>`:''}${
      tag('배경', x.context)}</div>`).join('');
  const qa = (c.qa||[]).map((x,i) =>
    `<div class="qa"><div class="q"><span class="no">Q${i+1}</span>${esc(x.q)}${
      x.who?` <span class="who">— ${esc(x.who)}</span>`:''}</div>`
    + `<div class="a">${esc(x.a)}</div>${tag('배경', x.context)}${tag('해석', x.note, 'note')}</div>`).join('');
  const terms = (c.terms||[]).length
    ? `<h4>용어</h4><dl class="terms">${c.terms.map(x=>
        `<dt>${esc(x.t)}</dt><dd>${esc(x.d)}</dd>`).join('')}</dl>` : '';
  const unv = (c.unverified||[]).length
    ? `<h4>확인 안 된 것</h4><ul class="unv">${c.unverified.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>` : '';
  return `<div class="about call">
    <div class="lb">${esc(c.quarter||'')} 어닝콜 요약</div>
    ${intro}
    ${cm?`<h4>▶️ 주요 코멘트</h4>${cm}`:''}
    ${qa?`<h4>▶️ 주요 Q&amp;A ${(c.qa||[]).length}문항</h4>${qa}`:''}
    ${terms}${unv}
    <div class="sub">${esc(c.date||'')} 전문을 요약한 것이다. 배경은 콜 안의 발언에서
      찾은 것이고, 해석은 요약자의 판단이다.
      <a href="${c.url||'#'}" target="_blank" rel="noopener">전문 보기</a></div></div>`;
}

// 보고서 탭 — 볼 곳을 한자리에 모아 고르게 한다. 긁어 오는 게 아니라
// 링크만 만든다(수집도 API 키도 필요 없고, 상대 사이트가 바뀌어도 페이지가
// 깨지지 않는다). 주소를 지어내지 않으려고 형식이 확실한 것만 넣었다.
function linksHtml(h){
  const nm=encodeURIComponent(h.name||''), t=encodeURIComponent(h.ticker||'');
  const a=(href,ic,label,note)=>`<a href="${href}" target="_blank" rel="noopener">`
    +`<span class="ic">${ic}</span><span>${label}</span>`
    +(note?`<span class="sub2">${note}</span>`:'')+'</a>';
  if(D.currency==='₩'){
    const c=(h.ticker||'').replace(/\..*$/,'');      // 야후 접미사(.KS/.KQ)는 뗀다
    return `<div class="dlinks">
      <div><h4>공시</h4>
        ${a('https://dart.fss.or.kr/','🗂','DART 전자공시','금감원 · 회사명으로 검색')}
        ${a(`https://finance.naver.com/item/news.naver?code=${c}`,'📢','뉴스·공시',`네이버 · ${c}`)}
      </div>
      <div><h4>종목</h4>
        ${a(`https://finance.naver.com/item/main.naver?code=${c}`,'📈','네이버 금융',c)}
        ${a(`https://m.stock.naver.com/domestic/stock/${c}/total`,'📱','네이버 금융(모바일)',c)}
      </div></div>`;
  }
  const lo=(h.ticker||'').toLowerCase();
  const ed=(type,label,ic,note)=>a(
    'https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&company='+nm
    +'&type='+type+'&dateb=&owner=include&count=20', ic, label, note);
  return `<div class="dlinks">
    <div><h4>공시 (SEC EDGAR)</h4>
      ${ed('10-','정기보고서 10-Q·10-K','📄','회사명 검색')}
      ${ed('8-K','8-K','📢','실적발표·수시공시')}
      ${ed('','전체 공시 목록','🗂','회사명 검색')}
    </div>
    <div><h4>리서치</h4>
      ${a(`https://finance.yahoo.com/quote/${t}/analysis`,'📊','애널리스트 추정치','야후 · EPS·매출 컨센서스')}
      ${a(`https://stockanalysis.com/stocks/${lo}/financials/`,'🏢','재무제표','StockAnalysis · 분기·연간')}
      ${a(`https://stockanalysis.com/stocks/${lo}/forecast/`,'🏦','목표주가·전망','StockAnalysis')}
    </div>
    <div><h4>어닝콜 전문</h4>
      ${a(`https://www.fool.com/quote/${/nasdaq/i.test(h.exchange||'')?'nasdaq':'nyse'}/${lo}/`,
          '🎙','어닝콜 전문','Motley Fool · 로그인 없이 열림')}
      ${a(`https://seekingalpha.com/symbol/${t}/earnings/transcripts`,
          '🗣','어닝콜 목록','Seeking Alpha · 가입이 필요할 수 있음')}
      ${a(`https://roic.ai/quote/${t}`,'📝','전문·재무','roic.ai')}
    </div>
    <div><h4>시세</h4>
      ${a(`https://finance.yahoo.com/quote/${t}`,'📈','야후 파이낸스',h.ticker||'')}
    </div></div>`;
}

// 탭 전환. 한 번에 한 판만 보여준다.
function showPane(p){
  document.querySelectorAll('#dlg-tabs button').forEach(b=>
    b.className = b.dataset.p===p ? 'on' : '');
  document.querySelectorAll('#dlg .pane').forEach(el=>
    el.className = 'pane' + (el.id==='p-'+p ? ' on' : ''));
}
document.querySelectorAll('#dlg-tabs button').forEach(b=>
  b.onclick=()=>showPane(b.dataset.p));

// 실적 표의 조정/GAAP 전환. 대화상자 안 어디서 눌러도 지금 열린 종목 표를 다시 그린다.
let FIN_DRAW=null;
document.addEventListener('click', ev=>{
  const b=ev.target.closest && ev.target.closest('.basis button');
  if(!b) return;
  FIN_BASIS=b.dataset.basis;
  if(FIN_DRAW) FIN_DRAW();
});

function openDlg(title, meta, rets, series, unit='', sub='', ohlc=null, about=null, ohlcM=null){
  document.getElementById('dlg-title').textContent=title;
  document.getElementById('dlg-meta').textContent=meta+(sub?'  '+sub:'');
  // 종목이면 탭을 쓰고, 지수·환율처럼 상세가 없으면 차트만 남긴다.
  document.getElementById('dlg-tabs').hidden = !about;
  const more=document.getElementById('dlg-more');
  if(about){
    const prov=provQuarter(about);
    const drawFin=()=>{
      const fin=finHtml(about.quarters, false, prov);
      document.getElementById('p-fin').innerHTML = fin;
      document.getElementById('p-year').innerHTML = finHtml(about.annuals, true);
      more.innerHTML = aboutHtml(about) + fin;
    };
    FIN_DRAW=drawFin;
    document.getElementById('p-about').innerHTML = aboutHtml(about);
    document.getElementById('p-call').innerHTML  = callHtml(about);
    document.getElementById('p-doc').innerHTML   = linksHtml(about);
    drawFin();
  } else { more.innerHTML=''; }
  showPane('chart');
  document.getElementById('dlg-rets').innerHTML=rets?
    ['m1','m3','m6','m12'].map((k,i)=>rets[k]==null?'':
      `<div><span>${['1M','3M','6M','12M'][i]}</span> <b class="${cls(rets[k])}">${sgn(rets[k])}%</b></div>`)
      .filter(Boolean).join(''):'';
  const dlg=document.getElementById('dlg');dlg.showModal();
  if(dlgChart){dlgChart.destroy();dlgChart=null;}
  const cv=document.getElementById('dlg-chart'), segs=document.getElementById('dlg-segs');
  const volCv=document.getElementById('dlg-vol'), volBox=document.getElementById('dlg-volbox');
  if(dlgVol){dlgVol.destroy();dlgVol=null;}
  volBox.hidden = true;
  segs.innerHTML='';
  { const f=document.getElementById('dlg-fit'); f.hidden=true; f.innerHTML=''; }
  if(ohlc&&ohlc.length){         // 개별 종목: 캔들 + 봉 단위 전환 + 줌
    // 일봉은 실려 온 2년치 그대로, 주봉은 그걸 브라우저에서 묶어 만든다.
    // 월봉만 따로 실려 온다(10년치) — 2년을 묶으면 24봉뿐이라 일목균형표가
    // 아예 안 나온다. 월봉이 안 왔으면 일봉을 묶어 쓴다(짧아도 없는 것보다 낫다).
    // 주봉은 따로 실려 온 3년 반치(ohlc_w)를 쓴다 — 일목 구름이 2년 전체에
    // 이어진다. 안 왔으면 일봉을 묶는다(앞쪽 1년 반은 구름이 빈다).
    const wk=(about&&about.ohlc_w&&about.ohlc_w.length>=80)?about.ohlc_w:aggBars(ohlc,'w');
    const bars={d:ohlc, w:wk,
                m:(ohlcM&&ohlcM.length)?ohlcM:aggBars(ohlc,'m')};
    // 기본 표시 구간(봉 수). 일봉은 최근 6개월만 보여야 봉이 뭉개지지 않고,
    // 주봉·월봉은 전체를 보는 것이 그 단위를 쓰는 이유다.
    // 주봉은 최근 2년(104봉)을 먼저 보여 준다 — 그 앞 1년 반은 구름 계산용이다
    const SPAN={d:126, w:(about&&about.ohlc_w&&about.ohlc_w.length>=80)?104:0, m:0};
    let curTf='d';
    const draw=tf=>{
      curTf=tf;
      if(dlgChart){if(dlgChart.__offPan)dlgChart.__offPan();dlgChart.destroy();dlgChart=null;}
      if(dlgVol){dlgVol.destroy();dlgVol=null;}
      const rows=bars[tf]||[];
      dlgChart=candleChart(cv, rows, {unit, span:SPAN[tf]||null, tf,
        earn:(about&&about.earn_dates)||[], ticker:(about&&about.ticker)||'', rs:!!about});
      // 거래량은 아래에 별도 차트로. 라벨·x범위를 캔들과 공유해 세로로 맞춘다.
      dlgVol = dlgChart ? volChart(volCv, rows, dlgChart.data.labels,
                                   dlgChart.options.scales.x.min,
                                   dlgChart.options.scales.x.max,
                                   !!dlgChart.options.scales.y2) : null;
      volBox.hidden = !dlgVol;
      if(dlgChart) enablePan(dlgChart, dlgChart.data.labels.length-1, syncVol);
      segs.querySelectorAll('button[data-tf]').forEach(b=>
        b.classList.toggle('on', b.dataset.tf===tf));
    };
    ['d','w','m'].forEach(tf=>{
      if(!(bars[tf]||[]).length) return;
      const b=document.createElement('button');
      b.textContent=TF_NAME[tf]; b.dataset.tf=tf; b.onclick=()=>draw(tf);
      segs.appendChild(b);
    });
    // 이 종목에 잘 맞은 신호. 사람이 크로스를 고른 적이 없으면 그 조합으로 시작한다.
    const st=fitStats(ohlc), fit=document.getElementById('dlg-fit');
    fit.innerHTML=fitHtml(st); fit.hidden=!st;
    if(st && !CROSS_USER && st.bestPair) CROSS=st.bestPair;
    else if(!CROSS_USER) CROSS='20·60';
    // 크로스 조합 고르기(일봉 전용). 고르면 지금 보는 봉 단위로 다시 그린다.
    const xl=document.createElement('span');
    xl.style.cssText='margin-left:10px;color:var(--muted);font-size:11.5px';
    xl.textContent='크로스';
    segs.appendChild(xl);
    [...Object.keys(CROSS_SETS),'끄기'].forEach(k=>{
      const b=document.createElement('button');
      b.textContent=k+(st&&st.bestPair===k?' ★':''); b.dataset.cross=k;
      b.classList.toggle('on', CROSS===k || (k==='끄기' && !CROSS_SETS[CROSS]));
      b.onclick=()=>{
        CROSS=k; CROSS_USER=true;
        segs.querySelectorAll('button[data-cross]').forEach(x=>
          x.classList.toggle('on', x.dataset.cross===k));
        draw(curTf);
      };
      segs.appendChild(b);
    });
    const hint=document.createElement('span');
    hint.style.cssText='margin-left:8px;color:var(--muted);font-size:11.5px';
    hint.textContent='휠: 확대·축소 · 드래그: 이동';
    segs.appendChild(hint);
    draw('d');                                 // 버튼을 만든 뒤에 그려야 표시가 붙는다
  } else if(series&&series.length){ // 지수·금리·환율: 2년 라인 + 이동평균
    dlgChart=lineChart(cv, series, {unit});
  }
}
document.getElementById('dlg').onclick=e=>{
  if(e.target.id==='dlg')e.target.close();};
</script>
</body></html>
"""
