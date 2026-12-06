"""한국 증시 데이터 수집.

미국판(sources.py)과 같은 구조지만 종목·섹터·통화가 다르다.
야후가 한국 종목을 `005930.KS` 형태로 지원해 시세·시가총액·히스토리를
같은 방식으로 받을 수 있다(실측 확인).

섹터는 GICS 가 아니라 국내 리서치에서 실제로 쓰는 테마로 나눈다.
네이버 업종(79개)은 GICS 세분류라 '담배'에 KT&G 한 종목만 있는 식이라 쓸 수 없고,
GICS 11개로 묶으면 반도체가 '기술'에 묻혀 국내 시장의 체감과 어긋난다.
"""
from __future__ import annotations

import datetime as dt
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import urllib3

import kr_universe

from sources import (RETURN_WINDOWS, TIMEOUT, UA, VERIFY, _return_at, _trim,
                     EARLY_N, EARLY_PRESELECT, MONTHLY_RANGE, _early_score, weekly_candles,
                     _vol_surge, fetch_quotes, mom_score, monthly_candles,
                     pct_change, yahoo_candles,
                     yahoo_ohlc, yahoo_series)

if not VERIFY:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

INDICES = [("^KS11", "코스피"), ("^KQ11", "코스닥")]

POOL_TOP = 20        # 테마별로 지수에 넣을 종목 수(시가총액 상위순)

_POOLS = None


def get_pools():
    """테마 -> 종목코드. 업종 분류와 테마 ETF 에서 만든다(kr_universe)."""
    global _POOLS
    if _POOLS is None:
        try:
            _POOLS = kr_universe.build_pools()
        except Exception as e:              # noqa: BLE001
            print(f"[kr] 테마 구성 실패, 최소 구성으로 진행: {type(e).__name__}: {e}")
            _POOLS = {"반도체": list(kr_universe.SEMI_LARGE)}
        n = sum(len(v) for v in _POOLS.values())
        print(f"[kr] 테마 {len(_POOLS)}개 / 종목 {n}개로 브리핑을 만든다")
    return _POOLS

TOP_N = 5           # 텔레그램 캡션용(웹은 WEB_TOP_N 개까지 보여준다)
WEB_TOP_N = 10
# 네이버 금융이 Next.js 로 개편되어 종목 페이지 HTML 에서 사명·실적을 더는
# 긁을 수 없다(kr_universe 참고). 화면이 쓰는 JSON API 로 옮긴다.
NAVER_HDR = {**UA, "Referer": "https://m.stock.naver.com/",
             "Accept": "application/json, text/plain, */*"}
BASIC_URL = "https://m.stock.naver.com/api/stock/{code}/basic"
FIN_URL = "https://m.stock.naver.com/api/stock/{code}/finance/quarter"
# 연간은 같은 계열의 다른 경로다. 응답 모양이 분기와 같아 파서를 공유한다.
FIN_YEAR_URL = "https://m.stock.naver.com/api/stock/{code}/finance/annual"


def _api_json(url):
    """응답 JSON 객체, 실패하면 {}. 한 종목이 비어도 브리핑은 나간다."""
    try:
        r = requests.get(url, headers=NAVER_HDR, verify=VERIFY, timeout=TIMEOUT)
        if r.status_code != 200:
            return {}
        d = r.json()
    except Exception:                          # noqa: BLE001
        return {}
    return d if isinstance(d, dict) else {}


_SUFFIX_CACHE: dict[str, str] = {}


def _ys(code: str) -> str:
    """종목코드를 야후 심볼로.

    코스피는 .KS, 코스닥은 .KQ 다. 접미사가 틀리면 시가총액이 통째로 비므로
    (에코프로비엠·알테오젠 등 코스닥 종목이 0으로 잡혀 순위가 어긋났다)
    한 번 확인한 결과를 캐시해 쓴다.
    """
    return f"{code}{_SUFFIX_CACHE.get(code, '.KS')}"


def _resolve_suffixes(codes):
    """.KS 로 시가총액이 안 나오는 종목은 .KQ 로 다시 확인해 캐시에 남긴다."""
    first = fetch_quotes([f"{c}.KS" for c in codes])
    unknown = [c for c in codes if not (first.get(f"{c}.KS") or {}).get("market_cap")]
    if not unknown:
        return first
    second = fetch_quotes([f"{c}.KQ" for c in unknown])
    for c in unknown:
        if (second.get(f"{c}.KQ") or {}).get("market_cap"):
            _SUFFIX_CACHE[c] = ".KQ"
    merged = dict(first)
    merged.update(second)
    return merged


def _page(url, timeout=TIMEOUT):
    """네이버 페이지 본문. 인코딩이 페이지마다 달라 둘 다 시도한다."""
    r = requests.get(url, headers=NAVER_HDR, verify=VERIFY, timeout=timeout)
    for enc in ("utf-8", "euc-kr"):
        try:
            return r.content.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def stock_name(code: str) -> str:
    """한글 사명. 업종 목록을 받을 때 이미 채워 뒀으면 그걸 쓴다."""
    return (kr_universe.NAMES.get(code)
            or _api_json(BASIC_URL.format(code=code)).get("stockName")
            or code)



FIN_WANT = {"매출액": "revenue", "영업이익": "op", "당기순이익": "net"}
KR_QUARTERS = 5
KR_ANNUALS = 5


def _quarters(code):
    """최근 5개 분기 실적. [{date, revenue, op, net}, ...]

    financeInfo.trTitleList 가 분기 열을 시간순으로 주고(key·표시·컨센서스
    여부), rowList 가 항목별 값을 그 key 로 물고 있다.

        trTitleList: [{"isConsensus":"N","title":"2026.06.","key":"202606"}, ...]
        rowList:     [{"title":"매출액","columns":{"202606":{"value":"1,714,995"}}}, ...]

    isConsensus 가 "Y" 인 열은 실적이 아니라 증권사 추정치다 — 실적으로
    보여주면 안 되므로 버린다. 값 단위는 억원이고, 화면에서 조·억으로
    다시 표기한다.
    """
    return _fin_rows(FIN_URL.format(code=code))[-KR_QUARTERS:]


def _fin_rows(url):
    """실적 표 한 벌. 분기·연간이 같은 응답 모양이라 URL 만 갈아 끼운다."""
    info = _api_json(url).get("financeInfo") or {}
    titles = [t for t in (info.get("trTitleList") or [])
              if t.get("isConsensus") != "Y" and t.get("key")]
    if not titles:
        return []
    rows = {}
    for r in info.get("rowList") or []:
        key = FIN_WANT.get((r.get("title") or "").strip())
        if key:
            rows[key] = r.get("columns") or {}

    out = []
    for t in titles:
        row = {"date": (t.get("title") or "").strip().rstrip(".")}
        for key, cols in rows.items():
            v = str((cols.get(t["key"]) or {}).get("value") or "").replace(",", "")
            try:
                row[key] = float(v) * 1e8      # 억원 -> 원
            except ValueError:
                row[key] = None
        if row.get("revenue") is not None:     # 값이 아직 없는 기간은 버린다
            out.append(row)
    return out


def _annuals(code):
    """최근 5개 연간 실적. 분기와 응답 모양이 같아 _fin_rows 를 함께 쓴다."""
    return _fin_rows(FIN_YEAR_URL.format(code=code))[-KR_ANNUALS:]



# 기업 개요(FnGuide)는 아직 HTML 이라 태그를 걷어내야 한다. 네이버 실적
# 파싱이 JSON 으로 옮겨가면서 같이 지웠다가 sectors 수집이 통째로
# NameError 로 죽었다(실측) — _text 를 쓰는 곳이 거기만이 아니었다.
TAG_RE = re.compile(r"<[^>]+>")


def _text(html):
    """태그·공백을 걷어낸 알맹이 글자."""
    return " ".join(TAG_RE.sub(" ", html).replace("\xa0", " ").split())


# 기업 개요는 종목 페이지에 없고 FnGuide(네이버 제휴) 쪽에 한글로 있다.
FNGUIDE_URL = ("https://navercomp.wisereport.co.kr/v2/company/c1010001.aspx"
               "?cmp_cd={code}&finGubun=MAIN&frq=1")
# 개요는 여러 문단이라 사이에 <br>·<span> 이 섞인다. 첫 '</' 까지만 잡으면
# 한 문장에서 끊긴다(실측: SK하이닉스가 76자에서 잘렸다). 블록 끝까지 잡는다.
CMP_RE = re.compile(r'cmp_comment[^>]*>(.*?)</(?:div|td|p|dd)\b', re.S)


# FnGuide 는 느리고 잘 죽는다. 기다려 주면 실행 시간이 통째로 늘어나므로
# (실측: 한국 수집이 23분을 넘겨 타임아웃 직전까지 갔다) 짧은 타임아웃에
# 전체 예산까지 둔다. 개요는 웹에만 쓰이므로 못 받으면 그 종목만 비운다.
FNGUIDE_TIMEOUT = 8
FNGUIDE_BUDGET = 120                           # 개요 수집 전체에 쓸 시간(초)


def _overview(code, deadline=None):
    """FnGuide 기업개요(한글). 실패하면 한 번만 더 시도하고 포기한다."""
    for _ in range(2):
        if deadline is not None and time.monotonic() > deadline:
            return ""
        try:
            m = CMP_RE.search(_page(FNGUIDE_URL.format(code=code),
                                    timeout=FNGUIDE_TIMEOUT))
        except Exception:                      # noqa: BLE001
            m = None
        if m:
            text = _text(m.group(1))
            if text:
                return _trim(text)
    return ""


def fetch_names(codes):
    with ThreadPoolExecutor(max_workers=8) as ex:
        return dict(zip(codes, ex.map(stock_name, codes)))


def fetch_company_info(codes):
    """{종목코드: {"profile": {...}, "quarters": [...]}}.

    사명과 분기 실적은 네이버 API 에서, 기업 개요는 FnGuide 에서 받는다.
    사명은 업종 목록을 받을 때 이미 채워져 있는 게 보통이라 대개 요청이
    한 번(실적)으로 끝난다.
    """
    def naver(code):
        info = {"name": code, "profile": {}, "quarters": [], "annuals": []}
        try:
            info["name"] = stock_name(code)
            info["quarters"] = _quarters(code)
            info["annuals"] = _annuals(code)
        except Exception:                      # noqa: BLE001
            pass
        return code, info

    # 사명·실적(네이버)과 개요(FnGuide)를 따로 돈다. 한 함수에 묶어 돌리면
    # 느린 FnGuide 에 맞춘 동시성이 네이버 요청에도 걸려 전체가 느려진다.
    with ThreadPoolExecutor(max_workers=8) as ex:
        out = dict(ex.map(naver, codes))

    # FnGuide 는 동시 요청이 몰리면 빈 응답을 준다(실측: 4종목 중 3종목 개요 누락).
    deadline = time.monotonic() + FNGUIDE_BUDGET
    with ThreadPoolExecutor(max_workers=4) as ex:
        for code, summary in zip(codes, ex.map(lambda c: _overview(c, deadline), codes)):
            if summary:
                out[code]["profile"] = {"summary": summary}
    gota = sum(1 for v in out.values() if v.get("annuals"))
    got = sum(1 for v in out.values() if v.get("quarters"))
    desc = sum(1 for v in out.values() if (v.get("profile") or {}).get("summary"))
    # 연간 건수를 같이 찍는다. 네이버 연간 경로(finance/annual)는 분기에서
    # 미뤄 짐작한 것이라, 0 으로 나오면 경로가 틀렸다는 뜻이다.
    print(f"[kr] 분기 실적 {got}/{len(codes)}종목, 연간 실적 {gota}/{len(codes)}종목, "
          f"기업 개요 {desc}/{len(codes)}종목")
    if got and not gota:
        print("::warning::[kr] 연간 실적이 0건 — FIN_YEAR_URL 경로를 확인해야 한다")
    return out


def fetch_indices():
    out = {}
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = {ex.submit(yahoo_candles, sym): (sym, name) for sym, name in INDICES}
        for f, (sym, name) in futs.items():
            try:
                o = f.result()
            except Exception as e:             # noqa: BLE001
                print(f"[kr] 지수 {name} 실패: {type(e).__name__}")
                continue
            s = [(r[0], r[4]) for r in o]
            out[name] = {"series": s, "ohlc": o, "ohlc_m": monthly_candles(sym),
                         "last": s[-1][1], "chg_pct": pct_change(s),
                         "returns": {k: _return_at(s, d) for k, d in RETURN_WINDOWS}}
    return out


MOM_MIN_CAP = 5_000e8   # 주도주 후보 시가총액 하한(5,000억) — 잡주를 막는다
MOM_N = 2               # 테마당 주도주 자리 수
MOM_PRESELECT = 12      # 50일선 이격으로 좁힐 테마당 후보 수(미국판과 같은 구조)
# 미국판과 같은 이유로 12자리를 반씩 나눈다. 전부 이격 순으로 채우면 막
# 올라타기 시작한 종목이 점수를 받아보지도 못하고 잘린다(sources.py 참고).
MOM_PRESELECT_VOL = 6


def _row(code, quotes, info, rets, pick=None):
    """종목 한 줄. 시세가 없으면 None(표에서 뺀다)."""
    q = quotes.get(_ys(code)) or {}
    if q.get("price") is None:
        return None
    r = rets.get(_ys(code)) or {}
    i = info.get(code) or {}
    # 네이버가 막히면 개별 종목 페이지도 같이 죽어 사명이 통째로 빈다.
    # 그때는 유니버스 캐시에 남아 있는 사명을 쓴다 — 표에 종목코드만
    # 늘어서는 것보다 낫다.
    row = {"ticker": code,
           "name": i.get("name") or kr_universe.NAMES.get(code) or code,
           "price": q.get("price"), "market_cap": q.get("market_cap"),
           "chg_pct": q.get("chg_pct"),
           "chg_52w": q.get("chg_52w"), "vs_200d": q.get("vs_200d"),
           "returns": r.get("returns", {}), "series": r.get("series", []),
           "ohlc": r.get("ohlc", []), "ohlc_m": r.get("ohlc_m", []),
           "ohlc_w": r.get("ohlc_w", []),
           "profile": i.get("profile") or {}, "quarters": i.get("quarters") or [],
           "annuals": i.get("annuals") or []}
    if pick:
        row["pick"] = pick
    return row


def _preselect(full_pools, pools, quotes):
    """주도주 후보를 테마당 MOM_PRESELECT 개로 좁힌다.

    최종 기준은 3개월 등락률인데 그건 시계열을 받아야 나온다. 테마 풀은
    200종목이 넘는 곳도 있어 전부 받을 수는 없으므로, 시세 요약에 들어 있는
    50일선 이격으로 '최근 오르고 있는 쪽'만 남긴다. 최종 선별은 _rank_extras.
    """
    out = {}
    for theme, pool in full_pools.items():
        shown = set(pools.get(theme, [])[:WEB_TOP_N])
        cands = []
        for c in pool:
            if c in shown:
                continue
            q = quotes.get(_ys(c)) or {}
            if (q.get("market_cap") or 0) < MOM_MIN_CAP:
                continue
            if q.get("vs_50d") is None or q["vs_50d"] <= 0:
                continue
            cands.append((q["vs_50d"], _vol_surge(q), c))
        # 절반은 이격 순(이미 주도주인 종목을 후보에 남긴다), 절반은 거래량이
        # 막 붙은 순. 미국판 pick_extras 와 같은 구조다.
        by_ext = sorted(cands, key=lambda t: -t[0])[:MOM_PRESELECT - MOM_PRESELECT_VOL]
        by_vol = sorted((t for t in cands if t[1] is not None),
                        key=lambda t: -t[1])[:MOM_PRESELECT_VOL]
        picked, seen = [], set()
        for _, _, c in by_ext + by_vol:
            if c not in seen:
                seen.add(c)
                picked.append(c)
        if picked:
            out[theme] = picked
    return out


def _early_preselect(full_pools, quotes, taken):
    """초동 후보를 전 시장에서 EARLY_PRESELECT 개. [(테마, 종목코드), ...]

    테마마다 자리를 주지 않는 이유는 미국판과 같다 — 아무도 안 움직인
    테마에까지 억지로 종목을 앉히게 된다. 줄 세우는 기준은 '50일선 이격이
    작은 순'이다. 가장 많이 거르는 조건이 '막 돌파했는가'라서, 거래량이나
    이격이 큰 순으로 세우면 통과할 종목이 후보에 들어오지도 못한다
    (미국판에서 실측으로 확인했다. sources._screen_preselect 주석 참고).
    """
    cands = []
    for theme, pool in full_pools.items():
        for c in pool:
            if c in taken:
                continue
            q = quotes.get(_ys(c)) or {}
            v50 = q.get("vs_50d")
            if v50 is None or v50 <= 0:
                continue
            if (q.get("market_cap") or 0) < MOM_MIN_CAP:
                continue
            sg = _vol_surge(q)
            if sg is None or sg < 1.0:         # 거래량이 줄고 있으면 뺀다
                continue
            cands.append((v50, theme, c))
    cands.sort(key=lambda t: t[0])             # 이격이 작은 순
    return [(t, c) for _, t, c in cands[:EARLY_PRESELECT]]


def _rank_extras(cands, rets):
    """후보 중 3개월 등락률 상위 MOM_N 개. 자격 미달이면 자리를 비운다."""
    out = {}
    for theme, codes in cands.items():
        scored = [(s, c) for c in codes
                  if (s := mom_score((rets.get(_ys(c)) or {}).get("returns")))
                  is not None]
        scored.sort(reverse=True)
        if scored:
            out[theme] = [c for _, c in scored[:MOM_N]]
    return out


def fetch_sectors_and_holdings():
    """테마별 시가총액 상위 5종목과, 그 시총 가중 등락률로 만든 섹터 지표.

    한국은 미국의 SPDR 처럼 테마별 ETF 보유종목 공시가 일관되지 않아,
    후보 풀에서 시총 상위를 골라 직접 집계한다.
    """
    full_pools = get_pools()
    codes = sorted({c for pool in full_pools.values() for c in pool})
    quotes = _resolve_suffixes(codes)          # 코스피/코스닥 접미사 확정
    pools = full_pools

    # 테마마다 시가총액 상위 POOL_TOP 개만 쓴다. 금액 하한으로 자르면
    # 테마별 종목 수가 들쭉날쭉해져 지수 간 비교가 어렵다.
    def cap(c):
        return (quotes.get(_ys(c)) or {}).get("market_cap") or 0

    def weight(theme, c):
        """지수 가중치. ETF 로 정의된 테마는 ETF 구성비중, 나머지는 시가총액."""
        w = kr_universe.ETF_WEIGHTS.get(theme)
        return w.get(c, 0.0) if w else cap(c)

    pools = {t: sorted([c for c in cs if cap(c) > 0],
                       key=lambda c: weight(t, c), reverse=True)[:POOL_TOP]
             for t, cs in pools.items()}
    pools = {t: cs for t, cs in pools.items() if cs}

    # 시총 상위 5 밖의 주도주 후보. 후보는 상위 20으로 자르기 전의 테마 전체에서
    # 고른다(업종 풀은 200종목이 넘는 테마도 있어, 시총으로 자르면 급등 중형주가
    # 구조적으로 사라진다). 최종 선별은 시계열을 받은 뒤 3개월 등락률로 한다.
    cands = _preselect(full_pools, pools, quotes)

    # 초동 후보. 표에 이미 나오는 종목은 뺀다(주도주 후보는 남겨둔다 —
    # 테마당 2자리뿐이라 대부분은 주도주로 안 뽑히고, 그중에 초동이 있다).
    shown = {c for cs in pools.values() for c in cs[:WEB_TOP_N]}
    early_cands = _early_preselect(full_pools, quotes, shown)

    hist_codes = {c for cs in pools.values() for c in cs}
    hist_codes |= {c for cs in cands.values() for c in cs}
    hist_codes |= {c for _, c in early_cands}
    name_codes = {c for cs in pools.values() for c in cs[:WEB_TOP_N]}

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_rets = ex.submit(_fetch_returns, [_ys(c) for c in sorted(hist_codes)])
        f_info = ex.submit(fetch_company_info, sorted(name_codes))
    info, rets = f_info.result(), f_rets.result()

    extras = _rank_extras(cands, rets)

    # 초동. 주도주로 이미 뽑힌 종목은 뺀다 — 같은 종목이 한 페이지에 두 번
    # 나오면 자리만 먹는다. 점수는 거래량 배수(sources._early_score).
    picked = {c for cs in extras.values() for c in cs} | shown
    scored = []
    for theme, c in early_cands:
        if c in picked:
            continue
        d = rets.get(_ys(c)) or {}
        sc = _early_score(d.get("returns"), d.get("ohlc"))
        if sc is not None:
            scored.append((sc, theme, c))
    scored.sort(key=lambda t: -t[0])
    early = {}
    for _, theme, c in scored[:EARLY_N]:
        early.setdefault(theme, []).append(c)

    # 최종 선정된 주도주·초동의 사명·개요·실적은 여기서 마저 받는다
    # (후보 전체를 받으면 낭비다)
    info.update(fetch_company_info(sorted(
        {c for cs in extras.values() for c in cs}
        | {c for cs in early.values() for c in cs})))

    sectors, holdings = [], {}
    for theme, pool in pools.items():
        rows = [r for r in (_row(c, quotes, info, rets) for c in pool) if r]
        if not rows:
            continue
        for r in rows:
            r["weight"] = weight(theme, r["ticker"])
        # 지수 가중치와 같은 순서로 보여준다(ETF 테마는 구성비중, 그 외 시총)
        rows.sort(key=lambda r: r["weight"], reverse=True)
        # 메시지에는 상위 5종목 + 주도주. 상위 5의 자리는 그대로 두고 뒤에 붙인다.
        holdings[theme] = rows[:WEB_TOP_N] + [
            r for r in (_row(c, quotes, info, rets, pick="momentum")
                        for c in extras.get(theme, [])) if r] + [
            r for r in (_row(c, quotes, info, rets, pick="early")
                        for c in early.get(theme, [])) if r]

        # 섹터 지표·차트는 테마 전체(후보 풀)를 시총가중해 만든다.
        # 상위 5개만 쓰면 소부장(12종목)처럼 저변이 넓은 테마의 대표성이 떨어진다.
        wsum = sum(r["weight"] for r in rows)
        chg = (sum((r.get("chg_pct") or 0) * r["weight"] for r in rows) / wsum
               if wsum else 0.0)
        sec_ret = {}
        for k, _ in RETURN_WINDOWS:
            vals = [(r["returns"].get(k), r["weight"]) for r in rows
                    if (r.get("returns") or {}).get(k) is not None]
            if vals:
                tw = sum(w for _, w in vals)
                sec_ret[k] = sum(v * w for v, w in vals) / tw if tw else None
        sectors.append({"symbol": theme, "name": theme, "chg_pct": chg,
                        "returns": sec_ret, "series": None,
                        "members": rows, "member_count": len(rows),
                        "cap_sum": sum((r.get("market_cap") or 0) for r in rows)})

    # 시가총액 큰 순으로 고정. 등락률 순으로 두면 순서가 매일 바뀌어
    # 어제 화면과 대조하기 어렵다(반도체 → 전기전자 → … 로 자리가 고정된다).
    sectors.sort(key=lambda s: s.get("cap_sum") or 0, reverse=True)
    return sectors, holdings


def attach_benchmarks(sectors, holdings, indices):
    """종목마다 자기가 속한 시장 지수를 기준으로 붙인다.

    코스닥 종목을 코스피와 비교하면 상대수익률이 왜곡된다(두 지수의 등락 폭이
    다르다). 섹터 헤더는 구성종목의 시총 비중대로 두 지수를 섞어 쓴다 —
    반도체 소부장·로봇처럼 코스닥이 주류인 테마가 있기 때문이다.
    """
    kospi = (indices.get("코스피") or {}).get("returns") or {}
    kosdaq = (indices.get("코스닥") or {}).get("returns") or {}
    if not kospi:
        return

    for theme, rows in holdings.items():
        for h in rows:
            h["bench"] = kosdaq if _SUFFIX_CACHE.get(h["ticker"]) == ".KQ" else kospi

        kq_w = sum((h.get("market_cap") or 0) for h in rows if h.get("bench") is kosdaq)
        total = sum((h.get("market_cap") or 0) for h in rows) or 1
        ratio = kq_w / total
        blended = {}
        for k in set(kospi) | set(kosdaq):
            a, b = kospi.get(k), kosdaq.get(k)
            if a is None or b is None:
                blended[k] = a if b is None else b
            else:
                blended[k] = a * (1 - ratio) + b * ratio
        for s in sectors:
            if s["symbol"] == theme:
                s["bench"] = blended


def _fetch_returns(symbols):
    """{sym: {"returns", "series", "ohlc", "ohlc_m"}}. 웹 대시보드 종목 상세는 이
    OHLC 로 캔들차트를 그린다 — 수익률 계산에 어차피 받는 것을 버리지 않는다.

    월봉은 따로 받는다. 주봉은 브라우저가 일봉을 묶어 만들지만(2년 = 104봉)
    월봉은 2년이 24봉뿐이라 일목균형표가 아예 안 나온다. 미국판과 같은 이유·
    같은 방식이다(sources.fetch_returns 참고)."""
    def one(sym):
        try:
            o = yahoo_candles(sym, rng="2y")
        except Exception:                      # noqa: BLE001
            return sym, {"returns": {}, "series": [], "ohlc": [], "ohlc_m": []}
        try:
            m = yahoo_candles(sym, rng=MONTHLY_RANGE, interval="1mo")
        except Exception:                      # noqa: BLE001
            m = []                             # 월봉만 비고 일봉·주봉은 그대로 나간다
        s = [(r[0], r[4]) for r in o]
        return sym, {"returns": {k: _return_at(s, d) for k, d in RETURN_WINDOWS},
                     "series": s, "ohlc": o, "ohlc_m": m,
                     "ohlc_w": weekly_candles(sym, o)}

    with ThreadPoolExecutor(max_workers=10) as ex:
        return dict(ex.map(one, symbols))


def sector_series(theme: str, members) -> list:
    """섹터 차트용 2개년 시계열. 테마 전체를 시총 가중해 지수처럼 만든다.

    한국은 미국의 SPDR 같은 테마 ETF 가 일관되게 없어 직접 만든다.
    가중치는 오늘의 시가총액을 2년 내내 고정 적용한 근사치다(실제 지수는
    정기적으로 재조정한다). 구간 시작을 100 으로 놓는다.
    """
    rows = members if isinstance(members, list) else (members.get(theme) or [])
    series_list = []
    # _fetch_returns 가 이미 받아둔 시계열을 재사용하고, 없을 때만 다시 받는다
    with ThreadPoolExecutor(max_workers=5) as ex:
        fetched = ex.map(
            lambda x: x.get("series") or _safe_series(_ys(x["ticker"])), rows)
        for r, s in zip(rows, fetched):
            if s:
                series_list.append((r.get("weight") or r.get("market_cap") or 1, s))
    if not series_list:
        return []

    # 지수는 공통 거래일 교집합으로 만드는데, 상장 2년 미만 종목이 하나라도
    # 있으면 차트 전체가 그 종목의 상장일부터로 잘린다(조선·기계가
    # 2024년 상장한 HD현대마린솔루션 때문에 1년 남짓만 그려졌다).
    # 창 시작보다 90일 넘게 늦게 시작하는 종목은 지수에서 뺀다.
    window_start = min(s[0][0] for _, s in series_list)
    kept = [(w, s) for w, s in series_list
            if (s[0][0] - window_start).days <= 90]
    if len(kept) < len(series_list):
        print(f"[kr] {theme}: 시계열 짧은 {len(series_list) - len(kept)}종목은 "
              f"지수에서 제외(차트 창 보존)")
    series_list = kept or series_list

    common = set(d for _, s in series_list for d, _ in s)
    for _, s in series_list:
        common &= {d for d, _ in s}
    if not common:
        return []
    dates = sorted(common)
    base = {}
    for w, s in series_list:
        m = dict(s)
        base[id(s)] = m[dates[0]]
    out = []
    tw = sum(w for w, _ in series_list)
    for d in dates:
        v = sum(w * (dict(s)[d] / base[id(s)]) for w, s in series_list) / tw
        out.append((d, v * 100.0))
    return out


FLOW_URL = ("https://finance.naver.com/sise/investorDealTrendDay.naver"
            "?bizdate={d}&sosok={sosok}")
FLOW_MARKETS = (("01", "코스피"), ("02", "코스닥"))
ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def _num(s):
    s = s.replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _flow_page(sosok: str, bizdate: str):
    """한 페이지(약 20 영업일)의 [날짜, 개인, 외국인, 기관] 목록."""
    r = requests.get(FLOW_URL.format(d=bizdate, sosok=sosok),
                     headers=NAVER_HDR, verify=VERIFY, timeout=TIMEOUT)
    for enc in ("euc-kr", "utf-8"):
        try:
            text = r.content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return []

    out = []
    for raw in ROW_RE.findall(text):
        cells = [re.sub(r"<[^>]+>", "", c).strip().replace("\xa0", "")
                 for c in CELL_RE.findall(raw)]
        cells = [c for c in cells if c]
        if len(cells) < 4 or not re.match(r"\d\d\.\d\d\.\d\d$", cells[0]):
            continue
        y, m, d = (int(x) for x in cells[0].split("."))
        vals = [_num(c) for c in cells[1:4]]        # 개인, 외국인, 기관
        if any(v is None for v in vals):
            continue
        out.append((dt.date(2000 + y, m, d), vals))
    return out


# 시황 문장에 쓰는 기간 누적 창. 달력일 기준(3M=91일 등)으로 자른다.
FLOW_WINDOWS = (("3M", 91), ("6M", 182), ("12M", 365), ("24M", 730))


def fetch_flows():
    """당일·YTD·기간별(3M/6M/12M/24M) 누적 순매수(억원)와 외국인 24개월
    누적 시계열. 개인·외국인·기관.

    네이버는 한 페이지에 약 20 영업일만 보여주므로 bizdate 를 거슬러 올리며
    24개월 전까지 모은다. 시황 문장의 기간 누적과 외국인 누적 차트가
    모두 이 데이터에서 나온다.
    """
    today = dt.date.today()
    start = today - dt.timedelta(days=FLOW_WINDOWS[-1][1])
    jan1 = dt.date(today.year, 1, 1)
    out = {}
    for sosok, label in FLOW_MARKETS:
        seen, cursor = {}, today
        for _ in range(40):                     # 40페이지면 800 영업일, 24개월이면 충분
            try:
                page = _flow_page(sosok, cursor.strftime("%Y%m%d"))
            except Exception as e:              # noqa: BLE001
                print(f"[kr] 수급 {label} 실패: {type(e).__name__}")
                break
            if not page:
                break
            for d, vals in page:
                seen.setdefault(d, vals)
            oldest = min(d for d, _ in page)
            if oldest <= start:
                break
            cursor = oldest - dt.timedelta(days=1)

        if not seen:
            continue
        latest = max(seen)
        coverage = min(seen)
        keys = ("개인", "외국인", "기관")

        def cum_since(cut):
            acc = [0.0, 0.0, 0.0]
            for d, vals in seen.items():
                if d >= cut:
                    for i in range(3):
                        acc[i] += vals[i]
            return dict(zip(keys, acc))

        # 데이터가 창의 시작까지 닿지 않으면 그 창은 None — 부분 누적을
        # 온전한 누적처럼 보여주는 것보다 빼는 편이 낫다. (7일 여유는 휴장 감안)
        windows = {}
        for k, days in FLOW_WINDOWS:
            cut = latest - dt.timedelta(days=days)
            windows[k] = (cum_since(cut)
                          if coverage <= cut + dt.timedelta(days=7) else None)

        # 외국인 24개월 누적 시계열(차트용). 오래된 날부터 누적해 나간다.
        foreign_cum, acc = [], 0.0
        for d in sorted(seen):
            if d < start:
                continue
            acc += seen[d][1]                   # [개인, 외국인, 기관] 중 외국인
            foreign_cum.append((d, acc))

        out[label] = {
            "date": latest,
            "today": dict(zip(keys, seen[latest])),
            "ytd": cum_since(jan1),
            "windows": windows,
            "foreign_cum": foreign_cum,
        }
    return out


def _safe_series(sym):
    try:
        return yahoo_series(sym, rng="2y")
    except Exception:                          # noqa: BLE001
        return []
