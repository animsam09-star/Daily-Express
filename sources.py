"""데이터 수집 — 전부 공개 소스. 각 함수는 (현재값, 전일대비, 2년 시계열)을 돌려준다.

소스 확정 근거(2026-07-28 실측):
  - 미국 지수/환율/섹터 : Yahoo chart API
  - 미국 국채 현재값     : CNBC(Tradeweb) — 소수 3자리, 샘플과 정확 일치
  - 미국 국채 2년 히스토리: 美 재무부 일별 CMT CSV
  - 국내 금리           : 네이버 금융 시장지표(일별시세, 페이지당 7행)
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import os
import re
from concurrent.futures import ThreadPoolExecutor

import requests
import urllib3

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
# 기본은 정상 검증(GitHub Actions). 사내 SSL 검사 프록시 뒤에서 개발할 때만
# SSL_VERIFY=0 으로 끈다.
VERIFY = os.environ.get("SSL_VERIFY", "1") != "0"
if not VERIFY:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
TIMEOUT = 25

INDICES = [("^DJI", "Dow"), ("^GSPC", "S&P500"), ("^IXIC", "Nasdaq")]

SECTORS = [
    ("XLK", "기술"), ("IGV", "소프트웨어"), ("XLC", "커뮤니케이션"),
    ("XLY", "경기소비재"), ("XLP", "필수소비재"), ("XLE", "에너지"),
    ("XLF", "금융"), ("XLV", "헬스케어"), ("XLI", "산업재"), ("XLB", "소재"),
    ("XLRE", "부동산"), ("XLU", "유틸리티"), ("NLR", "원자력"),
    ("ARKX", "우주"), ("ITA", "방산"),
]

# 원자력은 GICS 섹터가 아니라 세 곳에 흩어져 있다 — 원전 발전사(CEG·VST)는
# 유틸리티, 원자로·SMR(BWXT·OKLO·SMR)은 산업재/유틸리티, 우라늄(CCJ·LEU)만
# 에너지다. 그래서 에너지 카드를 아무리 봐도 원자력이 안 보인다.
# 별도 섹터로 세우되, SPDR 이 아니라서 SSGA 구성종목 파일이 없다. 지수·차트는
# NLR(VanEck 원자력 ETF)로 그리고 구성종목은 아래 목록으로 직접 관리한다.
# 순위는 다른 섹터와 똑같이 스크리너 시가총액으로 매긴다.
#
# 소프트웨어도 GICS 상으로는 기술(XLK) 안에 있는데, XLK 시총 상위는 반도체와
# 하드웨어가 차지한다(엔비디아·애플·브로드컴·AMD·시스코…). 그 결과 소프트웨어
# 대장주가 표에서 밀려, 세일즈포스·서비스나우·어도비·인튜이트를 관심종목에
# 손으로 끼워 넣어야 했다. 별도 섹터로 세워 그 우회를 없앤다.
# 지수·차트는 IGV(iShares 소프트웨어 ETF)로 그린다 — SPDR 이 아니라 SSGA
# 구성종목 파일이 없으므로 목록은 아래에서 직접 관리한다.
CURATED = {
    "IGV": {
        "MSFT": "Microsoft",             # 윈도우·오피스·애저
        "ANT": "Anthropic",              # AI 모델(Claude) — 나스닥 상장
        "ORCL": "Oracle",                # 데이터베이스·클라우드
        "SAP": "SAP",                    # 전사 자원관리(ERP)
        "CRM": "Salesforce",             # 고객관계관리(CRM)
        "NOW": "ServiceNow",             # 업무 자동화
        "INTU": "Intuit",                # 세무·회계
        "ADBE": "Adobe",                 # 크리에이티브·문서
        "PANW": "Palo Alto Networks",    # 보안
        "CRWD": "CrowdStrike",           # 엔드포인트 보안
        "SNPS": "Synopsys",              # 반도체 설계 소프트웨어(EDA)
        "CDNS": "Cadence Design",        # 반도체 설계 소프트웨어(EDA)
        "ADSK": "Autodesk",              # 설계·엔지니어링
        "WDAY": "Workday",               # 인사·재무
        "TEAM": "Atlassian",             # 개발 협업
        "DDOG": "Datadog",               # 관측·모니터링
        "SNOW": "Snowflake",             # 데이터 웨어하우스
        "MDB": "MongoDB",                # 데이터베이스
        "ZS": "Zscaler",                 # 보안(SASE)
        "NET": "Cloudflare",             # 엣지·보안
        "HUBS": "HubSpot",               # 마케팅·영업
        "FTNT": "Fortinet",              # 네트워크 보안
        "ANSS": "Ansys",                 # 시뮬레이션
    },
    "NLR": {
        "CEG": "Constellation Energy",   # 미국 최대 원전 운영사
        "VST": "Vistra",                 # 원전·가스 발전
        "TLN": "Talen Energy",           # 서스쿼해나 원전
        "CCJ": "Cameco",                 # 우라늄 채굴·정련
        "BWXT": "BWX Technologies",      # 원자로(해군·SMR)
        "OKLO": "Oklo",                  # 소형모듈원자로
        "SMR": "NuScale Power",          # 소형모듈원자로
        "LEU": "Centrus Energy",         # 농축우라늄(HALEU)
        "NNE": "Nano Nuclear Energy",    # 마이크로 원자로
        "UEC": "Uranium Energy",         # 우라늄 채굴
        "NXE": "NexGen Energy",          # 우라늄 개발
        "DNN": "Denison Mines",          # 우라늄 개발
    },
}

# 우주도 GICS 섹터가 아니다. 발사체·위성 제조는 산업재, 위성통신은
# 커뮤니케이션으로 흩어져 있고 그나마 시총이 작아 어느 쪽 상위 5에도 못 든다
# (실측: 로켓랩은 XLI 안에 있어도 GE·RTX·캐터필러에 밀려 표에 안 나온다).
# 지수·차트는 ARKX(ARK 우주탐사 ETF)로 그리고 목록은 아래에서 직접 관리한다.
#
# 대형 방산은 여기 섞지 않고 아래 ITA 섹터로 따로 세웠다. 시총 순으로 줄을
# 세우는데 보잉·RTX·록히드는 우주 전업 기업보다 한두 자릿수 크다 — 같은
# 카드에 두면 자리 10개를 방산이 다 먹고 로켓랩·AST 가 밀려난다.
CURATED["ARKX"] = {
    # SPCX(스페이스X)와 SPCE(버진갤럭틱)는 티커가 한 글자 차이다. 둘 다
    # 목록에 있으니 고칠 때 섞이지 않게 주의.
    "SPCX": "SpaceX",                # 2026-06 나스닥 상장. 발사체·스타링크
    "RKLB": "Rocket Lab",            # 발사체(일렉트론·뉴트론)·위성 제조
    "ASTS": "AST SpaceMobile",       # 위성↔스마트폰 직접통신
    "IRDM": "Iridium",               # 저궤도 위성통신
    "VSAT": "Viasat",                # 위성 광대역
    "SATS": "EchoStar",              # 위성통신·주파수
    "LUNR": "Intuitive Machines",    # 달 착륙선·우주 서비스
    "RDW": "Redwire",                # 우주 구조물·부품
    "PL": "Planet Labs",             # 지구관측 위성 영상
    "BKSY": "BlackSky",              # 지구관측·실시간 영상
    "SPIR": "Spire Global",          # 소형위성 데이터
    "SPCE": "Virgin Galactic",       # 준궤도 우주관광
    "VOYG": "Voyager Technologies",  # 상업 우주정거장 (2025 상장)
    "FLY": "Firefly Aerospace",      # 발사체·달 착륙선 (2025 상장)
}

# 방산도 GICS 로는 산업재 안이고, XLI 상위는 GE·캐터필러·유니온퍼시픽처럼
# 방산이 아닌 종목이 섞여 있어 방산만 따로 보기가 어렵다. 지수·차트는
# ITA(iShares 미국 항공우주·방산 ETF)로 그린다 — SPDR 이 아니라 SSGA
# 보유목록 파일이 없으므로 목록은 아래에서 직접 관리한다.
# 우주(ARKX)와 겹치지 않게 나눴다: 발사체·위성은 우주, 무기체계·항공기·
# 부품은 여기다. 무인기(AVAV·KTOS)는 방산 쪽으로 뒀다.
CURATED["ITA"] = {
    "GE": "GE Aerospace",            # 항공엔진
    "BA": "Boeing",                  # 민항기·방산·우주(ULA 절반)
    "RTX": "RTX",                    # 미사일·프랫앤휘트니 엔진
    "LMT": "Lockheed Martin",        # F-35·미사일·위성
    "TDG": "TransDigm",              # 항공 부품(애프터마켓)
    "NOC": "Northrop Grumman",       # B-21 폭격기·우주시스템
    "GD": "General Dynamics",        # 잠수함·전투차량·걸프스트림
    "HWM": "Howmet Aerospace",       # 항공 구조재·엔진 부품
    "LHX": "L3Harris",               # 전술통신·에어로젯 로켓다인
    "HEI": "HEICO",                  # 항공 부품·전자
    "TXT": "Textron",                # 벨 헬기·세스나
    "LDOS": "Leidos",                # 방산 IT·정보분석
    "CW": "Curtiss-Wright",          # 원자력·항공 구동장치
    "BAH": "Booz Allen Hamilton",    # 방산·정보기관 컨설팅
    "AVAV": "AeroVironment",         # 무인기·정밀타격
    "KTOS": "Kratos",                # 무인기·극초음속·로켓 추진
}

CURATED_SECTOR = {t: sym for sym, ts in CURATED.items() for t in ts}

# 옮겨 온 종목을 원래 섹터 표에서 뺄지. 소프트웨어는 빼야 한다 — 마이크로소프트·
# 오라클은 XLK 시총 상위라, 안 빼면 같은 종목이 기술과 소프트웨어 두 카드에
# 나란히 나온다. 원자력은 뺀 적이 없다: 컨스텔레이션·비스트라는 유틸리티
# 대장주이기도 해서 유틸리티 표에서 사라지면 그 표가 이상해진다.
CURATED_EXCLUSIVE = {"IGV"}
EXCLUDE_FROM_OTHERS = {t for t, sym in CURATED_SECTOR.items()
                       if sym in CURATED_EXCLUSIVE}


def _get(url: str, **kw) -> requests.Response:
    r = requests.get(url, headers=UA, verify=VERIFY, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


# ---------------------------------------------------------------- Yahoo
def yahoo_series(symbol: str, rng: str = "2y"):
    """일별 종가 시계열 [(date, close), ...] 을 오래된 것부터 반환."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{requests.utils.quote(symbol, safe='')}?range={rng}&interval=1d"
    )
    res = _get(url).json()["chart"]["result"][0]
    stamps = res["timestamp"]
    closes = res["indicators"]["quote"][0]["close"]
    out = []
    for ts, c in zip(stamps, closes):
        if c is None:
            continue
        out.append((dt.datetime.utcfromtimestamp(ts).date(), float(c)))
    return out


def yahoo_ohlc(symbol: str, rng: str = "2y"):
    """일목균형표용 고가·저가·종가. [(date, high, low, close), ...]"""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{requests.utils.quote(symbol, safe='')}?range={rng}&interval=1d"
    )
    res = _get(url).json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = []
    for ts, h, l, c in zip(res["timestamp"], q.get("high") or [],
                           q.get("low") or [], q.get("close") or []):
        if None in (h, l, c):
            continue
        out.append((dt.datetime.utcfromtimestamp(ts).date(),
                    float(h), float(l), float(c)))
    return out


def yahoo_candles(symbol: str, rng: str = "2y", interval: str = "1d"):
    """캔들차트용 OHLC + 거래량. [(date, open, high, low, close, volume), ...]

    yahoo_ohlc 는 일목균형표용이라 고·저·종만 뽑는다. 캔들은 시가가 있어야
    몸통이 생긴다 — 시가를 직전 종가로 대신하면 몸통이 0 이 되어 꼬리만
    남은 막대 그래프가 된다. 같은 응답에 open 이 들어 있으므로 그냥 쓴다.
    거래량도 같은 응답에 들어 있어 추가 호출 없이 딸려온다. 지수처럼
    거래량이 안 오는 종목은 0 으로 채운다.

    interval 은 봉의 단위다. 월봉은 "1mo" 로 받는다 — 일봉을 브라우저에서
    묶어 만들 수도 있지만, 10년치 일봉을 페이지에 실을 수는 없다(종목당
    2,500봉). 야후가 이미 월봉으로 집계해 주므로 120봉이면 끝난다.
    """
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{requests.utils.quote(symbol, safe='')}?range={rng}&interval={interval}"
    )
    res = _get(url).json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = []
    vols = q.get("volume") or []
    for i, (ts, o, h, l, c) in enumerate(zip(
            res["timestamp"], q.get("open") or [], q.get("high") or [],
            q.get("low") or [], q.get("close") or [])):
        if None in (o, h, l, c):
            continue
        v = vols[i] if i < len(vols) else None
        out.append((dt.datetime.utcfromtimestamp(ts).date(),
                    float(o), float(h), float(l), float(c), float(v or 0)))
    return out


# 야후가 액면분할을 늦게 반영하는 일이 있다. 2026-11-05 ITA 는 3:1 로 쪼개졌는데
# 그날 종가만 68달러, 전날까지는 212달러로 남고 splits 이벤트도 비어 있어
# 섹터 카드에 -68% 가 찍혔다. 하루 사이 값이 정수배(2·3·4·5·10…)로 뛰거나
# 떨어지면 분할로 보고 그 이전 가격을 같은 배수로 나눈다. ETF 는 하루에
# 반토막이 날 수 없으니 섹터 ETF 에만 건다 — 개별 종목은 실제 폭락일 수 있다.
SPLIT_RATIOS = (2, 3, 4, 5, 8, 10, 20)
SPLIT_TOL = 0.08          # 분할 당일 실제 등락은 이 안쪽이라고 본다


def _split_ratio(prev: float, cur: float):
    """prev→cur 가 분할(또는 병합)로 보이면 prev/cur 에 해당하는 배수, 아니면 None."""
    if not prev or not cur:
        return None
    r = prev / cur
    for n in SPLIT_RATIOS:
        for k in (n, 1.0 / n):
            if abs(r / k - 1.0) < SPLIT_TOL:
                return k
    return None


def fix_unreported_splits(rows, price_cols):
    """rows(날짜 오름차순 튜플) 에서 분할로 보이는 날 이전 가격을 나눠 맞춘다.

    price_cols 는 가격 칸 위치(종가는 마지막 칸이어야 한다). 거래량 칸은 건드리지
    않는다 — 차트에서 거래량은 상대 높이만 보면 된다.
    """
    rows = [list(r) for r in rows]
    ci = price_cols[-1]
    for i in range(len(rows) - 1, 0, -1):
        k = _split_ratio(rows[i - 1][ci], rows[i][ci])
        if k is None:
            continue
        print(f"[분할 보정] {rows[i][0]} 이전 가격을 {k:g} 로 나눈다")
        for r in rows[:i]:
            for c in price_cols:
                r[c] = r[c] / k
    return [tuple(r) for r in rows]


def pct_change(series):
    """직전 거래일 대비 등락률(%)."""
    if len(series) < 2:
        return 0.0
    return (series[-1][1] / series[-2][1] - 1.0) * 100.0


# 주봉 일목 구름대는 52주 계산 + 26주 선행이라 앞쪽 78주가 비어 있다. 일봉 2년을
# 묶은 주봉(104봉)으로는 구름이 마지막 반년만 그려진다. 그래서 주봉은 야후에서
# 따로 받는다 — 2년을 보여 주려면 104+78 = 182봉이 있어야 한다.
WEEKLY_BARS = 190


def weekly_candles(symbol: str, daily=None):
    """주봉 약 3년 반치. 라벨은 그 주의 마지막 거래일(일봉과 같은 날짜)로 바꾼다 —
    야후 주봉은 월요일 날짜라, 실적 발표일(E)·S&P 대비 선이 날짜로 맞추는
    일봉 쪽과 어긋난다. 실패하면 빈 목록(브라우저가 일봉을 묶어 대신 쓴다)."""
    try:
        w = yahoo_candles(symbol, rng="5y", interval="1wk")[-WEEKLY_BARS:]
    except Exception:                          # noqa: BLE001
        return []
    # 날짜는 date 객체로 비교·저장한다 — 문자열과 섞으면 TypeError 로 종목 수집이
    # 통째로 죽는다(실측: 12/7 미국 섹터 종목·한국 섹터가 전부 빈 채 배포됐다).
    # 라벨 붙이기에서 뭐가 잘못돼도 빈 목록으로 물러난다(브라우저가 일봉을 묶는다).
    try:
        days = sorted(r[0] for r in (daily or []))
        last_day = days[-1] if days else None
        out = []
        for r in w:
            d0 = r[0] if isinstance(r[0], dt.date) else dt.date.fromisoformat(str(r[0])[:10])
            fri = d0 + dt.timedelta(days=4)
            lab = max((d for d in days if d0 <= d <= fri), default=None) or fri
            if last_day and lab > last_day:
                lab = last_day
            out.append((lab, *r[1:]))
        return out
    except Exception as e:                     # noqa: BLE001
        print(f"[주봉] {symbol} 라벨 실패({type(e).__name__}) — 일봉을 묶어 대신 쓴다")
        return []


def monthly_candles(symbol: str):
    """월봉 10년치. 실패하면 빈 목록 — 월봉만 비고 일봉·주봉은 그대로 나간다."""
    try:
        return yahoo_candles(symbol, rng=MONTHLY_RANGE, interval="1mo")
    except Exception:                          # noqa: BLE001
        return []


def fetch_indices():
    out = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(yahoo_candles, sym): (sym, name) for sym, name in INDICES}
        for f, (sym, name) in futs.items():
            o = f.result()
            s = [(r[0], r[4]) for r in o]
            out[name] = {"series": s, "ohlc": o, "ohlc_m": monthly_candles(sym),
                         "last": s[-1][1], "chg_pct": pct_change(s),
                         "returns": {k: _return_at(s, d) for k, d in RETURN_WINDOWS}}
    return out


def fetch_sectors():
    """섹터별 일간 등락률 + 2개년 시계열(상대성과 차트용)."""
    out = []
    with ThreadPoolExecutor(max_workers=len(SECTORS)) as ex:
        futs = {ex.submit(yahoo_ohlc, sym): (sym, name) for sym, name in SECTORS}
        for f, (sym, name) in futs.items():
            o = fix_unreported_splits(f.result(), (1, 2, 3))
            s = [(d, c) for d, _, _, c in o]
            out.append({"symbol": sym, "name": name, "ohlc": o,
                        "chg_pct": pct_change(s), "series": s,
                        "returns": {k: _return_at(s, d) for k, d in RETURN_WINDOWS}})
    # 정렬은 collect_all 에서 시가총액 순으로 한다(등락률 순으로 두면 순서가
    # 매일 바뀌어 어제와 대조하기 어렵다).
    return out


SSGA_HOLDINGS = (
    "https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
    "etfs/us/holdings-daily-us-en-{etf}.xlsx"
)
TOP_N = 5          # 텔레그램 캡션에 넣는 종목 수(길이 제한이 빡빡하다)
WEB_TOP_N = 10     # 웹 대시보드에 싣는 종목 수 — 화면은 길이 제약이 없다


def _yahoo_ticker(t: str) -> str:
    """SSGA 표기를 야후 심볼로. 예: BRK.B -> BRK-B"""
    return t.strip().upper().replace(".", "-")


CLASS_RE = re.compile(r"\b(CL|CLASS|SER|SERIES)\s+[A-Z]\b")
NAME_NOISE = {"INC", "CORP", "CORPORATION", "CO", "THE", "PLC", "LTD", "LLC",
              "COMPANY", "HOLDINGS", "HOLDING", "GROUP", "SA", "NV", "AG"}


def _company_key(name: str) -> str:
    """같은 회사의 복수 클래스를 하나로 묶기 위한 식별자.

    ALPHABET INC CL A 와 ALPHABET INC CL C 는 같은 회사다. 둘 다 상위 5에
    들어가면 한 자리를 낭비하므로 비중이 큰 쪽만 남긴다.
    """
    s = CLASS_RE.sub(" ", name.upper())
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    return " ".join(w for w in s.split() if w not in NAME_NOISE)


CANDIDATES = 25       # 시총 상위 5를 제대로 뽑으려면 후보를 넉넉히 봐야 한다


def _top_holdings(etf: str, n: int = CANDIDATES):
    """SPDR 일별 보유종목 공시에서 후보 n개.

    파일은 ETF 비중순으로 정렬돼 있는데 비중은 유동주식 기준이라 시가총액
    순서와 다르다(PG 가 KO 보다 시총이 작은데 앞에 있었다). 여기서는 후보만
    넉넉히 넘기고, 시총 순 상위 5 선정은 시세를 받은 뒤에 한다.
    """
    import openpyxl

    raw = _get(SSGA_HOLDINGS.format(etf=etf.lower())).content
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        rows = [list(r) for r in wb.active.iter_rows(values_only=True)]
    finally:
        wb.close()

    hi = next((i for i, r in enumerate(rows)
               if r and any(str(c).strip() == "Ticker" for c in r if c)), None)
    if hi is None:
        return []
    hdr = [str(c).strip() if c else "" for c in rows[hi]]
    ti, ni, wi = hdr.index("Ticker"), hdr.index("Name"), hdr.index("Weight")

    out, seen = [], set()
    # 중복 클래스를 걸러내면 자리가 비므로 넉넉히 읽고 나서 상위 n 개를 고른다
    for r in rows[hi + 1: hi + 1 + n * 3]:
        if not r or not r[ti]:
            continue
        try:
            weight = float(r[wi])
        except (TypeError, ValueError):
            continue
        name = str(r[ni]).strip()
        key = _company_key(name)
        if key in seen:
            continue
        seen.add(key)
        out.append({"ticker": _yahoo_ticker(str(r[ti])),
                    "name": name, "weight": weight})
        if len(out) >= n:
            break
    return out


def _crumb_session():
    """야후 시세 API 는 쿠키+crumb 를 요구한다. 실패하면 None."""
    s = requests.Session()
    s.headers.update(UA)
    s.verify = VERIFY
    try:
        s.get("https://fc.yahoo.com/", timeout=TIMEOUT)
        crumb = s.get("https://query2.finance.yahoo.com/v1/test/getcrumb",
                      timeout=TIMEOUT).text.strip()
    except Exception:                          # noqa: BLE001
        return None, None
    return (s, crumb) if crumb and "<" not in crumb else (None, None)


QUOTE_URL = "https://query2.finance.yahoo.com/v7/finance/quote"
QUOTE_BATCH = 25            # 배치 하나가 실패하면 그만큼 시총이 통째로 빈다


def _quote_batch(session, crumb, batch, out):
    r = session.get(QUOTE_URL,
                    params={"symbols": ",".join(batch), "crumb": crumb},
                    timeout=TIMEOUT)
    r.raise_for_status()
    for q in r.json().get("quoteResponse", {}).get("result", []):
        out[q.get("symbol")] = {
            "price": q.get("regularMarketPrice"),
            "market_cap": q.get("marketCap"),
            "chg_pct": q.get("regularMarketChangePercent"),
            # 주도주 선정용 추세 지표. 같은 응답에 이미 들어 있어 공짜다.
            # 52주 등락률은 %, 이평 이격은 비율(0.22 = +22%)로 온다.
            "chg_52w": q.get("fiftyTwoWeekChangePercent"),
            "vs_200d": q.get("twoHundredDayAverageChangePercent"),
            "vs_50d": q.get("fiftyDayAverageChangePercent"),
            # 초동 후보를 가리는 데 쓴다. 같은 응답에 이미 들어 있어 공짜다.
            # 둘 다 '하루 평균 주식 수'라 우리가 직접 나눈다 — 이격처럼
            # 야후가 %로 줄지 비율로 줄지 따질 필요가 없는 값이다.
            "vol_10d": q.get("averageDailyVolume10Day"),
            "vol_3m": q.get("averageDailyVolume3Month"),
            # 어닝콜 전문 링크가 거래소(nasdaq/nyse)를 주소에 넣는다.
            # 같은 응답에 있어 공짜다.
            "exchange": q.get("fullExchangeName") or "",
        }


def fetch_quotes(tickers):
    """주가·시가총액·등락률을 한 번에. 종목당 개별 호출을 대신한다.

    배치가 하나라도 실패하면 그 종목들의 시가총액이 통째로 빈다(차트 API
    폴백은 시총을 못 준다). 그래서 crumb 을 새로 받아 한 번 더 시도하고,
    그래도 남으면 개별로 훑는다.
    """
    out = {}
    session, crumb = _crumb_session()
    if session and crumb:
        failed = []
        for i in range(0, len(tickers), QUOTE_BATCH):
            batch = tickers[i:i + QUOTE_BATCH]
            try:
                _quote_batch(session, crumb, batch, out)
            except Exception as e:             # noqa: BLE001
                print(f"[quote] 배치 실패({len(batch)}종목): {type(e).__name__}: {e}")
                failed.extend(batch)

        # crumb 이 만료됐을 수 있으니 새 세션으로 재시도
        retry = [t for t in failed if t not in out]
        if retry:
            session2, crumb2 = _crumb_session()
            if session2 and crumb2:
                for i in range(0, len(retry), QUOTE_BATCH):
                    try:
                        _quote_batch(session2, crumb2, retry[i:i + QUOTE_BATCH], out)
                    except Exception:          # noqa: BLE001
                        pass
                print(f"[quote] 재시도로 {len(retry) - len([t for t in retry if t not in out])}"
                      f"/{len(retry)}종목 복구")

    # 시총이 비는 종목은 개별로 한 번 더(수가 적을 때만)
    no_cap = [t for t in tickers if t in out and not out[t].get("market_cap")]
    if session and crumb and 0 < len(no_cap) <= 15:
        for t in no_cap:
            try:
                _quote_batch(session, crumb, [t], out)
            except Exception:                  # noqa: BLE001
                pass

    # crumb 자체가 막히면 차트 API 로 등락률만이라도 채운다(시총은 없음)
    missing = [t for t in tickers if t not in out]
    if missing:
        def one(sym):
            try:
                s = yahoo_series(sym, rng="5d")
                return sym, {"price": s[-1][1], "market_cap": None,
                             "chg_pct": pct_change(s)}
            except Exception:                  # noqa: BLE001
                return sym, {"price": None, "market_cap": None, "chg_pct": None}
        with ThreadPoolExecutor(max_workers=12) as ex:
            out.update(dict(ex.map(one, missing)))
        print(f"[quote] {len(missing)}종목은 차트 API 로 대체(시가총액 없음)")
    return out


RETURN_WINDOWS = (("m1", 30), ("m3", 91), ("m6", 182), ("m12", 365))


def _return_at(series, days_back: int):
    """days_back 일 전 종가 대비 등락률(%). 그 날짜에 가장 가까운 거래일을 쓴다."""
    if len(series) < 2:
        return None
    target = series[-1][0] - dt.timedelta(days=days_back)
    past = [(d, v) for d, v in series if d <= target]
    if not past:                               # 상장 기간이 짧으면 구간을 못 만든다
        return None
    base = past[-1][1]
    return (series[-1][1] / base - 1.0) * 100.0 if base else None


# 월봉은 10년치를 받는다. 일목균형표 선행스팬2가 52봉을 쓰므로 60봉(5년)이면
# 구름대가 마지막 몇 칸에만 생겨 사실상 안 보인다. 120봉이면 51봉째부터
# 구름이 생겨 6년 가까이 덮인다.
MONTHLY_RANGE = "10y"


def fetch_returns(tickers):
    """종목별 1개월·6개월·12개월 등락률 + 2개년 시계열(OHLC 포함).

    같은 차트 API 가 시가·고가·저가·종가를 한 번에 주므로 종가만 쓰고 버리지
    않는다. 웹 대시보드의 종목 상세는 이 OHLC 로 캔들차트를 그린다(6튜플:
    date, open, high, low, close, volume).

    월봉(ohlc_m)은 따로 한 번 더 받는다. 주봉은 일봉을 브라우저에서 묶어
    만들지만(2년 = 104봉이면 일목이 계산된다) 월봉은 2년이 24봉뿐이라 지표가
    아예 안 나온다. 10년 월봉은 120봉짜리 작은 응답이라 한 번 더 받는 값이
    있다.
    반환: {sym: {"returns", "series", "ohlc", "ohlc_m"}}.
    """
    def one(sym):
        try:
            # 1y 로 받으면 365일 전 시점이 구간 밖이라 12M 수익률이 비므로 2y 로 받는다
            o = yahoo_candles(sym, rng="2y")
        except Exception:                      # noqa: BLE001
            return sym, {"returns": {}, "series": [], "ohlc": [], "ohlc_m": [], "ohlc_w": []}
        try:
            m = yahoo_candles(sym, rng=MONTHLY_RANGE, interval="1mo")
        except Exception:                      # noqa: BLE001
            m = []                             # 월봉만 비고 일봉·주봉은 그대로 나간다
        s = [(r[0], r[4]) for r in o]
        return sym, {"returns": {k: _return_at(s, d) for k, d in RETURN_WINDOWS},
                     "series": s, "ohlc": o, "ohlc_m": m,
                     "ohlc_w": weekly_candles(sym, o)}

    with ThreadPoolExecutor(max_workers=12) as ex:
        return dict(ex.map(one, tickers))


def fetch_sector_holdings(sector_symbols, caps=None):
    """섹터별 시총 상위 종목 + 각 종목의 주가·시가총액·당일 등락률·2개년 시계열.

    WEB_TOP_N 개까지 담는다. 텔레그램 캡션은 그중 앞 TOP_N 개만 쓰고,
    웹 대시보드는 전부 보여준다(화면은 길이 제약이 없다).

    caps 는 나스닥 스크리너에서 받은 {티커: 시가총액}. 시총 순위를 여기서
    매기는 이유는 두 가지 실측 때문이다.
      - 야후 시세는 시총이 통째로 비는 종목이 있다. AMD 는 XLK 시총 6위인데
        시세에 시총이 없어 0 으로 밀려 표에서 사라졌다(CRM 도 같았다).
      - 후보를 ETF 비중 상위 25 로 자르면 비중은 낮고 시총은 큰 종목이
        후보에조차 못 든다(MU 가 그랬다). 그래서 보유목록 전량을 후보로 본다.
    """
    etfs = [s for s in sector_symbols if s not in CURATED]
    with ThreadPoolExecutor(max_workers=6) as ex:
        holdings = dict(zip(etfs, ex.map(lambda e: _top_holdings(e, n=999), etfs)))
    # 큐레이션 섹터(소프트웨어·원자력)는 보유목록 공시가 없어 목록을 직접 넣는다
    for sym in sector_symbols:
        if sym in CURATED:
            holdings[sym] = [{"ticker": t, "name": n}
                             for t, n in CURATED[sym].items()]
    # 전용 섹터로 옮긴 종목은 원래 섹터 표에서 뺀다(위 CURATED_EXCLUSIVE 참고)
    for sym, hs in holdings.items():
        if sym not in CURATED_EXCLUSIVE:
            holdings[sym] = [h for h in hs
                             if h["ticker"] not in EXCLUDE_FROM_OTHERS]

    caps = dict(caps or {})
    tickers = sorted({h["ticker"] for hs in holdings.values() for h in hs})
    # 스크리너에 없는 종목만 시세로 시총을 확인한다(전량에 시세를 돌리면 비싸다)
    unknown = [t for t in tickers if not caps.get(t)]
    if unknown:
        for t, q in fetch_quotes(unknown).items():
            if q.get("market_cap"):
                caps[t] = q["market_cap"]

    for sym, hs in list(holdings.items()):
        hs.sort(key=lambda h: caps.get(h["ticker"]) or 0, reverse=True)
        holdings[sym] = hs[:WEB_TOP_N]

    # 살아남은 종목만 시세를 받는다(주가·당일 등락률)
    kept = sorted({h["ticker"] for hs in holdings.values() for h in hs})
    quotes = fetch_quotes(kept)
    for hs in holdings.values():
        for h in hs:
            h.update({k: v for k, v in (quotes.get(h["ticker"]) or {}).items()
                      if v is not None})
            if not h.get("market_cap"):
                h["market_cap"] = caps.get(h["ticker"])

    # 큐레이션 섹터는 티커를 손으로 적는다. 오타나 상장폐지면 시세가 통째로
    # 비어 표에 빈 줄로 나가는데, 화면을 봐야만 알 수 있다 — 로그로 끌어낸다.
    dead = [h["ticker"] for sym in CURATED if sym in holdings
            for h in holdings[sym] if not (quotes.get(h["ticker"]) or {}).get("price")]
    if dead:
        print(f"::warning::[큐레이션] 시세를 못 받은 티커 {len(dead)}개: {', '.join(dead)}")

    rets = fetch_returns(kept)
    for hs in holdings.values():
        for h in hs:
            r = rets.get(h["ticker"]) or {}
            h["returns"] = r.get("returns", {})
            h["series"] = r.get("series", [])
            h["ohlc"] = r.get("ohlc", [])
            h["ohlc_m"] = r.get("ohlc_m", [])
            h["ohlc_w"] = r.get("ohlc_w", [])
    return holdings


# ---------------------------------------------------------- 주도주 슬롯
# 섹터당 시총 상위 5만 보면 최근 주가가 크게 오른 종목이 구조적으로 빠진다.
# 실측(2026-08-03): 팔란티어는 XLK 안에 있지만 섹터 내 시총 12/76위라 잘리고,
# 블룸에너지(시총 64B)는 S&P 500·400·600 어디에도 없어 SPDR 보유목록 자체에
# 등장하지 않는다. 그래서 후보를 지수가 아니라 '미국 상장 전종목'에서 만든다.
NASDAQ_SCREENER = ("https://api.nasdaq.com/api/screener/stocks"
                   "?tableonly=true&limit=25&offset=0&download=true")

# 나스닥 스크리너의 자체 섹터 분류 -> 우리가 쓰는 SPDR 섹터.
# GICS 와 완전히 같지는 않다(블룸에너지는 GICS 로 산업재인데 여기선 에너지).
# 아래 WATCHLIST 로 개별 종목을 원하는 섹터에 고정할 수 있다.
NASDAQ_SECTOR = {
    "Technology": "XLK",
    "Telecommunications": "XLC",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Energy": "XLE",
    "Finance": "XLF",
    "Health Care": "XLV",
    "Industrials": "XLI",
    "Basic Materials": "XLB",
    "Real Estate": "XLRE",
    "Utilities": "XLU",
}

# 보통주가 아닌 것(워런트·유닛·우선주·예탁증서)은 이름으로 걸러낸다
NOT_COMMON = re.compile(
    r"\b(WARRANT|UNIT|PREFERRED|DEPOSITARY|RIGHTS?|NOTES?|TRUST PREFERRED)\b", re.I)

MOM_MIN_CAP = 10e9      # 주도주 후보 시가총액 하한(100억 달러) — 잡주를 막는다
MOM_MIN_VOL = 300_000   # 하루 거래량 하한 — 유동성 없는 종목은 뉴스도 없다
MOM_N = 2               # 섹터당 주도주 자리 수

# 주도주는 '지금 시장을 이끄는 종목'이다. 1년 등락률로 뽑으면 작년에 오르고
# 올해 내내 흘러내린 종목이 올라온다(실측: 팔란티어는 1년 -23%인데도 한때
# 주도주였고, 1년 +470% 인 종목이 최근 50일선 아래인 경우도 있었다).
# 그래서 3개월 등락률을 주 지표로 쓰고, 최근 1개월이 무너지지 않았는지로 거른다.
MOM_MIN_3M = 15.0       # 3개월 등락률 하한(%)
MOM_MIN_1M = 0.0        # 1개월 등락률 하한(%) — 최근에 꺾인 종목은 뺀다
# 3개월 등락률은 시세 요약(quote)에 없고 시계열을 받아야 나온다. 전 종목의
# 시계열을 받을 수는 없으니, 50일선 이격(quote 에 있다)으로 섹터당 후보를
# 이만큼 좁힌 뒤 그 후보만 실제 시계열로 재계산한다.
MOM_PRESELECT = 12
# 그 12자리를 전부 '이격이 큰 순'으로 채우면, 막 올라타기 시작한 종목은
# 점수를 한 번 받아보지도 못하고 잘린다(늦게 알게 되는 가장 큰 원인이다).
# 그래서 절반은 지금처럼 이격 순으로 두고 — 이미 주도주인 종목이 후보에서
# 빠지면 안 된다 — 나머지 절반을 거래량이 막 붙은 순으로 채운다.
MOM_PRESELECT_VOL = 6

# ---- 관심종목 스크리닝 --------------------------------------------------
# 손으로 적은 WATCHLIST 는 '늘 보고 싶은 종목'이라 시장 상황과 무관하게 고정이다.
# 그것과 별개로, 매일 시장에서 '지금 올라타 볼 만한' 종목을 기계로 골라 같은
# 카드에 붙인다. 두 갈래로 나눈 이유는 성격이 정반대이기 때문이다.
#
#   추세(trend)  — 이미 오르고 있는 것. 정배열(종가>50일선>200일선)에
#                  3개월 상승률이 크고 최근 한 달도 안 꺾인 종목.
#   반등(rebound)— 바닥에서 돌아선 것. 1년 내내 빠져서 아직 200일선 아래인데,
#                  최근 50일선을 되찾았고 50일선 자체가 상승 전환했으며
#                  거래량까지 붙은 종목.
#
# 두 조건은 서로 배타적이다(200일선 위/아래). 한 종목이 양쪽에 걸리지 않는다.
SCREEN_N = 6            # 갈래별 자리 수
SCREEN_PRESELECT = 30   # 시계열까지 받아볼 갈래별 후보 수(시세 요약으로 좁힌 뒤)

# 추세: 3개월 +20% 이상. 주도주(15%)보다 높게 잡았다 — 섹터마다 2자리를 채우는
# 주도주와 달리 여기는 전 섹터를 통틀어 6자리뿐이라 문턱이 높아야 한다.
SCREEN_TREND_3M = 20.0
SCREEN_TREND_1M = 0.0

# 반등: '바닥이었다'는 증거와 '돌아섰다'는 증거를 함께 요구한다.
# 후보 추리기에는 '1년 등락률이 마이너스'라는 부호만 쓴다 — 야후가 이 값을
# 퍼센트로 주는지 비율로 주는지에 따라 문턱값이 100배 어긋나기 때문이다.
# 실제 문턱(1년 고점 대비 몇 % 아래인가)은 아래 OFF_HIGH 로, 우리가 받은
# 시계열에서 직접 잰다.
SCREEN_REB_1M = 5.0     # 1개월 등락률 하한(%) — 실제로 오르고 있어야 한다
SCREEN_REB_OFF_HIGH = 15.0   # 1년 고점 대비 최소 하락폭(%) — 이미 신고가면 추세다
SCREEN_REB_VOL = 1.2    # 최근 20봉 평균 거래량 / 직전 60봉 평균의 하한(수급 확인)
SCREEN_REB_SLOPE = 20   # 50일선 상승 전환 판정에 쓸 비교 시점(봉)

# 초동: '오래 눌려 있다가 막 돌아선' 종목. 추세는 이미 간 것이고 반등은
# 바닥에서 올라온 것인데, 이건 아직 어느 쪽도 아닌 구간을 잡는다. '너무 오른
# 뒤에 알게 된다'는 불만의 정면 대응이라, 다른 두 갈래에 없는 조건이 하나
# 있다 — 등락률 상한. 많이 오른 종목은 여기서 탈락한다.
EARLY_N = 6
# 하한을 +5% 로 뒀더니 후보 70개 중 36개가 여기서 죽었다(실측). 당연한
# 일이었다 — 50일선을 아래에서 막 뚫고 올라온 종목은 3개월 등락률이 낮거나
# 마이너스다. '올라야 한다'와 '막 돌아섰다'가 서로 싸운 셈이고, 가장 이른
# 종목을 이 줄이 직접 잘라내고 있었다. 실제로 움직인다는 증거는 아래의
# 돌파 조건과 거래량이 이미 대고 있으므로 하한은 바닥권까지 연다.
EARLY_MIN_3M = -10.0     # 3개월 등락률 하한(%) — 바닥을 다진 종목까지 받는다
EARLY_MAX_3M = 40.0      # 3개월 등락률 상한(%) — 이보다 갔으면 초동이 아니다
# 아래 셋은 첫 실전 실행(2026-10-19)에서 6자리 중 1자리밖에 못 채워 완화했다.
# 조건이 네 겹이라 후보가 다 죽는다 — 추세는 두 겹이라 같은 풀에서 6자리가 찬다.
EARLY_CROSS = 30         # 50일선 상향 돌파가 이 봉 수 안쪽이어야 '막' 돌아선 것
EARLY_VOL = 1.3          # 최근 20봉 평균 거래량 / 직전 60봉 평균
EARLY_QUIET = 1.1        # 돌파 직전 60봉 변동폭 / 1년 평균 — 눌려 있었는가
# 초동 후보만 풀을 따로 키운다. 네 겹을 통과할 확률이 낮아 30개로는 자리가
# 안 찬다. 시계열을 더 받는 비용이 붙지만 한 자리짜리 카드는 의미가 없다.
EARLY_PRESELECT = 70

# 점수와 무관하게 항상 넣을 종목. 값은 넣을 섹터(None 이면 스크리너 분류를 따른다).
# '지금은 모멘텀이 죽었지만 계속 보고 싶은' 종목을 여기에 적는다.
# 섹터 상위 N 규칙만으로는 구조적으로 못 보는 종목들. XLK 는 시총 상위가
# 조 단위 빅테크로 채워져 퀄컴·TI·어도비·세일즈포스·IBM 같은 대표주가
# 통째로 잘린다(실측: 오늘 페이지에 CRM·QCOM·TXN·ADBE·IBM 이 없었다).
# 여기 올린 종목은 시총·거래량 하한과 주도주 조건을 무시하고 항상 실린다.
# 값은 소속 섹터 — 섹터 카드에 ☆ 로 붙는 자리를 정한다.
WATCHLIST = {
    "PLTR": "XLK",      # 팔란티어 — XLK 시총 12위라 상위 5 규칙에 늘 잘린다
    "BE": "XLI",        # 블룸에너지 — 지수 미편입. GICS 기준 산업재(전기장비)
    "ANT": "IGV",       # 앤트로픽 — AI 모델(Claude). 소프트웨어 카드에도 있지만
                        # 관심종목 카드에 늘 띄운다
    "SPCX": "ARKX",     # 스페이스X — 우주 카드 1위지만 그 카드가 페이지 중간이라
                        # 찾기 어렵다. 관심종목 카드에도 띄운다

    # 반도체·장비
    "QCOM": "XLK", "TXN": "XLK", "ADI": "XLK", "MRVL": "XLK",
    "LRCX": "XLK",      # 램리서치
    "KLAC": "XLK",      # KLA
    "ARM": "XLK",       # 암 홀딩스
    "NXPI": "XLK",      # NXP
    # 메모리·스토리지
    "SNDK": "XLK",      # 샌디스크 — 2025년 WDC 에서 분할, 지수 편입 전
    "STX": "XLK",       # 시게이트
    "WDC": "XLK",       # 웨스턴디지털
    # 광통신·AI 인프라
    "LITE": "XLK",      # 루멘텀
    "COHR": "XLK",      # 코히어런트
    "CIEN": "XLK",      # 시에나
    "VRT": "XLI",       # 버티브 — 데이터센터 전력·냉각. GICS 산업재
    # 소프트웨어는 여기서 뺐다 — 세일즈포스·서비스나우·어도비·인튜이트·
    # 팔로알토·크라우드스트라이크는 소프트웨어 섹터(IGV)를 새로 세우면서
    # 그 표의 시총 상위로 제자리를 찾았다. 관심종목에 손으로 끼워 넣던
    # 우회가 필요 없어졌다.
    # IT 서비스 — 소프트웨어가 아니라 기술에 남는다
    "IBM": "XLK", "ACN": "XLK",
    # 플랫폼
    "ABNB": "XLY",      # 에어비앤비
    "SPOT": "XLC",      # 스포티파이
    "COIN": "XLF",      # 코인베이스 — GICS 금융
}


def _cell(v):
    """스크리너 표의 '64,301,210,179.00' / '$218.32' 같은 값을 수로. 없으면 0.

    이름을 _num 으로 두면 파일 아래쪽의 국채 파싱용 _num(실패 시 None 반환)에
    가려져 시가총액이 통째로 None 이 된다(실측: 정렬에서 TypeError).
    """
    try:
        return float(str(v).replace(",", "").replace("$", "").replace("%", ""))
    except (TypeError, ValueError):
        return 0.0


def fetch_market_universe():
    """미국 상장 전종목을 섹터별로 묶는다. {섹터심볼: [{ticker, name, market_cap}]}

    나스닥 스크리너가 시총·섹터·산업까지 한 번에 준다(실측 7,113종목).
    지수 편입 여부와 무관하므로 S&P 밖 종목도 여기서는 보인다.
    """
    hdr = {**UA, "Accept": "application/json", "Referer": "https://www.nasdaq.com/"}
    r = requests.get(NASDAQ_SCREENER, headers=hdr, verify=VERIFY, timeout=40)
    r.raise_for_status()
    rows = (r.json().get("data") or {}).get("rows") or []

    out: dict[str, list] = {}
    for row in rows:
        sym = (row.get("symbol") or "").strip().upper()
        name = (row.get("name") or "").strip()
        if not sym or not re.fullmatch(r"[A-Z][A-Z.]*", sym) or NOT_COMMON.search(name):
            continue
        sector = NASDAQ_SECTOR.get((row.get("sector") or "").strip())
        # 원자력은 스크리너 분류(유틸리티·산업재·에너지)를 덮어써 한곳에 모은다
        sector = CURATED_SECTOR.get(sym) or WATCHLIST.get(sym) or sector
        if not sector:
            continue
        out.setdefault(sector, []).append({
            "ticker": _yahoo_ticker(sym), "name": name,
            "market_cap": _cell(row.get("marketCap")),
            "volume": _cell(row.get("volume")),
        })
    for hs in out.values():
        hs.sort(key=lambda h: h["market_cap"], reverse=True)
    return out


def mom_score(returns):
    """주도주 점수 — 3개월 등락률. 자격 미달이면 None.

    한 달 등락률까지 함께 보는 이유는 3개월 안에서 앞에 오르고 최근에 꺾인
    종목을 걸러내기 위해서다. 자격을 못 갖추면 자리를 비운다 — 아무도 안 오른
    섹터에 억지로 '주도주'를 앉히면 그 표시 자체가 의미를 잃는다.
    """
    r3, r1 = (returns or {}).get("m3"), (returns or {}).get("m1")
    if r3 is None or r3 < MOM_MIN_3M:
        return None
    if r1 is not None and r1 < MOM_MIN_1M:
        return None
    return r3


def _vol_surge(q):
    """최근 10일 평균 거래량 / 3개월 평균. 값이 없으면 None.

    '뭔가 막 시작됐다'를 시세 요약만으로 알 수 있는 거의 유일한 값이다.
    1차 후보를 추릴 때 이격 대신 이걸 쓰면, 아직 많이 오르지 않은 종목도
    시계열 계산까지 갈 수 있다.
    """
    v10, v3m = (q or {}).get("vol_10d"), (q or {}).get("vol_3m")
    if not v10 or not v3m or v3m <= 0:
        return None
    return v10 / v3m


def _sma(vals, w, i):
    """vals[i] 시점의 w봉 단순이동평균. 봉이 모자라면 None."""
    if i < w - 1 or i >= len(vals):
        return None
    return sum(vals[i - w + 1:i + 1]) / w


def _screen_preselect(cands, quotes):
    """시세 요약(50·200일선 이격, 1년 등락률)만으로 후보를 좁힌다.

    시계열은 종목당 한 번씩 받아야 해서 전 종목에 못 돌린다. 야후 시세 응답에
    이미 들어 있는 세 값이면 '정배열인가 / 바닥권인가'는 가려낼 수 있다.
    """
    trend, rebound, early = [], [], []
    for sector, rows in cands.items():
        for r in rows:
            q = quotes.get(r["ticker"]) or {}
            v50, v200, y = q.get("vs_50d"), q.get("vs_200d"), q.get("chg_52w")
            if v50 is None or v200 is None or y is None or v50 <= 0:
                continue
            if v200 > 0 and y > 0:
                trend.append((v200, sector, r))    # 200일선 이격이 큰 순
            elif v200 < 0 and y < 0:
                rebound.append((v50, sector, r))   # 50일선을 되찾은 폭이 큰 순
            # 초동 후보는 위 두 갈래와 겹쳐도 그냥 담는다(최종 선정에서 먼저
            # 집어간 쪽이 가져간다).
            #
            # 줄 세우는 기준이 중요하다. 처음엔 거래량 급증 순으로 했는데
            # 6자리 중 1자리밖에 안 찼다 — 거래량과 '50일선을 막 넘었는가'는
            # 상관이 없어서, 거래량만 터진 이미 간 종목으로 70자리가 찼다.
            # 가장 많이 거르는 조건에 맞춰 50일선 이격이 '작은' 순으로 센다.
            # 값의 단위(%인지 비율인지)를 몰라도 정렬은 안전하다.
            # 거래량이 줄고 있는 종목은 애초에 뺀다.
            sg = _vol_surge(q)
            if sg is not None and sg >= 1.0:
                early.append((-v50, sector, r))
    for pool in (trend, rebound, early):
        pool.sort(key=lambda x: -x[0])
    return tuple([(sec, r) for _, sec, r in pool[:n]]
                 for pool, n in ((trend, SCREEN_PRESELECT),
                                 (rebound, SCREEN_PRESELECT),
                                 (early, EARLY_PRESELECT)))


def _trend_score(rets, ohlc):
    """추세 자격을 갖추면 점수(3개월 등락률), 아니면 None."""
    r3, r1 = (rets or {}).get("m3"), (rets or {}).get("m1")
    if r3 is None or r3 < SCREEN_TREND_3M:
        return None
    if r1 is not None and r1 < SCREEN_TREND_1M:
        return None
    return r3


def _rebound_score(rets, ohlc):
    """반등 자격을 갖추면 점수(1개월 등락률 × 거래량 배수), 아니면 None.

    거래량을 곱하는 이유: 같은 +10% 라도 거래량이 붙은 반등이 이어질 확률이
    높다. 값이 없는 종목(지수 등)은 1배로 본다.
    """
    r1 = (rets or {}).get("m1")
    if r1 is None or r1 < SCREEN_REB_1M:
        return None
    if len(ohlc or []) < 250:
        return None                            # 1년치가 없으면 '바닥'을 못 잰다
    closes = [r[4] for r in ohlc]
    # 1년 고점 대비 아직 충분히 아래여야 '반등'이다. 이미 회복했으면 추세다.
    hi = max(closes[-252:])
    if hi <= 0 or (hi - closes[-1]) / hi * 100 < SCREEN_REB_OFF_HIGH:
        return None
    # 50일선이 상승 전환했는가 — 오늘 50일선 > SCREEN_REB_SLOPE 봉 전 50일선.
    now = _sma(closes, 50, len(closes) - 1)
    then = _sma(closes, 50, len(closes) - 1 - SCREEN_REB_SLOPE)
    if now is None or then is None or now <= then:
        return None
    # 수급 확인 — 최근 20봉 평균 거래량이 직전 60봉 평균보다 뚜렷이 많은가.
    vols = [r[5] for r in ohlc if len(r) > 5]
    mult = 1.0
    if len(vols) >= 80:
        recent = sum(vols[-20:]) / 20
        base = sum(vols[-80:-20]) / 60
        if base <= 0:
            return None
        mult = recent / base
        if mult < SCREEN_REB_VOL:
            return None
    return r1 * mult


# 어느 조건에서 떨어지는지 센다. 문턱을 낮춰도 건수가 안 늘면 범인이 따로
# 있다는 뜻인데(실측: 네 값을 모두 완화했는데 1건 그대로였다), 사유를 안
# 세면 추측밖에 할 게 없다.
EARLY_REJECT = {}


def _no(why):
    EARLY_REJECT[why] = EARLY_REJECT.get(why, 0) + 1
    return None


def _early_score(rets, ohlc):
    """초동 자격을 갖추면 점수(거래량 배수), 아니면 None.

    네 가지를 모두 요구한다 — 아직 많이 안 갔고(3개월 상한), 돌파 직전까지
    눌려 있었고, 50일선을 막 되찾았고, 거래량이 붙었다. 점수를 등락률이
    아니라 거래량 배수로 두는 이유는 후보가 전부 '조금 오른' 종목이라
    등락률로는 서로 구분이 안 되기 때문이다.
    """
    r3 = (rets or {}).get("m3")
    if r3 is None:
        return _no("3개월 등락률 없음")
    if r3 < EARLY_MIN_3M:
        return _no("덜 올랐다")
    if r3 > EARLY_MAX_3M:
        return _no("너무 올랐다")
    ohlc = ohlc or []
    if len(ohlc) < 250:
        return _no("시계열 1년 미만")          # '눌려 있었나'를 못 잰다
    closes = [r[4] for r in ohlc]
    n = len(closes) - 1
    # 50일선을 언제 되찾았나 — 오늘은 위에 있고 EARLY_CROSS 봉 전에는
    # 아래에 있어야 '막' 돌아선 것이다. 한참 전에 올라선 종목은 여기서 빠진다.
    now, then = _sma(closes, 50, n), _sma(closes, 50, n - EARLY_CROSS)
    if now is None or then is None:
        return _no("이동평균 계산 불가")
    if closes[n] <= now:
        return _no("50일선 아래")
    if closes[n - EARLY_CROSS] > then:
        return _no("한참 전에 올라섰다")

    def rng(lo, hi):
        xs = [(r[2] - r[3]) / r[4] for r in ohlc[lo:hi] if r[4]]
        return sum(xs) / len(xs) if xs else None

    # 돌파 직전 60봉이 1년 평균보다 조용했는가. 내내 출렁이던 종목의
    # 50일선 돌파는 '바닥을 다지고 나온 것'이 아니라 그냥 잡음이다.
    quiet, base = rng(-80, -20), rng(-252, None)
    if quiet is None or base is None or base <= 0:
        return _no("변동폭 계산 불가")
    if quiet / base > EARLY_QUIET:
        return _no("눌림 없이 시끄러웠다")
    # 수급 — 최근 20봉 평균 거래량이 직전 60봉 평균보다 뚜렷이 많은가.
    vols = [r[5] for r in ohlc if len(r) > 5 and r[5]]
    if len(vols) < 80:
        return _no("거래량 데이터 부족")
    base_v = sum(vols[-80:-20]) / 60
    if base_v <= 0:
        return _no("거래량 데이터 부족")
    mult = sum(vols[-20:]) / 20 / base_v
    return mult if mult >= EARLY_VOL else _no("거래량 안 붙었다")


def pick_why(kind, rets, ohlc):
    """스크리닝 종목이 왜 걸렸는지를 풀어 쓴 줄들(줄바꿈으로 잇는다).

    첫 줄은 그 갈래가 어떤 종목을 고르는지, 다음 줄부터는 조건마다
    '이 종목의 실제 값 — 그게 무슨 뜻인가'. 문턱은 _trend_score·
    _rebound_score·_early_score 와 같은 상수를 쓴다. 못 재면 ''."""
    rets = rets or {}
    ohlc = ohlc or []
    closes = [r[4] for r in ohlc]
    vols = [r[5] for r in ohlc if len(r) > 5 and r[5]]
    n = len(closes) - 1
    pct = lambda v: f"{v:+.1f}%"                    # noqa: E731
    out = []
    r1, r3 = rets.get("m1"), rets.get("m3")
    if n < 1:
        return ""

    def vs(w):
        m = _sma(closes, w, n)
        return (closes[n] / m - 1) * 100 if m else None

    def vol_mult():
        if len(vols) < 80:
            return None
        base = sum(vols[-80:-20]) / 60
        return sum(vols[-20:]) / 20 / base if base > 0 else None

    def vol_line(m, need):
        return f"거래량 {m:.1f}배(최근 20일 vs 직전 60일, 기준 {need:.1f}배 이상) — 매수세 유입"

    if kind == "trend":
        out.append("【추세】 오르는 중, 아직 안 꺾임")
        out.append(f"뜻: 3개월 {SCREEN_TREND_3M:+.0f}% 이상 올랐고, 주가가 50일선·200일선 위(정배열)에 있으며,"
                   " 최근 1개월은 최소한 밀리지 않은 종목")
        out.append("'안 꺾임'의 판단은 50일선 — 한 달 옆으로 기는 건 쉬어가는 것으로 보고,"
                   " 50일선 아래로 내려가야 꺾인 것으로 본다(그러면 여기서 빠진다)")
        if r3 is not None and r1 is not None:
            out.append(f"3개월 {pct(r3)} · 1개월 {pct(r1)} — 오름세 유지")
        a, b = vs(50), vs(200)
        if a is not None and b is not None:
            out.append(f"50일선 {pct(a)} · 200일선 {pct(b)} 위 — 정배열(매물 부담 적음)")
            if b > 60:
                out.append(f"주의: 200일선보다 {b:.0f}% 위 — 이미 많이 오름")
    elif kind == "rebound":
        out.append("【반등】 크게 빠졌다가 바닥에서 돌아섬")
        out.append(f"뜻: 1년 고점보다 {SCREEN_REB_OFF_HIGH:.0f}% 넘게 빠져 있는데, 1개월 {SCREEN_REB_1M:+.0f}% 이상 오르고"
                   f" 50일선이 다시 위를 향하며 거래량이 {SCREEN_REB_VOL:.1f}배 이상 붙은 종목")
        if len(closes) >= 250:
            hi = max(closes[-252:])
            out.append(f"1년 고점 대비 {pct((closes[n] / hi - 1) * 100)} — 아직 바닥권")
        if r1 is not None:
            out.append(f"1개월 {pct(r1)} — 오르기 시작")
        now = _sma(closes, 50, n)
        then = _sma(closes, 50, n - SCREEN_REB_SLOPE)
        if now and then:
            out.append(f"50일선이 {SCREEN_REB_SLOPE}일 전보다 {pct((now / then - 1) * 100)} — 하락 멈춤")
        m = vol_mult()
        if m is not None:
            out.append(vol_line(m, SCREEN_REB_VOL))
    elif kind == "early":
        out.append("【초동】 조용하던 종목이 막 움직이기 시작")
        out.append(f"'조용했다'의 뜻: 3개월 등락이 {EARLY_MIN_3M:+.0f}~{EARLY_MAX_3M:+.0f}%(아직 안 감)이고,"
                   f" 돌파 전 석 달 하루 변동폭이 1년 평균의 {EARLY_QUIET:.1f}배 이하(눌려 있었음)")
        out.append(f"'막 움직인다'의 뜻: 최근 {EARLY_CROSS}거래일 안에 50일선을 아래→위로 뚫었고,"
                   f" 거래량이 {EARLY_VOL:.1f}배 이상 늘었음 — 아래 네 가지를 모두 만족해야 걸린다")
        if r3 is not None:
            out.append(f"3개월 {pct(r3)}(기준 {EARLY_MIN_3M:+.0f}~{EARLY_MAX_3M:+.0f}%) — 아직 많이 안 갔다")
        for i in range(n, max(50, n - EARLY_CROSS) - 1, -1):
            a, b = _sma(closes, 50, i), _sma(closes, 50, i - 1)
            if a and b and closes[i] > a and closes[i - 1] <= b:
                d = str(ohlc[i][0])[5:10].replace("-", "/")
                ago = n - i
                when = "오늘" if ago == 0 else f"{ago}일 전"
                line = f"{d}({when}) 50일선 돌파 — 하락·횡보 끝, 상승 전환"
                if ago > 20:
                    line += " (돌파 후 시간이 꽤 지남)"
                out.append(line)
                break
        xs = lambda lo, hi: [(r[2] - r[3]) / r[4] for r in ohlc[lo:hi] if r[4]]  # noqa: E731
        q, b = xs(-80, -20), xs(-252, None)
        if q and b and sum(b) > 0:
            ratio = (sum(q) / len(q)) / (sum(b) / len(b))
            out.append(f"돌파 전 변동폭 평소의 {ratio:.2f}배(기준 {EARLY_QUIET:.1f}배 이하) — 조용히 다져짐")
        m = vol_mult()
        if m is not None:
            out.append(vol_line(m, EARLY_VOL))
    elif kind == "momentum":
        # 문턱은 mom_score(3개월·1개월)와 pick_extras 의 1차 거름(50일선 위)과 같다
        out.append("【주도주】 섹터 시총 상위 밖에서 최근 가장 강하게 오른 종목")
        if r3 is not None:
            out.append(f"3개월 {pct(r3)} — 기준 {MOM_MIN_3M:+.0f}% 이상, 후보 중 상승률 상위")
        if r1 is not None:
            out.append(f"1개월 {pct(r1)} — 기준 {MOM_MIN_1M:.0f}% 이상, 최근에도 안 꺾임")
        a = vs(50)
        if a is not None:
            out.append(f"50일선 {pct(a)} " + ("위 — 단기 추세 살아 있음" if a > 0
                                             else "— 50일선 근처까지 눌림"))
    return "\n".join(out)


def pick_extras(holdings, universe):
    """섹터마다 시총 상위 5 밖의 '주도주'와 워치리스트 종목을 골라 붙인다.

    반환값은 {섹터: [종목 dict]} 이고, 각 종목에는 pick 표시가 붙는다
    ('momentum' = 최근 흐름으로 뽑힘, 'watch' = 사람이 지정).
    시총 상위 5는 손대지 않는다 — 자리 고정이 이 브리핑의 기본이다.
    """
    if not universe:
        return {}
    holdings = holdings or {}
    have = {h["ticker"] for hs in holdings.values() for h in hs}

    # 시세 조회 비용을 아끼려고 시총·거래량 하한을 먼저 건다
    cands = {}
    for sector, rows in universe.items():
        keep = [r for r in rows
                if r["ticker"] not in have
                and (r["market_cap"] >= MOM_MIN_CAP or r["ticker"] in WATCHLIST)
                and (r["volume"] >= MOM_MIN_VOL or r["ticker"] in WATCHLIST)]
        if keep:
            cands[sector] = keep

    quotes = fetch_quotes(sorted({r["ticker"] for rs in cands.values() for r in rs}))

    # 1차: 50일선 위에 있는 종목만 섹터당 MOM_PRESELECT 개. 전 종목의 시계열을
    #      받는 건 불가능하므로 여기서 후보를 줄인다. 자리는 둘로 나눈다 —
    #      이격 순(기존 주도주가 후보에서 빠지지 않게)과 거래량이 막 붙은 순.
    short = {}
    for sector, rows in cands.items():
        keep = [r for r in rows
                if (quotes.get(r["ticker"]) or {}).get("vs_50d") is not None
                and quotes[r["ticker"]]["vs_50d"] > 0]
        by_ext = sorted(keep, key=lambda r: quotes[r["ticker"]]["vs_50d"],
                        reverse=True)[:MOM_PRESELECT - MOM_PRESELECT_VOL]
        with_vol = [r for r in keep if _vol_surge(quotes.get(r["ticker"])) is not None]
        by_vol = sorted(with_vol, key=lambda r: -_vol_surge(quotes[r["ticker"]])
                        )[:MOM_PRESELECT_VOL]
        watch = [r for r in rows if r["ticker"] in WATCHLIST
                 and WATCHLIST[r["ticker"]] in (None, sector)]
        seen = {w["ticker"] for w in watch}
        picked = list(watch)
        for r in by_ext + by_vol:
            if r["ticker"] not in seen:
                seen.add(r["ticker"])
                picked.append(r)
        short[sector] = picked

    # 관심종목 카드용 스크리닝 후보. 주도주 후보(short)와 섞지 않는다 —
    # 섞으면 섹터당 2자리인 주도주 선정 결과까지 흔들린다.
    scr_trend, scr_reb, scr_early = _screen_preselect(cands, quotes)

    # 2차: 후보의 실제 시계열로 3개월·1개월 등락률을 재고 자격을 본다
    rets = fetch_returns(sorted({r["ticker"] for rs in short.values() for r in rs}
                                | {r["ticker"]
                                   for _, r in scr_trend + scr_reb + scr_early}))

    extras = {}
    for sector, rows in short.items():
        picked, seen = [], set()
        for r in rows:                       # 워치리스트가 먼저 자리를 잡는다
            if r["ticker"] in WATCHLIST and WATCHLIST[r["ticker"]] in (None, sector):
                picked.append({**r, "pick": "watch"})
                seen.add(r["ticker"])
        scored = [(s, r) for r in rows if r["ticker"] not in seen
                  and (s := mom_score((rets.get(r["ticker"]) or {})
                                      .get("returns"))) is not None]
        scored.sort(key=lambda sr: sr[0], reverse=True)
        for _, r in scored[:MOM_N]:
            picked.append({**r, "pick": "momentum"})
        for p in picked:
            r = rets.get(p["ticker"]) or {}
            # 시세가 비는 값(None)으로 스크리너 값을 덮지 않는다. 덮으면 시총이
            # 통째로 사라진다(실측: SharkNinja·Hormel 등이 0B 로 찍혔다).
            p.update({k: v for k, v in (quotes.get(p["ticker"]) or {}).items()
                      if v is not None})
            p["returns"] = r.get("returns", {})
            p["series"] = r.get("series", [])
            p["ohlc"] = r.get("ohlc", [])
            p["ohlc_m"] = r.get("ohlc_m", [])
            p["ohlc_w"] = r.get("ohlc_w", [])
        if picked:
            extras[sector] = picked

    # 전 섹터를 통틀어 추세·반등을 각각 SCREEN_N 자리씩. 섹터마다 자리를 주면
    # 아무도 안 오른 섹터에까지 억지로 종목을 앉히게 된다 — 시장 전체에서
    # 가장 뚜렷한 것만 골라야 '스크리닝'이다.
    taken = {h["ticker"] for hs in extras.values() for h in hs} | have
    for kind, pool, score, slots in (("trend", scr_trend, _trend_score, SCREEN_N),
                                     ("rebound", scr_reb, _rebound_score, SCREEN_N),
                                     # 초동을 맨 뒤에 둔다 — 추세·반등과 겹치는
                                     # 종목은 그쪽이 먼저 가져가고, 어느 쪽에도
                                     # 안 걸린 '아직 안 간' 종목만 여기 남는다.
                                     ("early", scr_early, _early_score, EARLY_N)):
        ranked = []
        for sector, r in pool:
            if r["ticker"] in taken:
                continue
            d = rets.get(r["ticker"]) or {}
            sc = score(d.get("returns"), d.get("ohlc"))
            if sc is not None:
                ranked.append((sc, sector, r, d))
        ranked.sort(key=lambda x: -x[0])
        for _, sector, r, d in ranked[:slots]:
            p = {**r, "pick": kind}
            p.update({k: v for k, v in (quotes.get(r["ticker"]) or {}).items()
                      if v is not None})
            p["returns"] = d.get("returns", {})
            p["series"] = d.get("series", [])
            p["ohlc"] = d.get("ohlc", [])
            p["ohlc_m"] = d.get("ohlc_m", [])
            p["ohlc_w"] = d.get("ohlc_w", [])
            extras.setdefault(sector, []).append(p)
            taken.add(r["ticker"])
    return extras


# ------------------------------------------------ 기업 개요·분기 실적
QUOTE_SUMMARY = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}"
FUNDAMENTALS = ("https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/"
                "finance/timeseries/{sym}")
# 실측(2026-08-03): quoteSummary 의 분기 손익은 4분기까지만 오고 영업이익이 비지만,
# fundamentals-timeseries 는 5분기치를 영업이익까지 채워서 준다.
_FUND_ITEMS = ("TotalRevenue", "OperatingIncome", "NetIncome", "BasicEPS")
# 분기와 연간을 한 요청으로 받는다 — type 만 더 붙이면 되므로 호출이 늘지
# 않는다. 한때 '야후가 섞으면 앞쪽만 준다'고 보고 요청을 나눴는데 오진이었다.
# 진짜 원인은 받아 온 연간을 종목에 옮겨 붙이지 않은 것이었다(아래 참고).
FUND_TYPES = ",".join([*("quarterly" + t for t in _FUND_ITEMS),
                       *("annual" + t for t in _FUND_ITEMS)])
# 야후가 실제로 어떤 항목을 돌려줬는지 모아 둔다 — 또 0건이면 추측 대신
# 응답에 뭐가 들어 있었는지 보고 고친다.
FUND_SEEN = set()
QUARTERS = 5
ANNUALS = 5              # 연간 실적 표에 싣는 연수
SUMMARY_MAX = 400        # 개요는 화면에서 읽을 만큼만 — 야후 원문은 2천 자에 이른다


def _fund_rows(rows, pre, n):
    """응답에서 분기/연간 표 한 벌. pre 는 'quarterly' 또는 'annual'."""
    rev = _fund_series(rows, pre + "TotalRevenue")
    op = _fund_series(rows, pre + "OperatingIncome")
    net = _fund_series(rows, pre + "NetIncome")
    eps = _fund_series(rows, pre + "BasicEPS")
    return [{"date": d, "revenue": rev.get(d), "op": op.get(d),
             "net": net.get(d), "eps": eps.get(d)}
            for d in sorted(rev or net or op)[-n:]]


def _fund_series(rows, key):
    out = {}
    for row in rows:
        for v in row.get(key) or []:
            if v and v.get("asOfDate") is not None:
                out[v["asOfDate"]] = (v.get("reportedValue") or {}).get("raw")
    return out


def _trim(text, limit=SUMMARY_MAX):
    """문장 중간에서 자르지 않는다 — 마지막 마침표까지만 남긴다."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    dot = max(cut.rfind(". "), cut.rfind("다. "), cut.rfind("함. "))
    return (cut[:dot + 1] if dot > limit * 0.5 else cut.rstrip() + "…")


# ---------------------------------------------------------- 실적 발표
# 종목별로 부르지 않고 기간으로 한 번만 부른다. 브리핑에 오르는 종목이
# 200개 가까워서 개별 호출은 무료 등급 분당 제한에 바로 걸린다.
EARN_URL = "https://finnhub.io/api/v1/calendar/earnings"
# 웹 '실적 발표·컨콜' 카드가 보는 창. 실적 시즌에는 3주면 들고 있는 종목
# 대부분이 한 번씩 지나간다. 텔레그램 브리핑은 이 중 최근 이틀치만 쓴다
# (notify.EARN_NEAR) — 캘린더는 기간 단위로 한 번만 부르므로 창을 넓혀도
# 호출 수는 그대로다.
EARN_BACK = 21           # 며칠 전까지 '나온 실적' 으로 볼 것인가
EARN_AHEAD = 7           # 며칠 뒤까지 '예정' 으로 보여줄 것인가
EARN_STEP = 3            # 며칠씩 끊어 받을 것인가(응답 상한을 피한다)
EARN_CAP = 1500          # 실측한 응답 행 상한 — 여기 닿으면 그 구간은 잘린다
EARN_MAX = 6             # 메시지에 싣는 줄 수(나온 것·예정 각각)
# 장전(before market open)·장후(after market close)·장중
EARN_WHEN = {"bmo": "장전", "amc": "장후", "dmh": "장중"}


def _finnhub_key():
    """시크릿 이름을 FINNHUB_API 로 두든 FINNHUB_API_KEY 로 두든 받는다."""
    for n in ("FINNHUB_API_KEY", "FINNHUB_API", "FINNHUB_TOKEN"):
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return ""


def fetch_earnings(tickers):
    """{"done": [...], "upcoming": [...]} — 실적 캘린더에서 우리 종목만 추린다.

    done   은 이미 나온 것(실제치가 있다), upcoming 은 아직 안 나온 것.
    컨센서스(epsEstimate·revenueEstimate)가 같은 응답에 들어 있어 대비까지
    한 번에 된다.
    """
    key = _finnhub_key()
    if not key:
        print("[실적] FINNHUB 키가 없어 생략")
        return {}
    want = {t.upper() for t in (tickers or [])}
    today = dt.date.today()
    start = today - dt.timedelta(days=EARN_BACK)
    end = today + dt.timedelta(days=EARN_AHEAD)

    # 한 번에 4주를 달라고 하면 응답이 1500행에서 잘린다 — 실측에서
    # 2026-10-06~11-03 을 요청했는데 10-22~11-03 만 왔다(1500행 정각).
    # 앞쪽(오래된 쪽)이 통째로 날아가 '발표' 가 35건에서 8건으로 줄었다.
    # 그래서 며칠씩 끊어 받아 합친다. 무료 등급은 분당 60회라 열 번쯤은
    # 문제가 없다.
    rows, seen = [], set()
    cut = start
    while cut <= end:
        last = min(cut + dt.timedelta(days=EARN_STEP - 1), end)
        try:
            r = requests.get(EARN_URL, headers=UA, verify=VERIFY, timeout=TIMEOUT,
                             params={"token": key, "from": cut.isoformat(),
                                     "to": last.isoformat()})
            if r.status_code != 200:
                print(f"::warning::[실적] 캘린더 HTTP {r.status_code} "
                      f"({cut}~{last}) — 무료 등급에서 막혔을 수 있다")
                cut = last + dt.timedelta(days=1)
                continue
            got = (r.json() or {}).get("earningsCalendar") or []
        except Exception as e:                     # noqa: BLE001
            print(f"::warning::[실적] 캘린더 실패({cut}~{last}): {type(e).__name__}")
            cut = last + dt.timedelta(days=1)
            continue
        if len(got) >= EARN_CAP:
            print(f"::warning::[실적] {cut}~{last} 가 {len(got)}행 — 상한에 닿았다. "
                  f"이 구간은 잘렸을 수 있다(EARN_STEP 을 줄여야 한다)")
        for x in got:
            k = ((x.get("symbol") or ""), (x.get("date") or ""))
            if k in seen:
                continue
            seen.add(k)
            rows.append(x)
        cut = last + dt.timedelta(days=1)
    if not rows:
        return {}

    done, up = [], []
    for x in rows:
        sym = (x.get("symbol") or "").upper()
        if sym not in want:
            continue
        row = {"ticker": sym, "date": x.get("date") or "",
               "when": EARN_WHEN.get((x.get("hour") or "").lower(), ""),
               "eps": x.get("epsActual"), "eps_est": x.get("epsEstimate"),
               "rev": x.get("revenueActual"), "rev_est": x.get("revenueEstimate")}
        # 수치가 왔으면 당연히 '발표', 안 왔어도 날짜가 지났으면 '발표' 다.
        # 캘린더가 실제치를 늦게(또는 끝내) 못 채우는 종목이 있는데, 그걸
        # '예정' 에 두면 지난 날짜가 발표 예정 목록에 남는다 — GD 가
        # 10/22 에 발표했는데 10/27 예정 틈에 끼어 있었다.
        said = row["eps"] is not None or row["rev"] is not None
        (done if (said or row["date"] < today.isoformat()) else up).append(row)
    done.sort(key=lambda r: r["date"], reverse=True)
    up.sort(key=lambda r: r["date"])
    noval = sum(1 for r in done if r["eps"] is None and r["rev"] is None)
    dates = sorted({(x.get("date") or "") for x in rows if x.get("date")})
    past = sum(1 for x in rows if (x.get("date") or "") < today.isoformat())
    print(f"::notice::[실적] 캘린더 {len(rows)}건"
          f"({dates[0] if dates else '?'}~{dates[-1] if dates else '?'}, "
          f"오늘 이전 {past}건) 중 우리 종목 — 발표 {len(done)}"
          f"(수치 미수신 {noval}) · 예정 {len(up)}")
    return {"done": done, "upcoming": up}


def fetch_company_info(tickers):
    """{티커: {"profile": {...}, "quarters": [...]}} — 기업 개요와 최근 5개 분기 실적.

    개요는 야후 assetProfile(영문), 실적은 fundamentals-timeseries 를 쓴다.
    종목 하나가 실패해도 그 종목만 비고 나머지는 그대로 나간다.
    """
    session, crumb = _crumb_session()
    if not (session and crumb):
        print("[info] crumb 실패 — 기업 개요·실적 생략")
        return {}
    # 5분기를 받으려면 2년 남짓 거슬러 올라가야 한다(분기 결산일 기준).
    # 연간은 5개년이 필요해 따로 더 멀리 잡는다.
    p2 = int(dt.datetime.now().timestamp())
    yr = 60 * 60 * 24 * 365
    # 연간 5개년에 맞춰 잡는다. 분기는 뒤에서 5개만 쓰므로 더 받아도 무방하다.
    p1y = p2 - int(yr * (ANNUALS + 1.2))

    def one(sym):
        info = {}
        try:
            r = session.get(QUOTE_SUMMARY.format(sym=sym),
                            params={"modules": "assetProfile", "crumb": crumb},
                            timeout=TIMEOUT)
            p = ((r.json().get("quoteSummary", {}).get("result") or [{}])[0]
                 .get("assetProfile") or {})
            if p:
                info["profile"] = {
                    # 원문은 한글로 다시 쓸 재료다. 잘라 버리면 되살릴 수 없어
                    # 따로 들고 간다(화면 payload 에는 싣지 않는다).
                    "summary_raw": " ".join((p.get("longBusinessSummary") or "").split()),
                    "summary": _trim(p.get("longBusinessSummary")),
                    "industry": p.get("industry") or "",
                    "employees": p.get("fullTimeEmployees"),
                    "website": p.get("website") or "",
                }
        except Exception:                          # noqa: BLE001
            pass
        try:
            r = session.get(FUNDAMENTALS.format(sym=sym),
                            params={"symbol": sym, "type": FUND_TYPES,
                                    "merge": "false", "period1": p1y,
                                    "period2": p2, "crumb": crumb},
                            timeout=TIMEOUT)
            rows = (r.json().get("timeseries") or {}).get("result") or []
            if len(FUND_SEEN) < 12:                # 앞 몇 종목만 모아도 충분하다
                FUND_SEEN.update(k for row in rows if isinstance(row, dict)
                                 for k in row if k != "meta")
            info["quarters"] = _fund_rows(rows, "quarterly", QUARTERS)
            info["annuals"] = _fund_rows(rows, "annual", ANNUALS)
        except Exception:                          # noqa: BLE001
            pass
        return sym, info

    with ThreadPoolExecutor(max_workers=8) as ex:
        out = dict(ex.map(one, tickers))
    got = sum(1 for v in out.values() if v.get("quarters"))
    gota = sum(1 for v in out.values() if v.get("annuals"))
    print(f"[info] 기업 개요·실적 분기 {got}/{len(tickers)}종목 · 연간 {gota}종목")
    if got and not gota:
        print("::warning::[info] 연간 실적 0건 — 야후 응답 항목: "
              + (", ".join(sorted(FUND_SEEN)[:12]) or "(비어 있음)"))
    return out


def attach_company_info(holdings):
    """holdings 각 종목에 profile·quarters 를 붙인다(제자리 수정)."""
    if not holdings:
        return holdings
    tickers = sorted({h["ticker"] for hs in holdings.values() for h in hs})
    info = fetch_company_info(tickers)
    for hs in holdings.values():
        for h in hs:
            i = info.get(h["ticker"]) or {}
            h["profile"] = i.get("profile") or {}
            h["quarters"] = i.get("quarters") or []
            h["annuals"] = i.get("annuals") or []
    return holdings


def fetch_kr_proxy():
    """한국증시 야간 프록시 — EWY(iShares MSCI South Korea, 미국장 거래).

    코스피200 야간선물 시세는 무료 소스가 없다(야후·네이버 모두 미제공,
    구 Eurex 연계 야간시장 종료 — 러너 프로브로 실측 확인). 대신 미국장에서
    거래되는 한국 ETF 의 등락을 야간 대용치로 쓴다. 프록시임을 표기한다.
    """
    o = yahoo_candles("EWY")
    s = [(r[0], r[4]) for r in o]
    return {"series": s, "ohlc": o, "ohlc_m": monthly_candles("EWY"),
            "last": s[-1][1], "chg_pct": pct_change(s),
            "returns": {k: _return_at(s, d) for k, d in RETURN_WINDOWS}}


def sort_sectors_by_cap(sectors, holdings):
    """섹터를 시가총액 큰 순으로 고정 정렬한다(제자리 정렬).

    등락률 순으로 두면 순서가 매일 바뀌어 어제 화면과 대조하기 어렵다.
    시총 순위는 거의 변하지 않으므로 사실상 고정된 자리표가 된다.
    섹터 전체 시총 대신 상위 보유종목 시총 합을 쓴다 — 순위는 같다.
    """
    if not sectors:
        return sectors
    holdings = holdings or {}

    def cap(s):
        # 주도주·워치리스트(pick 표시가 붙은 종목)는 자리표에서 뺀다.
        # 그것까지 더하면 그날 뽑힌 종목에 따라 섹터 순서가 다시 흔들린다.
        return sum((h.get("market_cap") or 0)
                   for h in holdings.get(s["symbol"], []) if not h.get("pick"))

    sectors.sort(key=cap, reverse=True)
    return sectors


# 유가. 야후 선물 티커를 그대로 쓴다 — 지수·환율과 같은 경로라 캔들·월봉·
# 시간별 시세 갱신까지 공짜로 따라온다.
# 중동산(두바이유)은 야후에 없다. 브렌트(북해)·WTI(미국)와 달리 두바이·오만은
# 장외 현물이라 무료 시세가 안 나온다 — 한국석유공사 페트로넷 같은 별도
# 소스가 필요하고, 그건 API 키가 있어야 한다.
OIL = [("CL=F", "WTI"), ("BZ=F", "브렌트유")]


def fetch_oil():
    """{이름: {series, ohlc, ohlc_m, last, chg_pct}}. 한 종목이 실패해도 나머지는 나간다."""
    out = {}
    with ThreadPoolExecutor(max_workers=len(OIL)) as ex:
        futs = {ex.submit(yahoo_candles, sym): (sym, name) for sym, name in OIL}
        for f, (sym, name) in futs.items():
            try:
                o = f.result()
            except Exception as e:                 # noqa: BLE001
                print(f"[oil] {name} 실패: {type(e).__name__}")
                continue
            if not o:
                continue
            s = [(r[0], r[4]) for r in o]
            out[name] = {"symbol": sym, "series": s, "ohlc": o,
                         "ohlc_m": monthly_candles(sym),
                         "last": s[-1][1], "chg_pct": pct_change(s),
                         "returns": {k: _return_at(s, d) for k, d in RETURN_WINDOWS}}
    return out


def fetch_fx():
    o = yahoo_candles("KRW=X")
    s = [(r[0], r[4]) for r in o]
    diff = s[-1][1] - s[-2][1] if len(s) > 1 else 0.0
    return {"series": s, "ohlc": o, "ohlc_m": monthly_candles("KRW=X"),
            "last": s[-1][1], "chg": diff}


# ------------------------------------------------------------- 美 국채
CNBC_URL = (
    "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
    "?symbols=US2Y|US10Y|US30Y&requestMethod=itv&noform=1&partnerId=2"
    "&fund=1&exthrs=1&output=json&events=1"
)
TENOR_LABEL = {"US2Y": "2yr", "US10Y": "10yr", "US30Y": "30yr"}
TENOR_CSVCOL = {"US2Y": "2 Yr", "US10Y": "10 Yr", "US30Y": "30 Yr"}


def _num(x):
    """'4.314%' / '-0.009' -> float"""
    if x is None:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", str(x).replace(",", ""))
    return float(m.group()) if m else None


def fetch_treasury_now():
    """CNBC 실시간 스냅샷: 금리(%)와 전일대비(bp)."""
    quotes = _get(CNBC_URL).json()["FormattedQuoteResult"]["FormattedQuote"]
    out = {}
    for q in quotes:
        sym = q["symbol"]
        last = _num(q.get("last"))
        if last is None:
            continue
        # CNBC 는 변동이 작으면 change 를 아예 안 준다(2년물이 UNCH 로 와서
        # 늘 0.0bp 로 표시됐다). 그때는 전일 종가와의 차이로 직접 계산한다.
        chg = _num(q.get("change"))
        if chg is None:
            prev = _num(q.get("previous_day_closing"))
            chg = (last - prev) if prev is not None else 0.0
        out[sym] = {
            "label": TENOR_LABEL[sym],
            "yield": last,
            "chg_bp": chg * 100.0,            # %p -> bp
            "asof": q.get("last_timedate"),
        }
    return out


CNBC_BARS = "https://ts-api.cnbc.com/harmony/app/charts/{rng}.json?symbol={sym}"


def _cnbc_bars(sym, rng):
    j = _get(CNBC_BARS.format(rng=rng, sym=sym)).json()
    out = []
    for b in (j.get("barData") or {}).get("priceBars") or []:
        try:
            d = dt.datetime.utcfromtimestamp(int(b["tradeTimeinMills"]) / 1000).date()
            o, h, l, c = (float(b[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        out.append((d, o, h, l, c, 0.0))
    return out


def _to_monthly(bars):
    """주봉·일봉을 월봉으로 — 시가는 첫 봉, 종가는 마지막 봉, 고저는 극값."""
    out = {}
    for d, o, h, l, c, v in bars:
        k = (d.year, d.month)
        if k not in out:
            out[k] = [d, o, h, l, c, v]
        else:
            m = out[k]
            m[0], m[2], m[3], m[4] = d, max(m[2], h), min(m[3], l), c
    return [tuple(v) for _, v in sorted(out.items())]


def fetch_treasury_ohlc():
    """미 국채 2·10·30년 금리 일봉(약 2년)과 월봉(10년) — 웹 캔들차트용.

    현재가를 주는 CNBC 의 차트 API 다. 재무부 CMT 는 하루 한 값(종가)뿐이라
    캔들을 못 그리고, 야후는 2년물이 없다(2YY=F 는 시가=고가=저가=종가로
    빈 봉만 온다 — 실측). '1Y' 가 일봉 2년치, '5Y' 가 주봉 10년치를 준다.
    """
    out = {}
    for sym in TENOR_CSVCOL:
        try:
            d = _cnbc_bars(sym, "1Y")
        except Exception as e:                     # noqa: BLE001
            print(f"[금리] {sym} 일봉 실패: {type(e).__name__}")
            continue
        try:
            m = _to_monthly(_cnbc_bars(sym, "5Y"))
        except Exception:                          # noqa: BLE001
            m = _to_monthly(d)
        if d:
            out[sym] = {"ohlc": d, "ohlc_m": m}
    return out


def fetch_treasury_history():
    """재무부 일별 CMT CSV에서 2/10/30년 2개년 시계열."""
    this_year = dt.date.today().year
    rows = []
    for y in (this_year - 2, this_year - 1, this_year):
        url = (
            "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            f"daily-treasury-rates.csv/{y}/all?type=daily_treasury_yield_curve"
            f"&field_tdr_date_value={y}&page&_format=csv"
        )
        try:
            text = _get(url).text
        except Exception:
            continue
        rows.extend(list(csv.DictReader(io.StringIO(text))))

    cutoff = dt.date.today() - dt.timedelta(days=730)
    hist = {sym: [] for sym in TENOR_CSVCOL}
    for row in rows:
        try:
            d = dt.datetime.strptime(row["Date"], "%m/%d/%Y").date()
        except (ValueError, KeyError):
            continue
        if d < cutoff:
            continue
        for sym, col in TENOR_CSVCOL.items():
            v = row.get(col, "").strip()
            if v:
                try:
                    hist[sym].append((d, float(v)))
                except ValueError:
                    pass
    for sym in hist:
        hist[sym].sort()
    return hist


# --------------------------------------------------------------- 국내 금리
# ---- 국내 금리 -------------------------------------------------------
# 쓰던 네이버 일별시세(finance.naver.com/marketindex/interestDailyQuote.naver)가
# 410 Gone 이 됐다. 네이버는 시장지표에서 금리를 통째로 걷어냈다(실측: 그
# 페이지에 IRR_ 참조가 0개). 그래서 두 경로로 바꾼다.
#
#   ① 한국은행 ECOS — 공식 통계. 국고채 3년과 회사채 AA- 3년을 일별
#      시계열로 준다. 무료지만 키를 등록해야 한다(샘플 키는 10건 제한 —
#      실측에서 ERROR-301 로 거절당했다).
#   ② 한경 데이터센터 — 키가 없을 때. 현재가와 전일비는 HTML 에 박혀 오지만
#      시계열이 없고 회사채 AA- 도 없다(실측: 34종 중 AA 0회).
#
# 둘 다 비면 경고를 남긴다. 네이버가 페이지를 없앤 것을 아무도 몰랐던 이유가
# '값이 없으면 카드를 조용히 건너뛴다' 였다.
ECOS_BASE = "https://ecos.bok.or.kr/api"
ECOS_STAT = "817Y002"            # 1.3.2.1. 시장금리(일별)
ECOS_YEARS = 2
# 키가 없을 때는 ECOS 가 공개해 둔 체험 키를 쓴다. 한 번에 10건까지라
# 2년 추이는 못 그리지만 최근 값·전일비와 회사채 AA-·스프레드는 나온다
# — 한경에는 회사채 AA- 가 없었다.
ECOS_SAMPLE = "sample"
ECOS_SAMPLE_MAX = 10
HK_RATES = "https://datacenter.hankyung.com/rates-bonds"
HK_ROW = re.compile(r'<span class="txt-en">([A-Z0-9]+)</span>'
                    r'[\s\S]{0,300}?data-value="(-?[\d.]+)"'
                    r'[\s\S]{0,200}?data-value="(-?[\d.]+)"')


# 키를 어느 이름으로 등록해 뒀는지 모를 때가 있다. 그 이름을 밖에서
# 조회할 방법이 없으므로(시크릿 API 가 막혀 있다) 흔한 이름을 다 받아 본다.
ECOS_KEY_NAMES = ("ECOS_API_KEY", "ECOS_KEY", "ECOS_TOKEN", "ECOS",
                  "BOK_API_KEY", "BOK_KEY", "BOK_ECOS_KEY",
                  "KOREA_BANK_API_KEY", "HANKOOK_BANK_API_KEY")


def _ecos_key():
    for n in ECOS_KEY_NAMES:
        v = (os.environ.get(n) or "").strip()
        if v:
            print(f"[금리] ECOS 키를 {n} 에서 찾았다")
            return v
    return ""


def _ecos_items(key):
    """{'govt_3y'·'govt_10y'·'corp_aa3y': 코드} — 항목 코드를 이름으로 찾는다.

    코드를 박아 두지 않는 이유는 한국은행이 항목을 다시 매길 수 있어서다.
    이름으로 찾으면 그때도 따라간다. 체험 키(sample)는 한 번에 10건까지만
    주므로 10건씩 넘겨 가며 찾는다.
    """
    step = ECOS_SAMPLE_MAX if key == ECOS_SAMPLE else 200
    pairs = []
    for start in range(1, 1 + step * (10 if key == ECOS_SAMPLE else 1), step):
        try:
            r = requests.get(f"{ECOS_BASE}/StatisticItemList/{key}/json/kr/"
                             f"{start}/{start + step - 1}/{ECOS_STAT}", timeout=TIMEOUT)
            got = re.findall(r'"ITEM_CODE":"([^"]+)","ITEM_NAME":"([^"]+)"', r.text)
        except Exception as e:                     # noqa: BLE001
            print(f"::warning::[금리] ECOS 항목목록 실패: {type(e).__name__}")
            break
        pairs += got
        out = _match_items(pairs)
        if not got or len(out) == 3:
            break
    out = _match_items(pairs)
    if not out:
        print(f"::warning::[금리] ECOS 항목 {len(pairs)}개에서 국고채·회사채를 "
              f"못 찾았다")
    return out


def _match_items(pairs):
    out = {}
    for code, name in pairs:
        n = name.replace(" ", "")
        if "국고채" in n and "(3년" in n and "govt_3y" not in out:
            out["govt_3y"] = code
        if "국고채" in n and "(10년" in n and "govt_10y" not in out:
            out["govt_10y"] = code
        if "회사채" in n and "AA-" in n and "3년" in n and "corp_aa3y" not in out:
            out["corp_aa3y"] = code
    return out


def _ecos_series(key, item):
    """[(날짜, 값)] — 2년치 일별. 체험 키면 최근 10영업일만.

    체험 키는 조회건수가 10을 넘으면 거절한다(ERROR-301). 건수를 10으로
    두면 기간 안의 '앞쪽' 10건이 오므로, 기간 자체를 13일로 줄여 그 안에
    영업일이 10일을 넘지 않게 한다 — 그래야 가장 최근 값이 잘리지 않는다.
    """
    today = dt.date.today()
    if key == ECOS_SAMPLE:
        start, n = (today - dt.timedelta(days=12)).strftime("%Y%m%d"), ECOS_SAMPLE_MAX
    else:
        start = (today - dt.timedelta(days=365 * ECOS_YEARS + 10)).strftime("%Y%m%d")
        n = 2000
    try:
        r = requests.get(f"{ECOS_BASE}/StatisticSearch/{key}/json/kr/1/{n}/"
                         f"{ECOS_STAT}/D/{start}/{today:%Y%m%d}/{item}",
                         timeout=TIMEOUT)
        rows = re.findall(r'"TIME":"(\d{8})","DATA_VALUE":"([^"]*)"', r.text)
    except Exception as e:                         # noqa: BLE001
        print(f"::warning::[금리] ECOS 조회 실패({item}): {type(e).__name__}")
        return []
    out = []
    for ts, v in rows:
        try:
            out.append((dt.datetime.strptime(ts, "%Y%m%d").date(), float(v)))
        except ValueError:
            pass
    return sorted(out)


def _hankyung_rates():
    """{심볼: (값, 전일비)} — 키가 없을 때 쓰는 현재가. 시계열은 없다."""
    try:
        r = requests.get(HK_RATES, headers=UA, timeout=TIMEOUT)
        if r.status_code != 200:
            print(f"::warning::[금리] 한경 HTTP {r.status_code}")
            return {}
    except Exception as e:                         # noqa: BLE001
        print(f"::warning::[금리] 한경 실패: {type(e).__name__}")
        return {}
    out = {}
    for sym, val, chg in HK_ROW.findall(r.text):
        if sym not in out:
            try:
                out[sym] = (float(val), float(chg))
            except ValueError:
                pass
    return out


def _snap(series, scale=100.0):
    if not series:
        return {"series": [], "last": None, "chg": None}
    last = series[-1][1]
    chg = (last - series[-2][1]) * scale if len(series) > 1 else 0.0
    return {"series": series, "last": last, "chg": chg}


def fetch_domestic():
    """국고채 3년, 회사채 AA- 3년, 그리고 그 스프레드."""
    key = _ecos_key() or ECOS_SAMPLE
    items = _ecos_items(key)
    ser = {k: _ecos_series(key, c) for k, c in items.items()}
    govt, corp = ser.get("govt_3y") or [], ser.get("corp_aa3y") or []
    if govt or corp:
        gmap = dict(govt)
        spread = [(d, (v - gmap[d]) * 100.0) for d, v in corp if d in gmap]
        print(f"[금리] ECOS({'체험 키' if key == ECOS_SAMPLE else '등록 키'}) — "
              f"국고채 {len(govt)}일 · 회사채 {len(corp)}일")
        if key == ECOS_SAMPLE:
            print("::warning::[금리] ECOS 체험 키(sample)로 최근 10영업일만 받았다 — "
                  "2년 추이는 ecos.bok.or.kr 무료 키를 ECOS_API_KEY 로 넣으면 그려진다")
        out = {"govt_3y": _snap(govt), "corp_aa3y": _snap(corp),
               "spread": {**_snap(spread, scale=1.0), "unit": "bp"}}
        if ser.get("govt_10y"):
            out["govt_10y"] = _snap(ser["govt_10y"])
        return out
    print("::warning::[금리] ECOS 에서 받은 값이 없다 — 한경으로 넘어간다")

    # ECOS 가 비면 현재가만이라도 띄운다
    hk = _hankyung_rates()
    if not hk:
        print("::warning::[금리] 국내 금리를 한 곳에서도 못 받았다 — 카드가 빈다")
        return {}
    print("::warning::[금리] 한경 현재가만 싣는다(회사채 AA-·추이 없음)")

    def one(sym):
        v = hk.get(sym)
        return ({"series": [], "last": v[0], "chg": v[1], "source": "한경"}
                if v else {"series": [], "last": None, "chg": None})

    out = {"govt_3y": one("KR3Y"), "govt_10y": one("KR10Y"), "cd_91": one("CD91")}
    print(f"[금리] 한경 — 국고3년 {out['govt_3y']['last']} · "
          f"국고10년 {out['govt_10y']['last']} · CD91 {out['cd_91']['last']}")
    return out


# ------------------------------------------------------------------ 전체
def collect_all():
    """모든 지표를 모아 하나의 dict로. 개별 실패는 errors에 남기고 계속 진행한다."""
    data, errors = {}, []

    def run(key, fn):
        try:
            data[key] = fn()
        except Exception as e:                     # noqa: BLE001
            errors.append(f"{key}: {type(e).__name__}: {e}")
            data[key] = None

    run("indices", fetch_indices)
    run("sectors", fetch_sectors)

    # 전 종목 시가총액·섹터(히트맵과 같은 재료). 섹터 상위 종목을 고르는
    # 기준이므로 보유목록보다 먼저 받는다.
    run("universe", fetch_market_universe)
    caps = {r["ticker"]: r["market_cap"]
            for rows in (data.get("universe") or {}).values() for r in rows}
    run("holdings", lambda: fetch_sector_holdings([s for s, _ in SECTORS], caps))
    sort_sectors_by_cap(data.get("sectors"), data.get("holdings"))

    # 시총 상위 뒤에 주도주·워치리스트를 붙인다. 실패해도 상위 종목은 그대로 나간다.
    run("extras", lambda: pick_extras(data.get("holdings"), data.get("universe")))
    for sym, extra in (data.get("extras") or {}).items():
        if data.get("holdings") is not None and sym in data["holdings"]:
            data["holdings"][sym].extend(extra)
    data.pop("universe", None)          # 7천 종목 목록은 이후 단계에서 안 쓴다

    # 웹 대시보드에서 종목을 눌렀을 때 보여줄 기업 개요와 분기 실적.
    # 실패해도 시세·차트는 그대로 나간다.
    run("company_info", lambda: attach_company_info(data.get("holdings")))
    data.pop("company_info", None)

    run("earnings", lambda: fetch_earnings(
        [h["ticker"] for hs in (data.get("holdings") or {}).values() for h in hs]))
    run("fx", fetch_fx)
    run("oil", fetch_oil)
    run("kr_proxy", fetch_kr_proxy)
    run("ust_now", fetch_treasury_now)
    run("ust_hist", fetch_treasury_history)
    run("ust_ohlc", fetch_treasury_ohlc)
    run("domestic", fetch_domestic)

    data["errors"] = errors
    data["asof"] = dt.datetime.now().astimezone()
    return data
