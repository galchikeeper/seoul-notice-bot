"""마이홈에 안 올라오는 공고를 직접 읽는 출처 둘(2026-11-30 추가).

- 청약홈(applyhome.co.kr) '오피스텔/민간임대' 목록: 공공지원민간임대·민간임대의 접수 기간이 표에 있다.
  예) 의왕 백운밸리 리젠시빌 란트(오늘 하루 접수)가 마이홈에 없어 놓쳤다.
- GH(경기주택도시공사) 주택 공고 목록: 안양냉천 경기행복주택·광명 포함 청년 매입임대가 마이홈에 없었다.

둘 다 로그인 없이 읽히는 공개 페이지다. 파싱은 순수 함수로 두어 저장한 HTML 로 시험한다.
경기도 시·군은 7곳(과천·안양·성남·광명·의왕·군포·하남)만 남긴다. 청약홈 표에는 경기 시·군 칸이 없어
단지명에 시·군 이름이 있을 때만 남긴다(없으면 놓칠 수 있음 — 한계로 둔다).
"""
from __future__ import annotations
import datetime as dt, re
import requests
from bs4 import BeautifulSoup

NEAR = ("과천", "안양", "성남", "광명", "의왕", "군포", "하남")
UA = {"User-Agent": "Mozilla/5.0 (compatible; seoul-notice-bot)"}
AH_URL = "https://www.applyhome.co.kr/ai/aia/selectOtherLttotPblancListView.do"
# 목록 행을 누르면 열리는 상세(입주자모집공고 정보) — 같은 값을 GET 으로 줘도 같은 공고가 열리는 것을 2026-12-01 에 직접 확인했다.
# 이 화면에 공급금액·일정과 공고문 PDF 링크(getAtchmnfl.do)가 있다.
AH_VIEW = ("https://www.applyhome.co.kr/ai/aia/selectPRMOLttotPblancDetailView.do"
           "?houseManageNo={hm}&pblancNo={pb}&houseSecd={sc}")
GH_LIST = "https://www.gh.or.kr/gh/announcement-of-salerental001.do"
GH_VIEW = GH_LIST + "?mode=view&articleNo={no}"
GH_DAYS = 14          # 이 기간 안에 올라온 글만 본다
GH_SKIP = re.compile(r"(결과|당첨|계약|발표|상가|용지|토지|산업시설|창고|수의계약|정정\s*공고\s*취소)")


def _d(s: str) -> dt.date | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s or "")
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3])) if m else None
    except (TypeError, ValueError):
        return None


def parse_applyhome(html: str, today: dt.date) -> list[dict]:
    """청약홈 목록 → 서울 + (경기 7곳 이름이 단지명에 있는) 임대 공고, 접수 마감 전인 것."""
    out = []
    for tr in BeautifulSoup(html, "html.parser").select("tbody tr[data-pbno]"):
        td = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
        if len(td) < 8:
            continue
        region, kind, name = td[0], td[1], tr.get("data-honm") or td[2]
        if "임대" not in kind:                       # 오피스텔·생활숙박시설 분양 등은 뺀다
            continue
        if region.startswith("서울") and "공공지원" in kind:
            continue                                  # 서울 공공지원민간임대=청년안심주택은 soco 가 읽는다(중복 방지)
        if not (region.startswith("서울") or (region.startswith("경기") and any(c in name for c in NEAR))):
            continue
        m = re.findall(r"\d{4}-\d{2}-\d{2}", td[6])
        begin, end = (_d(m[0]), _d(m[-1])) if m else (None, None)
        if end is None or end < today:
            continue
        hm, sc = tr.get("data-hmno") or tr["data-pbno"], tr.get("data-hsecd") or ""
        url = AH_VIEW.format(hm=hm, pb=tr["data-pbno"], sc=sc) if sc else AH_URL     # 상세 값이 없으면 목록 주소
        out.append({"id": tr["data-pbno"], "title": name, "kind": kind, "region": region, "company": td[3],
                    "posted": td[5], "begin": begin.isoformat() if begin else "", "end": end.isoformat(),
                    "url": url})
    return out


def parse_applyhome_view(html: str) -> list[dict]:
    """청약홈 상세 화면 → 타입별 [{label, area, prices:[{deposit(만원), rent}]}]. '공급대상'(타입·전용면적)과 '공급금액'(만원, 타입별 최고금액) 표를 잇는다.
    공공지원민간임대는 임대보증금만 있고 월 임대료 표가 없어 월세 칸은 '-' 로 둔다(공고문에 월세가 적혀 있는지는 읽지 않음)."""
    soup = BeautifulSoup(html or "", "html.parser")
    areas, prices, kinds = {}, {}, {}
    for tb in soup.select("table"):
        cap = (tb.find("caption").get_text(strip=True) if tb.find("caption") else "")
        for tr in tb.select("tr"):
            c = [x.get_text(" ", strip=True) for x in tr.find_all(["th", "td"])]
            if "공급대상" in cap:                         # 첫 행만 '주택구분' 칸이 있고 나머지는 rowspan 으로 빠져 칸 위치가 달라진다
                k = next((j for j, x in enumerate(c[:3]) if re.fullmatch(r"\d{2,3}[A-Z]{0,3}", x or "")), -1)
                if k >= 0 and k + 1 < len(c) and re.fullmatch(r"[\d.]+", c[k + 1] or ""):
                    areas[c[k]] = f"{float(c[k + 1]):.2f}".rstrip("0").rstrip(".")
                    kinds[c[k]] = c[0] if k == 2 else ""
            elif "공급금액" in cap and len(c) >= 3 and re.fullmatch(r"\d{2,3}[A-Z]{0,3}", c[1] or "") and re.fullmatch(r"[\d,]+", c[2] or ""):
                prices[c[1]] = int(c[2].replace(",", ""))
    return [{"kind": kinds.get(k, ""), "label": k, "area": areas.get(k, ""),
             "prices": [{"ratio": "-", "deposit": v, "rent": "-"}]} for k, v in prices.items() if k in areas]


def _yy(s: str) -> dt.date | None:
    m = re.match(r"(\d{2})\.(\d{1,2})\.(\d{1,2})", (s or "").strip())
    try:
        return dt.date(2000 + int(m[1]), int(m[2]), int(m[3])) if m else None
    except (TypeError, ValueError):
        return None


def parse_gh_list(html: str, today: dt.date) -> list[dict]:
    """GH 목록 → 최근 GH_DAYS 일 안의 '주택' 모집 글(번호·제목·게시일)."""
    out = []
    for tr in BeautifulSoup(html, "html.parser").select("tbody tr"):
        cat = tr.select_one("td.category")
        a = tr.select_one("td.title a")
        dte = tr.select_one("td.date")
        if not (cat and a and dte) or "주택" not in cat.get_text():
            continue
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        m = re.search(r"articleNo=(\d+)", a.get("href", ""))
        posted = _yy(dte.get_text())
        if not m or posted is None or (today - posted).days > GH_DAYS or "모집" not in title or GH_SKIP.search(title):
            continue
        out.append({"id": m[1], "title": title, "posted": posted.isoformat()})
    return out


def parse_gh_view(html: str, title: str = "") -> dict:
    """GH 상세 본문 → 대상 시·군(7곳 중), 접수 시작·마감(26.12.09. 꼴 날짜들 중 '접수기간' 뒤의 것)."""
    soup = BeautifulSoup(html, "html.parser")
    box = soup.select_one(".b-content-box") or soup
    text = re.sub(r"\s+", " ", box.get_text(" "))
    text = re.split(r"이전글\s*:", text)[0]               # 이전글·다음글 제목의 시·군·날짜가 섞이지 않게
    body = re.split(r"관련\s*문의", text)[0]               # 센터 관할 목록([광명, 수원…])에 속지 않게
    cities = [c for c in NEAR if c in body or c in title]
    if not cities:                                      # 본문·제목에 없으면 센터 관할 목록이라도 본다(청년 매입임대처럼 시·군을 관할로만 적는 글)
        cities = [c for c in NEAR if c in text]
    ds = []
    i = text.find("접수기간")
    if i < 0:
        i = text.find("신청기간")
    seg = re.split(r"신청\s*자격|관련\s*문의|발표|계약|당첨|제출\s*서류", text[i:i + 400])[0] if i >= 0 else ""
    for m in re.finditer(r"(\d{2})\.\s*(\d{1,2})\.\s*(\d{1,2})", seg):
        try:
            ds.append(dt.date(2000 + int(m[1]), int(m[2]), int(m[3])))
        except ValueError:
            pass
    apply_url = "https://apply.gh.or.kr/" if "apply.gh.or.kr" in text else ""     # 신청은 GH주택청약센터에서만(2026-12-01 확인: 65394·65397)
    return {"cities": cities, "apply_url": apply_url, "begin": min(ds).isoformat() if ds else "", "end": max(ds).isoformat() if ds else "",
            "text": text[:300]}


def _get(url: str) -> str:
    r = requests.get(url, headers=UA, timeout=40)
    r.raise_for_status()
    return r.text


def fetch_applyhome(today: dt.date) -> list[dict]:
    return parse_applyhome(_get(AH_URL), today)


def fetch_gh(today: dt.date, seen: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    """GH 새·최근 글 → (공고들, 읽기 실패한 글들[{id,title}]). 상세는 7곳 안인 것만 남기고, 마감이 지난 글은 뺀다.
    seen 에 있어도 접수 중이면 돌려준다(추적용). 실패한 글은 호출한 쪽이 '확인 실패'로 알리고 seen 에 올리지 않는다(2026-12-01)."""
    out = []
    fails: list[dict] = []
    for g in parse_gh_list(_get(GH_LIST), today):
        try:                                            # 글 1건 실패가 GH 전체 실패가 되지 않게
            v = parse_gh_view(_get(GH_VIEW.format(no=g["id"])), g["title"])
        except Exception:
            fails.append({"id": g["id"], "title": g["title"]})
            continue
        if not v["cities"]:
            continue
        if v["end"] and dt.date.fromisoformat(v["end"]) < today:
            continue
        out.append({**g, "cities": v["cities"], "begin": v["begin"], "end": v["end"],
                    "url": GH_VIEW.format(no=g["id"]), "apply_url": v["apply_url"]})
    if fails:
        print(f"gh: 상세 {len(fails)}건 읽기 실패 — {', '.join(f['id'] for f in fails)}")
    return out, fails
