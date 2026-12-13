"""공고문 글자(본문·PDF·이미지 OCR)에서 자격 조건을 뽑아 한 줄로 요약한다.

판정(맞다/안 맞다)은 하지 않는다. 공고문에 보이는 항목만 정해진 문형으로 적고, 없는 항목은 뺀다.
PDF 2단 배치·OCR 잡음 때문에 원문 문장을 그대로 옮기지 않고, 정해진 패턴에서 숫자·낱말만 꺼내 쓴다.
아무것도 못 찾으면 빈 목록 → 카드에는 '자격: 공고문 확인'.
"""
from __future__ import annotations
import io, re

import requests

UA = {"User-Agent": "Mozilla/5.0 (compatible; seoul-notice-bot/1.0)"}


def _ns(t: str) -> str:
    """공백·줄바꿈을 모두 지운다(OCR 이 글자마다 띄우고, PDF 는 줄을 아무 데서나 끊는다)."""
    return re.sub(r"\s+", "", t or "")


def _uniq(xs):
    out = []
    for x in xs:
        if x and x not in out:
            out.append(x)
    return out


def _money(s: str) -> str:
    """'4,542만원' · '3억4,500만원' → 그대로 보기 좋게."""
    return s.replace("만원", "만 원").replace("억", "억 ")


STD = "공고문 참고"        # 기준은 있는데 금액을 못 읽은 경우


def _eok(won: int) -> str:
    """251000000 → '2억 5,100만' · 45420000 → '4,542만'."""
    e, m = divmod(won // 10_000, 10_000)
    return " ".join(x for x in (f"{e}억" if e else "", f"{m:,}만" if m else "") if x) or "0"


def _newlywed_amount(ctx: str) -> bool:
    """금액 바로 앞 글자(ctx)에서 더 가까운 대상이 신혼·예비부부면 True — '신혼부부3억…이하청년2억…'의 청년 금액은 남긴다."""
    nw = max((m.end() for m in re.finditer(r"신혼|예비부부|구성될", ctx)), default=-1)
    yg = max((m.end() for m in re.finditer(r"청년", ctx)), default=-1)
    return nw > yg


def summarize(text: str) -> list[tuple[str, str]]:
    """공고문 글자 → [('나이', '만19~39세'), ('주택', '무주택 (세대원 전부)'), ...].
    중요한 순서(나이·주택·소득·자산·차량·거주·혼인·공급·입주·제한·대출·성별)로, 공고에 보이는 항목만."""
    t = _ns(text)
    if len(t) < 20:
        return []
    out: list[tuple[str, str]] = []

    # 나이 — '만 19세 이상 ~ 만 39세 이하' · '19세이상39세이하'
    ages = []
    for m in re.finditer(r"(만)?(\d{2})세이상[~∼\-]?(?:부터)?(만)?(\d{2})세이하", t):
        a, b = int(m.group(2)), int(m.group(4))
        if 15 <= a < b <= 80:
            ages.append(f"{'만' if m.group(1) or m.group(3) else ''}{a}~{b}세")
    if ages:
        out.append(("나이", " · ".join(_uniq(ages)[:2])))

    # 주택
    if re.search(r"무주택(?:요건|자|세대|청년|조건|이어야|여야)|주택을소유하지않", t):
        whole = re.search(r"세대원(?:전부|모두)[는은가이]?무주택", t)
        out.append(("주택", "무주택" + ("(세대원 전부)" if whole else "")))

    # 소득 — '월평균소득 100%' 들
    inc = _uniq(m.group(1) for m in re.finditer(r"월평균소득(?:액)?(?:의)?(\d{2,3})%", t)
                if 30 <= int(m.group(1)) <= 200)
    if inc:
        out.append(("소득", "월평균 " + "·".join(f"{x}%" for x in inc[:4]) + " 이하" + (" (유형별)" if len(inc) > 1 else "")))
    elif len(tiers := _uniq(re.findall(r"([1-3])순위(\d{2,3})%", t))) >= 2 and "월평균" in t:
        # 청년안심주택 특별공급: '1순위 100% / 2순위 110% / 3순위 120%' (도시근로자 가구원수별 월평균소득 대비)
        tiers = sorted(tiers)[:3]
        out.append(("소득", "월평균 " + "·".join(p for _, p in tiers) + "%"
                    + f"({tiers[0][0]}~{tiers[-1][0]}순위)"))
    elif re.search(r"소득기준[–\-:/]|소득기준에따라|소득\d분위기준|소득기준을", t):
        out.append(("소득", STD))

    # 자산 — '총자산 3억4,500만원 이하'
    # 신혼·예비부부 기준 금액은 싣지 않는다 — 같은 문장의 금액 앞 60자 안에 신혼·예비·구성될이 있으면 신혼 기준(2026-12-13 검수 1/2:
    # 청년안심주택 6718 '세대(예비 신혼부부의 경우 구성될)의 총 자산 가액 3억4,500만 원')
    ast = _uniq(m.group(1) for m in re.finditer(
        r"(?:총자산|보유자산|자산(?:가액|총액|기준)?)(?:이|은|는|합계|기준)?[가-힣]{0,4}?"
        r"(\d+억(?:[\d,]+만)?원|[\d,]{3,}만원)(?:이하|이내)", t)
        if not _newlywed_amount(re.split(r"[.。]", t[max(0, m.start() - 60):m.start(1)])[-1]))   # 같은 문장 안만
    if ast:
        out.append(("자산", "·".join(_money(x) for x in ast[:2]) + " 이하"))
    else:
        # 청년안심주택: '청년(본인) 자산기준은 30~39세 가구 금액' · '신혼부부 세대 자산기준은 소득3분위 금액' (금액은 표)
        a1 = re.search(r"청년\(본인\)자산기준은(\d{2}~\d{2})세가구", t)
        a2 = re.search(r"신혼부부\(구성될\)세대자산기준은소득(\d)분위", t)
        amt = re.search(r"(?<![\d,.])(\d{2,4})\s+(\d{2,4})\s+단위\s*:\s*백만\s*원", text or "")
        # 신혼부부 기준은 사용자 조건 밖이라 적지 않는다(2026-12-13) — 청년 기준만
        if amt and a1 and a2:          # 표 머리 순서: 청년 | (예비)신혼부부 | 비고 (단위: 백만원)
            out.append(("자산", f"청년 {_eok(int(amt.group(1)) * 1_000_000)}"))
        elif a1:
            out.append(("자산", f"청년 {a1.group(1)}세 가구 기준(금액 공고문 참고)"))
        elif a2:
            out.append(("자산", STD))
        elif re.search(r"자산기준[–\-:/]|자산기준에따라|자산기준을", t):
            out.append(("자산", STD))

    # 차량 — '기준자동차가액 4,542만원 이내' · '차량기준가액 4,542만원(이륜차포함) 이하'
    car = _uniq(m.group(1) for m in re.finditer(
        r"(?:자동차|차량)[가-힣]{0,6}?([\d,]{3,}만원)(?:\([^)]{0,10}\))?(?:이하|이내|미만)", t))
    if car:
        out.append(("차량", "·".join(_money(x) for x in car[:2]) + " 이하"))
    elif re.search(r"(?:자동차|차량)[가-힣()]{0,12}?(?:소유|보유)(?:가)?불가|무소유", t):
        out.append(("차량", "소유 불가"))
    elif re.search(r"자동차가액기준[을/]|자동차가액기준을", t):
        out.append(("차량", STD))

    # 거주 — 필수 거주지 · 우선순위
    city = lambda g: re.sub(r"^.*서울(?:특별)?시$", "서울시", g)     # '…않았지만서울시' 처럼 앞 글자가 붙어 잡힌 경우
    res = _uniq(city(m.group(1)) for m in re.finditer(
        r"(서울(?:특별)?시|[가-힣]{1,4}(?:구|시|군))(?:에)?(?:거주(?:하는|자|중인)?)(?:를|에게)?(?:[가-힣]{0,4})?우선", t))
    must = _uniq(city(m.group(1)) for m in re.finditer(r"(서울(?:특별)?시|[가-힣]{1,4}(?:구|시|군))에거주하는", t))
    live = []
    if must:
        live.append("·".join(must[:2]) + " 거주자")
    if res:
        live.append("우선 " + "·".join(res[:3]))
    else:
        r1 = re.search(r"1순위(?:지역)?(?:서울특별시|서울시)([가-힣]{1,4}구)(?:\d+호)?거주", t)
        if r1:
            live.append(f"1순위 {r1.group(1)}" + ("(소득 같을 때)" if "동일소득일경우지역순위" in t else ""))
    if live:
        out.append(("거주", " · ".join(live)))

    # 혼인 조건은 신혼부부 대상이라 사용자 조건 밖 — 자격 표에 싣지 않는다(2026-12-13 사용자 지시)

    # 예술인 — 사용자 조건(예술인). 공고문에 예술인 공급·자격이 언급되면 표에 알린다
    if re.search(r"예술인(?:특별공급|공급|우선|대상|자격|전용|가구|세대|에게|으로서)|예술활동증명|예술인복지법", t):
        out.append(("예술인", "예술인 대상 언급 있음 — 공고문 확인"))

    # 특별/일반 공급
    sp, gen = "특별공급" in t, "일반공급" in t
    if sp or gen:
        out.append(("공급", "·".join(x for x, y in (("특별", sp), ("일반", gen)) if y)))

    # 입주 시기
    mv = []
    m = re.search(r"(\d{4})년(\d{1,2})월(\d{1,2})일(?:이전|까지)입주", t) or \
        re.search(r"(?<!\d)(\d{2})\.(\d{1,2})\.(\d{1,2})\.?(?:이전|까지)입주", t)
    if m:
        mv.append(f"{int(m.group(2))}/{int(m.group(3))}까지 가능해야 함")
    m = re.search(r"계약(?:체결|결)?일로부터(\d{1,2})(주|개월|일)이내(?:에)?입주", t)
    if m:
        mv.append(f"계약 후 {m.group(1)}{m.group(2)} 이내")
    if mv:
        out.append(("입주", " · ".join(mv)))

    # 제한 — '임대사업자 문제로 … 대출 불가 시' 처럼 다른 뜻의 '사업자'는 빼고, 문장(…니다)을 넘어가지 않는다
    lim = []
    for w, label in (("법인", "법인"), ("(?<!임대)사업자", "사업자"), ("외국인", "외국인"), ("반려", "반려동물")):
        if re.search(w + r"(?:(?!니다)[^※■。]){0,20}?(?:불가|금지|불허)(?!능또는|시)", t):
            lim.append(label)
    if lim:
        out.append(("불가", "·".join(lim)))
    # '대출이 불가능 또는 일부 제한될 수' 같은 조건문은 빼고, '불가합니다'로 끝맺은 규정만
    if re.search(r"대출(?:신청)?(?:\([^)]{0,30}\))?(?:이|은)?불가(?:능)?합니다", t):
        out.append(("대출", "불가"))
    if re.search(r"여성(?:전용|만)", t):
        out.append(("성별", "여성만"))
    elif re.search(r"남성(?:전용|만)", t):
        out.append(("성별", "남성만"))
    return out


MORE = ("※", "그 밖은 공고문 확인")        # 공고 페이지 본문처럼 공고문 일부만 읽은 경우 끝에 붙인다


def line(items) -> str:
    """한 줄 요약(로그·카톡용)."""
    if not items:
        return "자격: 공고문 확인"
    return "자격: " + " · ".join(v if k == "※" else f"{k} {v}" for k, v in items)


def table_rows(items) -> list[tuple[str, str]]:
    """자격 표의 행 — 묶어서 짧게: 대상 / 소득·자산·차량 / 거주 / 공급 (+ 엘리스: 입주 / 제한).
    공고에 없는 항목은 행을 만들지 않는다. 대상별로 다르면 '청년 … / 신혼 …'으로 나눠 적는다."""
    d = dict(items)
    rows: list[tuple[str, str]] = []
    who = []
    if "나이" in d:
        who.append(d["나이"])
    for k in ("주택", "성별"):
        if k in d:
            who.append(d[k])
    if who:
        rows.append(("대상", " · ".join(who)))
    money = [(k, d[k]) for k in ("소득", "자산", "차량") if k in d]
    if money:
        same = len({v for _, v in money}) == 1 and money[0][1] == STD        # 셋 다 '공고문 참고'면 한 번만
        rows.append(("·".join(k for k, _ in money), STD if same else
                     " · ".join(f"{k} {v}" for k, v in money) if len(money) > 1 else money[0][1]))
    for k in ("예술인", "거주", "공급", "입주"):
        if k in d:
            rows.append((k, d[k]))
    lim = [f"{d['불가']} 불가"] if "불가" in d else []
    if "대출" in d:
        lim.append("대출 불가")
    if lim:
        rows.append(("제한", " · ".join(lim)))
    if any(k == "※" for k, _ in items):
        rows.append(("※", "그 밖은 공고문 확인"))
    return rows


def split_money(rows):
    """'소득·자산·차량' 한 행이 길어 칸에서 잘릴 때: '소득' / '자산·차량' 두 행으로 나눈다."""
    out = []
    for k, v in rows:
        if k.startswith("소득·") and " · " in v:
            first, rest = v.split(" · ", 1)
            out += [("소득", first.removeprefix("소득 ")),
                    (k.removeprefix("소득·"), rest if rest.count(" · ") else rest.split(" ", 1)[1])]
        else:
            out.append((k, v))
    return out


def box_lines(items) -> list[str]:
    """네모 칸(코드 블록) 예비 형식 — 표와 같은 묶음을 한 줄씩."""
    return [f"{k}  {v}" if k != "※" else f"※ {v}" for k, v in table_rows(items)]


# ─────────────────────────── 출처별 글자 가져오기 ───────────────────────────

def pdf_text(url: str, pages: int = 12, timeout: int = 90) -> str:
    from pdfparse import open_pdf
    r = requests.get(url, headers=UA, timeout=timeout)
    r.raise_for_status()
    with open_pdf(r.content) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages[:pages])


def html_text(url: str, timeout: int = 30) -> str:
    from bs4 import BeautifulSoup
    r = requests.get(url, headers=UA, timeout=timeout)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    for x in soup(["script", "style", "nav", "header", "footer"]):
        x.decompose()
    return soup.get_text("\n", strip=True)


def image_text(images: list[bytes]) -> str:
    """엘리스 공고문 이미지 전체 OCR(쪽 단위). '온라인 계약신청 방법 안내' 쪽은 자격 정보가 없어 건너뛴다."""
    import elyes_ocr as OCR
    if not OCR.available():
        return ""
    from PIL import Image
    out = []
    for b in images[:4]:
        try:
            im = Image.open(io.BytesIO(b)).convert("L")
        except Exception:
            continue
        im = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
        t = OCR._ocr(im, "kor+eng", 6)
        if "계약신청방법안내" in _ns(t)[:80]:
            continue
        out.append(t)
    return "\n".join(out)
