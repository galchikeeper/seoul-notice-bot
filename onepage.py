"""[변경 2026-12-18 3차] 임대주택 한 페이지 — 정적 HTML 한 파일(docs/index.html), 단지 목록 → 단지 상세 화면.

슬랙 발송 방식은 그대로 둔다(요약 + 공고별 메시지 + 마감임박 D-3~D-DAY 반복 알림). 이 모듈은 '보여주는 쪽'만 맡는다.
  entry(c, n, today, …)   카드 1장(c) + 공고 원본(n) → 페이지 항목 1개(JSON). 값은 카드·공고에 있는 것만 옮긴다
  upsert / touch / prune  state["page_items"] 저장소: 공고당 최신 상태 1개, 마감 다음 날 뺀다
  render_page             한 파일: 목록 3섹션(1 마감 임박 D-DAY·D-1 · 2 지금 신청 가능 · 3 예고, 섹션 간 중복 없음)
                          + 단지별 상세 화면(#n-<단지>). 누르면 상세로 이동, 뒤로 가면 목록 스크롤 위치 그대로
  button_payload          슬랙 요약 머리 줄 + [한 페이지로 보기] 버튼(Block Kit)
  publish                 docs/index.html 쓰기(배포는 워크플로의 GitHub Pages)
외부 라이브러리 없음. 스타일·스크립트는 파일 안에. 스크립트가 여는 순간의 한국 시각으로 섹션·배지·신청 버튼을 다시 계산한다
(파이썬 state_of·started 와 같은 규칙).
"""
from __future__ import annotations
import datetime as dt, hashlib, html, os, re
from pathlib import Path

KST = dt.timezone(dt.timedelta(hours=9))
WD = "월화수목금토일"
CHECK = "공고문 확인"                       # 모르는 값은 지어내지 않고 이 말로, 한 번만
ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
SOON_DAYS = 1                               # 마감 임박 섹션 = D-DAY · D-1 (슬랙 마감임박 알림은 bot.URGENT_DAYS=3 그대로)
DDAY_BADGE_DAYS = 3                         # 신청 가능 섹션에서 D-n 배지를 보이는 범위(슬랙과 같은 3일)
TITLE = "서울 임대주택 공고"


# ─────────────────────────── 값 정리 ───────────────────────────
def _e(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def _url(u) -> str:
    u = str(u or "").strip()
    return u if re.match(r"https?://", u) else ""


def _val(v) -> str:
    """카드의 빈 값·'확인 실패'·'-' → '공고문 확인'."""
    s = str(v if v is not None else "").strip()
    return CHECK if s in ("", "-", "—", "확인 실패", "확인", "None", "확인 필요") else s


def _md(d, with_time: bool = True, wd: bool = True) -> str:
    s = f"{d.month}/{d.day}" + (f"({WD[d.weekday()]})" if wd else "")
    if with_time and isinstance(d, dt.datetime):
        s += f" {d:%H:%M}"
    return s


def _parse_when(text, today: dt.date) -> tuple[dt.datetime | None, bool]:
    """'12/21(월) 10:00' · '2026-12-23' · '2026.12.23 17:00' · datetime → (datetime, 시각이 적혀 있었는지).
    월/일만 있으면 연도는 today 기준(연말·연초 걸침 보정)."""
    if isinstance(text, dt.datetime):
        return text.replace(tzinfo=None), True
    if isinstance(text, dt.date):
        return dt.datetime.combine(text, dt.time(0)), False
    s = str(text or "")
    m = re.search(r"(20\d{2})[-.]\s*(\d{1,2})[-.]\s*(\d{1,2})\.?(?:\s*(?:\([^)]*\))?\s*T?(\d{1,2}):(\d{2}))?", s)
    if m:
        return dt.datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4] or 0), int(m[5] or 0)), bool(m[4])
    m = re.match(r"\s*(\d{1,2})/(\d{1,2})(?:\([^)]*\))?\s*(?:(\d{1,2}):(\d{2}))?", s)
    if not m:
        return None, False
    d = dt.datetime(today.year, int(m[1]), int(m[2]), int(m[3] or 0), int(m[4] or 0))
    base = dt.datetime.combine(today, dt.time(12))
    if (base - d).days > 180:
        d = d.replace(year=d.year + 1)
    elif (d - base).days > 180:
        d = d.replace(year=d.year - 1)
    return d, bool(m[3])


def _iso(d) -> str:
    if d is None:
        return ""
    if not isinstance(d, dt.datetime):
        d = dt.datetime.combine(d, dt.time(0))
    return d.strftime("%Y-%m-%dT%H:%M")


def _from_iso(s) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M") if s else None
    except (ValueError, TypeError):
        return None


def _num(s) -> list[float]:
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", str(s or ""))]


def _fmt(x: float) -> str:
    return f"{x:,.1f}".rstrip("0").rstrip(".")


def _range(vals) -> str:
    """금액 범위. 단위는 부르는 쪽이 붙인다(목록은 칸 머리에 '만원', 상세는 값마다 '만원')."""
    nums = [x for v in vals if _val(v) != CHECK for x in _num(v)]
    if not nums:
        return ""
    lo, hi = min(nums), max(nums)
    return _fmt(lo) if lo == hi else f"{_fmt(lo)}~{_fmt(hi)}"


# ─────────────────────────── 출처 · 이름 · 키 ───────────────────────────
_SRC = {"soco": "청년안심주택", "myhome": "마이홈·LH", "elyes": "롯데 엘리스", "sh": "SH",
        "applyhome": "청약홈", "gh": "GH", "hillstate": "민간임대", "spacereits": "민간임대"}


def src_of(n: dict) -> str:
    return n.get("source") or "soco"          # 청년안심주택 추적 행은 source 가 비어 있다


def src_label(n: dict) -> str:
    t = f"{n.get('raw_title') or ''} {n.get('title') or ''}"
    if "사회주택" in t:
        return "사회주택"
    return _SRC.get(src_of(n), src_of(n))


def page_key(n: dict) -> str:
    """같은 공고 = 같은 키. 예고 카드('<번호>:preview')와 본 카드('<번호>')를 하나로 합친다."""
    k = str(n.get("board_id") or n.get("url") or "")
    return k[: -len(":preview")] if k.endswith(":preview") else k


def slug_of(key: str, src: str) -> str:
    tail = key.split(":")[-1]
    if not re.fullmatch(r"\d{1,12}", tail):
        tail = hashlib.sha1(key.encode()).hexdigest()[:10]
    return f"{src}-{tail}"


def _name(c: dict, n: dict) -> str:
    if n.get("name") and not str(n["name"]).startswith("마이홈 — "):
        return str(n["name"])                     # 봇이 정리한 단지명(엘리스 '독산역 롯데캐슬' 등)
    cap = c.get("caption") or ""
    if cap.endswith(" 임대조건"):
        return cap[: -len(" 임대조건")]
    top = re.sub(r"^(⏳ 예고|⚠️ D-\S+|🆕 신규) · ", "", c.get("top") or "")
    return (top.split(" · ")[0] if top else "") or n.get("name") or "공고"


def _supply(s: str) -> str:
    """'총 299세대 중 금회 추가모집 … 5세대 (일반공급 5세대)' → '5세대',
    '총 254세대 중 … 예비자 모집' → '예비자 모집'(총 세대수는 모집 수가 아니라서 목록에 쓰지 않는다)."""
    s = re.sub(r"\s+", " ", s or "")
    if not s:
        return ""
    m = re.search(r"중\D*?(\d[\d,]*)\s*세대", s)
    if m:
        return f"{m[1]}세대"
    if "예비" in s:
        return "예비자 모집"
    m = re.search(r"(\d[\d,]*)\s*세대", s)
    return f"{m[1]}세대" if m else ""


# 슬랙 표 머리(bot.slack_item · elyes_slack_item 의 head) → 페이지 칸 이름
_COL = {"타입": "type", "전용㎡": "area", "대상": "kind", "보증금 비율": "ratio",
        "보증금(만원)": "deposit", "월세(만원)": "rent", "구분": "group",
        "층": "floor", "향": "dir", "용도": "use", "세대수": "units"}
HEAD_FULL = ["타입", "전용㎡", "대상", "보증금 비율", "보증금(만원)", "월세(만원)"]
_EXTRA = (("group", "구분"), ("floor", "층"), ("dir", "향"), ("use", "용도"), ("units", "세대수"))


def _types(c: dict) -> list[dict]:
    head = c.get("head") or HEAD_FULL
    out = []
    for r in c.get("rows") or []:
        t = {_COL.get(h, h): (r[i] if i < len(r) else "") for i, h in enumerate(head)}
        if all(_val(v) == CHECK for v in t.values()):     # '표를 읽지 못함' 대체 행 — 비고에 이미 적힘
            continue
        out.append(t)
    return out


def _groups(types: list[dict]) -> list[dict]:
    """보증금 비율마다 한 행인 표 → 타입(타입·전용·대상·구분…)별 카드 하나(JSON 으로 저장 가능한 dict)."""
    groups: dict[tuple, dict] = {}
    for t in types:
        key = (t.get("type"), t.get("area"), t.get("kind")) + tuple(t.get(k) for k, _ in _EXTRA)
        g = groups.setdefault(key, {"type": _val(t.get("type")), "area": _val(t.get("area")),
                                    "kind": _val(t.get("kind")),
                                    "extra": [[h, _val(t.get(k))] for k, h in _EXTRA
                                              if _val(t.get(k)) != CHECK],
                                    "prices": []})
        ratio = _val(t.get("ratio"))
        g["prices"].append([ratio if ratio not in (CHECK, "기준") else "", _val(t.get("deposit")), _val(t.get("rent"))])
    return list(groups.values())


def _schedule_soco(body: str) -> list[list[str]]:
    """청년안심주택 공고 본문의 [공급일정] 줄 → [[이름, 값]]. 청약신청 줄은 신청 시작·마감 줄과 겹쳐서 뺀다."""
    m = re.search(r"\[공급일정\](.*?)(?:\n\[|$)", body or "", re.S)
    if not m:
        return []
    out = []
    for part in m[1].split("■")[1:]:
        k, _, v = part.partition(":")
        k, v = re.sub(r"\s+", " ", k).strip(), re.sub(r"\s+", " ", v).strip()
        if not k or not v or re.search(r"청약신청|신청접수", k):
            continue
        v = re.sub(r"(?:[‘'`]\d{2}\.\s*)?(\d{1,2})\.\s*(\d{1,2})\.\s*\((.)\)",
                   lambda x: f"{int(x[1])}/{int(x[2])}({x[3]})", v)
        out.append([k, v])
    return out


# ─────────────────────────── 카드 → 페이지 항목 ───────────────────────────
def entry(c: dict, n: dict, today: dt.date, *, apply_url: str = "", check: str | None = None,
          now: dt.datetime | None = None) -> dict:
    """카드 1장 → 페이지 항목(JSON). 새 값은 만들지 않고 카드(c)·공고(n)에 있는 값만 옮긴다.
    check: 'ok' 자동 점검 통과 · 'fail' 실패 · 'pending' 점검 전(가벼운 항목) · 'mac' 맥북에서 점검(마이홈)."""
    now = now or dt.datetime.now(KST).replace(tzinfo=None)
    src = src_of(n)
    key = page_key(n)
    sc = n.get("ely_sched") or {}
    a0, a1 = sc.get("apply") or (None, None)
    if src == "elyes" and (a0 or a1):
        start, st = _parse_when(a0, today) if a0 else (None, False)
        end, et = _parse_when(a1, today) if a1 else _parse_when(n.get("deadline"), today)
    else:
        start, st = _parse_when(n.get("apply_start"), today)
        end, et = _parse_when(n.get("deadline"), today)
    groups = _groups(_types(c))
    # [변경 3차 · 버그] 어느 타입에도 없는 칸(전용면적·대상)은 타입마다 되풀이하지 않고 상세 위에 한 번만 '공고문 확인'
    missing = [h for k, h in (("area", "전용면적"), ("kind", "대상")) if groups and all(g[k] == CHECK for g in groups)]
    deps = [p[1] for g in groups for p in g["prices"]]
    rents = [p[2] for g in groups for p in g["prices"]]
    tl: list[list[str]] = []
    if start:
        tl.append(["신청 시작", _md(start, st)])
    tl.append(["신청 마감", _md(end, et) if end else CHECK])
    if src == "elyes":
        if sc.get("winner"):
            w, wt = _parse_when(sc["winner"], today)
            tl.append(["발표", _md(w, wt)])
        c0, c1 = sc.get("contract") or (None, None)
        if c1:   # [변경 3차 · 버그] 독산역 롯데캐슬: 계약 시작=끝이면 하루(12/21)만 — 봇 데이터(슬랙과 같은 값) 그대로
            d0, _ = _parse_when(c0, today) if c0 else (None, False)
            d1, _ = _parse_when(c1, today)
            tl.append(["계약", (f"{_md(d0, False)} ~ " if d0 and d0.date() != d1.date() else "") + _md(d1, False)])
    else:
        tl += _schedule_soco(n.get("body") or "")
    if len(tl) <= 2:
        tl.append(["발표·계약", CHECK])
    from eligibility import table_rows            # 슬랙 자격 표와 같은 묶음(대상/소득·자산·차량/거주/공급/입주/제한)
    elig = [list(x) for x in table_rows(c.get("elig_items") or [])]
    gate = [str(g) for g in c.get("gate") or []]
    if check is None:
        check = "fail" if gate else "ok"
    flags = [f.replace("확인 필요", CHECK) for f in c.get("flags") or []
             if not f.startswith(("⏳ 신청 시작 전", "⌛", "⏰"))     # 시작 전·마감 시각은 버튼·배지가 대신 알린다
             and not f.startswith("📐 면적 확인")]                   # 면적 모름은 위 한 줄(missing)이 대신
    note = re.sub(r"^단위: 만원( · )?", "", c.get("note") or "")
    note = " · ".join(p for p in note.split(" · ")
                      if p and not re.match(r"(신청|발표|계약) |신청 일정", p) and p != "보증금 비율마다 한 행")
    # [변경 3차 · 버그] 공고문 사본 버튼은 1개 — 그림이 여러 장(엘리스 JPG 2쪽)이어도 첫 파일만
    f0 = next((f for f in (c.get("files") or []) if _url(f.get("url"))), None)
    return {
        "key": key, "slug": slug_of(key, src), "src": src, "src_label": src_label(n),
        "name": _name(c, n),
        "start": _iso(start), "start_t": bool(start) and st, "end": _iso(end), "end_t": bool(end) and et,
        "supply": _supply(n.get("supply") or ""), "supply_full": re.sub(r"\s+", " ", n.get("supply") or ""),
        "deposit": _range(deps), "rent": _range(rents),
        "types": groups, "missing": missing, "elig": elig, "timeline": tl,
        "gate": gate, "check": check, "flags": flags, "note": note,
        "addr": n.get("addr") or "", "station": n.get("station") or "",
        "apply_url": _url(apply_url or c.get("apply_url") or ""),
        "notice_url": _url(c.get("notice_url") or n.get("url") or ""),
        "file": {"url": f0["url"], "kind": str(f0.get("kind") or "").upper()} if f0 else None,
        "light": check in ("pending", "mac"), "updated": _iso(now), "seen": str(now.date()),
    }


# ─────────────────────────── 저장소(state["page_items"]) ───────────────────────────
def upsert(store: dict, it: dict) -> None:
    """공고당 1개 — 최신 항목이 이긴다. 새 항목이 가벼운(점검 전) 것이고 저장된 쪽이 카드에서 온 것이면 일정만 갱신."""
    old = store.get(it["key"])
    if old and it.get("light") and not old.get("light"):
        touch(old, it)
        return
    if old and not it["types"] and old.get("types"):          # 이번에 표를 못 읽었으면 지난번 값 유지
        it = {**it, "types": old["types"], "missing": old.get("missing", []),
              "deposit": old.get("deposit", ""), "rent": old.get("rent", "")}
    store[it["key"]] = it


def touch(old: dict, new: dict) -> None:
    """같은 공고의 일정(신청 시작·마감)·신청 링크가 바뀌었으면 반영하고 '본 날'을 갱신한다."""
    for k in ("start", "start_t", "end", "end_t", "apply_url"):
        if new.get(k):
            old[k] = new[k]
    old["seen"] = new.get("seen") or old.get("seen")
    if new.get("tried"):                      # 오늘 공고문을 이미 한 번 읽었다는 표시(하루 한 번만 다시 읽기)
        old["tried"] = new["tried"]


def _end_eff(it):
    d = _from_iso(it.get("end"))
    if d and not it.get("end_t"):
        d = d.replace(hour=23, minute=59)                       # 시각이 없으면 그 날 끝까지
    return d


def _start_eff(it):
    return _from_iso(it.get("start"))                          # 시각이 없으면 그 날 00:00부터


def _idnum(k: str) -> int:
    m = re.findall(r"\d+", k)
    return int(m[-1]) if m else 0


def prune(store: dict, now: dt.datetime) -> None:
    """마감 하루 뒤 삭제 · 마감을 모르는 항목은 7일 동안 안 보이면 삭제 ·
    같은 출처·이름·마감인 공고(마이홈 '하남시 장기전세' 21662/21680 처럼 같은 공고가 번호만 다르게 두 번)는 하나만(번호 큰 쪽)."""
    for k, it in list(store.items()):
        end = _end_eff(it)
        if (end and end < now - dt.timedelta(days=1)) or (
                not end and (it.get("seen") or "") < str((now - dt.timedelta(days=7)).date())):
            del store[k]
    keep: dict[tuple, str] = {}
    for k in sorted(store, key=lambda k: (bool(store[k].get("light")), -_idnum(k))):
        it = store[k]
        sig = (it["src"], it["name"], it.get("end"))
        if sig in keep:
            del store[k]
        else:
            keep[sig] = k


# ─────────────────────────── 지금 상태(섹션·배지·버튼) ───────────────────────────
def state_of(it: dict, now: dt.datetime) -> tuple[str, int | None]:
    """('pre' 예고 | 'open' 지금 신청 가능 | 'soon' 마감 임박 | 'closed' 마감, 남은 일수).
    페이지 스크립트 st() 와 같은 규칙."""
    s, e = _start_eff(it), _end_eff(it)
    if e and now > e:
        return "closed", None
    d = (e.date() - now.date()).days if e else None
    if d is not None and d <= SOON_DAYS:      # [변경 3차] 오늘·내일 마감은 시작 전이어도 '마감 임박' (버튼은 started()로 따로 판단)
        return "soon", d
    if s and now < s:
        return "pre", None
    return "open", d


def started(it: dict, now: dt.datetime) -> bool:
    """신청 시작 시각이 지났는지. 시작 정보가 없으면 시작한 것으로 본다(슬랙 신청하기 버튼과 같은 기준)."""
    s = _start_eff(it)
    return not s or now >= s


def badge_text(sec: str, d: int | None) -> str:
    if sec == "soon":
        return "D-DAY" if d == 0 else f"D-{d}"
    if sec == "pre":
        return "예고"
    if sec == "closed":
        return "마감"
    if d is None or d > DDAY_BADGE_DAYS:
        return "신청 중"
    return "D-DAY" if d == 0 else f"D-{d}"


def period_text(it: dict) -> str:
    s, e = _from_iso(it.get("start")), _from_iso(it.get("end"))
    if s and e:
        tail = f"{e:%H:%M}" if s.date() == e.date() and it.get("end_t") else _md(e, it.get("end_t"))
        return f"{_md(s, it.get('start_t'))} ~ {tail}"
    if e:
        return f"~ {_md(e, it.get('end_t'))}"
    return CHECK


def period_short(it: dict) -> tuple[str, str]:
    """[변경 3차] 목록 2줄째용 신청 기간(요일 없이 짧게). (시작 부분, 마감 부분) — 마감 부분은 마감 임박일 때 빨갛게."""
    s, e = _from_iso(it.get("start")), _from_iso(it.get("end"))
    if e:
        if s and s.date() == e.date():            # 당일 접수: 12/18 10:00~15:00
            return _md(s, it.get("start_t"), False) + "~", (f"{e:%H:%M}" if it.get("end_t") else "")
        end = _md(e, it.get("end_t"), False)      # 시작은 날짜만(시작 시각은 예고 버튼과 상세에), 마감은 시각까지
        return ((_md(s, False, False) + "~") if s else "~"), end
    return (_md(s, it.get("start_t"), False) + " 시작", "") if s else ("", "")


def money_text(it: dict) -> str:
    """목록 2줄째 대표 금액. 보증금/월세 범위 + 만원. 없는 쪽은 적지 않는다(상세에서 '공고문 확인' 한 번)."""
    dep, rent = it.get("deposit"), it.get("rent")
    if dep and rent:
        return f"{dep}/{rent}만원"
    if dep:
        return f"보증금 {dep}만원"
    if rent:
        return f"월세 {rent}만원"
    return ""


# ─────────────────────────── 스타일 · 스크립트 ───────────────────────────
CSS = """
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#f2f4f7;color:#191f28;font:16px/1.6 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Pretendard","Noto Sans KR","Malgun Gothic",sans-serif;word-break:keep-all;overflow-wrap:anywhere}
a{color:inherit}
[hidden]{display:none!important}
.wrap{max-width:720px;margin:0 auto;padding:0 16px 48px}
.cover{background:#1b64da;color:#fff;margin:0 -16px;padding:24px 20px 20px}
.cover .date{margin:0;font-size:14px;line-height:1.5;opacity:.85}
.cover h1{margin:4px 0 14px;font-size:24px;line-height:1.3;letter-spacing:-.02em}
.counts{display:flex;gap:8px;margin:0;padding:0;list-style:none}
.counts li{flex:1;min-width:0;background:rgba(255,255,255,.14);border-radius:12px;padding:8px 12px}
.counts b{display:block;font-size:22px;line-height:1.3}
.counts span{font-size:13px;line-height:1.4;opacity:.92}
.cover .sub{margin:12px 0 0;font-size:13px;line-height:1.5;opacity:.85}
.sec{margin-top:24px}
.sec h2{display:flex;align-items:baseline;gap:8px;margin:0 2px 8px;font-size:18px;line-height:1.4;letter-spacing:-.01em}
.sec h2 .n{font-size:15px;color:#1b64da}
.sec h2 small{margin-left:auto;font-weight:400;color:#6b7684;font-size:13px}
.list{background:#fff;border-radius:16px;overflow:hidden;box-shadow:0 1px 2px rgba(0,0,0,.05)}
.row{position:relative;display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:2px 10px;padding:10px 12px 10px 14px;border-top:1px solid #eef0f3}
[data-list] .row:first-child{border-top:0}
.row:hover{background:#f9fafb}
.row .l1{display:flex;align-items:center;gap:6px;min-width:0}
.row .nm{min-width:0;font-size:15px;font-weight:600;line-height:1.45;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-decoration:none}
.row .nm::after{content:"";position:absolute;inset:0}
.row .l1 .ng,.row .l1 .src,.row .l1 .badge{flex:none}
.row .l2{grid-column:1;display:flex;min-width:0;font-size:13px;line-height:1.45;color:#4e5968;white-space:nowrap;overflow:hidden}
.row .l2>span{flex:none}.row .l2>.mo{flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis}.row .l2>.su{flex:0 100 auto;min-width:0;overflow:hidden;text-overflow:ellipsis}
.row .l2 i{font-style:normal;color:#b0b8c1;padding:0 4px}
.row[data-sec=soon] .l2 .end{color:#e03131;font-weight:700}
.row .slot{grid-column:2;grid-row:1/span 2;position:relative;z-index:1;display:flex;justify-content:flex-end}
.empty{margin:0;padding:16px;font-size:14px;line-height:1.5;color:#8b95a1}
.badge{display:inline-block;min-width:46px;padding:2px 6px;border-radius:7px;font-size:13px;font-weight:700;line-height:1.5;text-align:center;white-space:nowrap}
.b-soon{background:#f04452;color:#fff}.b-d1{background:#ff8a3d;color:#fff}.b-dn{background:#fff0e6;color:#e8590c}
.b-open{background:#e7f8f0;color:#0e9f6e}.b-pre{background:#e8f3ff;color:#1b64da}.b-closed{background:#e5e8eb;color:#8b95a1}
.src{display:inline-block;padding:1px 7px;border-radius:999px;background:#f2f4f7;color:#4e5968;font-size:12px;line-height:1.6;white-space:nowrap}
.ng{display:inline-block;width:16px;height:16px;border-radius:50%;background:#ff922b;color:#fff;font-size:11px;line-height:16px;text-align:center;font-weight:700}
.chk{font-size:13px;white-space:nowrap}.chk.ok{color:#0f9d58}.chk.fail{color:#d9480f}.chk.pending,.chk.mac{color:#8b95a1}
.btn{display:inline-flex;justify-content:center;align-items:center;min-height:36px;padding:6px 12px;border-radius:10px;font-size:14px;font-weight:600;line-height:1.3;text-align:center;text-decoration:none;white-space:nowrap;background:#f2f4f7;color:#333d4b;border:0}
.btn.go{background:#0e9f6e;color:#fff}
.btn.off{background:#e5e8eb;color:#8b95a1;cursor:not-allowed}
.btn.sub{min-height:32px;padding:4px 10px;font-size:13px;font-weight:500;background:#fff;border:1px solid #d1d6db;color:#4e5968}
.row .btn{width:72px;min-height:38px;padding:4px 4px;font-size:13px;line-height:1.25;white-space:normal;flex-direction:column}
.btn span{white-space:nowrap}
.src .sh{display:none}
@media(max-width:559px){.row .l2{font-size:12px}.row[data-sec=pre] .l2 .end .t{display:none}.row .src .lg{display:none}.row .src .sh{display:inline}.row .badge{min-width:40px;padding:2px 5px}.row{padding-left:12px;gap:2px 8px}.row .l1{gap:5px}}
footer{margin:28px 2px 0;font-size:13px;line-height:1.6;color:#6b7684}
@media(min-width:752px){.cover{margin:0;border-radius:0 0 24px 24px;padding:28px 28px 22px}}
/* 상세 화면: 자바스크립트가 없어도 #n-… 주소로 열리게 :target 도 함께 */
.view{display:none}
.view.on,html:not(.js) .view:target{display:block}
html:not(.js) body:has(.view:target) #list{display:none}
.gone{margin:12px 2px 0;padding:10px 12px;border-radius:12px;background:#fff;font-size:14px;line-height:1.5;color:#4e5968}
.top{padding:14px 0 6px;font-size:15px}
.top a{color:#1b64da;text-decoration:none;font-weight:600}
.head{background:#fff;border-radius:18px;padding:18px;box-shadow:0 1px 2px rgba(0,0,0,.05)}
.chips{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.head h1{margin:8px 0 4px;font-size:22px;line-height:1.35;letter-spacing:-.02em}
.head .per{margin:0;font-size:15px;line-height:1.55;color:#333d4b}
.head .per b{font-weight:600}
.cta{margin-top:14px}
.cta .btn{width:100%;min-height:50px;font-size:16px;border-radius:12px}
.subs{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.warn{margin:14px 0 0;background:#fff4e6;border-radius:12px;padding:10px 12px;font-size:14px;line-height:1.5;color:#a34700}
.warn summary{cursor:pointer;list-style:none}
.warn summary::-webkit-details-marker{display:none}
.warn summary::after{content:" · 이유 보기";font-size:13px;color:#c25700;text-decoration:underline}
.warn[open] summary::after{content:" · 접기"}
.warn ul{margin:8px 0 0;padding-left:18px;font-size:13px;line-height:1.55;color:#7a3b00}
.blk{background:#fff;border-radius:18px;padding:16px 18px;margin-top:12px;box-shadow:0 1px 2px rgba(0,0,0,.05)}
.blk h2{margin:0 0 10px;font-size:17px;line-height:1.4}
.blk h2 small{font-weight:400;font-size:13px;color:#6b7684;margin-left:6px}
.mis{margin:0 0 4px;font-size:14px;line-height:1.55;color:#8b95a1}
.types{display:grid;grid-template-columns:1fr;gap:10px;margin-top:12px}
@media(min-width:560px){.types{grid-template-columns:repeat(2,minmax(0,1fr))}}
.type{background:#f9fafb;border-radius:12px;padding:12px 14px}
.type .tn{margin:0 0 2px;font-weight:700;font-size:16px;line-height:1.4}
.type .tm{margin:0 0 6px;font-size:13px;line-height:1.5;color:#6b7684}
.prices{margin:0;padding:0;list-style:none}
.prices li{display:flex;flex-wrap:wrap;gap:2px 10px;padding:7px 0;border-top:1px solid #eef1f4;font-size:14px;line-height:1.5}
.prices li b{min-width:40px;color:#1b64da}
dl.kv{display:grid;grid-template-columns:auto minmax(0,1fr);gap:6px 14px;margin:0;font-size:14px;line-height:1.55}
dl.kv dt{color:#6b7684;white-space:nowrap}
dl.kv dd{margin:0}
.muted{color:#8b95a1}
.note{margin:10px 0 0;font-size:13px;line-height:1.55;color:#6b7684}
ol.tl{list-style:none;margin:0;padding:0 0 0 14px;border-left:2px solid #d1d6db}
ol.tl li{position:relative;padding:0 0 12px 14px;font-size:15px;line-height:1.5}
ol.tl li:last-child{padding-bottom:0}
ol.tl li::before{content:"";position:absolute;left:-21px;top:6px;width:10px;height:10px;border-radius:50%;background:#fff;border:2px solid #1b64da}
ol.tl li span{display:block;color:#6b7684;font-size:13px}
"""


JS = r"""
(function(){
document.documentElement.classList.add("js");var WD="일월화수목금토";
function kst(){return new Date(Date.now()+9*3600e3)}
function P(s){var m=(s||"").match(/^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)$/);return m?new Date(Date.UTC(+m[1],m[2]-1,+m[3],+m[4],+m[5])):null}
function day(d){return Math.floor(d.getTime()/864e5)}
function hm(d){return("0"+d.getUTCHours()).slice(-2)+":"+("0"+d.getUTCMinutes()).slice(-2)}
function md(d,t,wd){return (d.getUTCMonth()+1)+"/"+d.getUTCDate()+(wd?"("+WD[d.getUTCDay()]+")":"")+(t?" "+hm(d):"")}
function st(el,now){var s=P(el.dataset.start),e=P(el.dataset.end),go=!s||now>=s;
 if(e&&el.dataset.endT!=="1")e=new Date(e.getTime()+(23*60+59)*6e4);
 if(e&&now>e)return{sec:"closed",go:go};var d=e?day(e)-day(now):null;
 if(d!==null&&d<=__SOON__)return{sec:"soon",d:d,go:go};if(!go)return{sec:"pre",go:go};return{sec:"open",d:d,go:go}}
function badge(r){if(r.sec==="soon")return r.d===0?["D-DAY","b-soon"]:["D-"+r.d,"b-d1"];if(r.sec==="pre")return["예고","b-pre"];
 if(r.sec==="closed")return["마감","b-closed"];if(r.d===null||r.d>__DDAY__)return["신청 중","b-open"];return["D-"+r.d,"b-dn"]}
function btn(el,r,detail,now){var a=el.dataset.apply,s=P(el.dataset.start),t1=el.dataset.startT==="1",b,t;
 if(a&&r.go&&r.sec!=="closed"){b=document.createElement("a");b.className="btn go";b.href=a;b.target="_blank";b.rel="noopener";b.textContent="신청하기";return b}
 t=r.sec==="closed"?["마감"]:!r.go?(detail?[md(s,t1,true)+"부터 신청"]:day(s)===day(now)||!t1?[(t1?hm(s):md(s,false,false))+"부터"]:[md(s,false,false),hm(s)+"부터"]):detail?["신청 링크 공고문 확인"]:[];
 b=document.createElement("span");if(!t.length)return b;b.className="btn off";b.setAttribute("aria-disabled","true");
 if(t.length<2){b.textContent=t[0]}else{t.forEach(function(x){var e=document.createElement("span");e.textContent=x;b.appendChild(e)})}return b}
function run(){var now=kst(),rows=document.querySelectorAll(".row[data-key]"),by={soon:[],open:[],pre:[]};
 rows.forEach(function(el){var r=st(el,now),b=badge(r),bd=el.querySelector(".badge");el.dataset.sec=r.sec;bd.textContent=b[0];bd.className="badge "+b[1];
  var sl=el.querySelector(".slot");sl.textContent="";sl.appendChild(btn(el,r,false,now));
  if(r.sec==="closed"){el.hidden=true}else{el.hidden=false;by[r.sec].push(el)}});
 if(rows.length)["soon","open","pre"].forEach(function(k){var L=document.querySelector('[data-list="'+k+'"]'),f=k==="pre"?"start":"end";
  function K(el){var v=el.dataset[f]||"9999";if(f==="end"&&v!=="9999"&&el.dataset.endT!=="1")v=v.slice(0,11)+"23:59";return v+el.dataset.name}
  by[k].sort(function(a,b){var x=K(a),y=K(b);return x<y?-1:x>y?1:0});
  by[k].forEach(function(el){L.appendChild(el)});
  document.querySelector('[data-empty="'+k+'"]').hidden=by[k].length>0;
  document.querySelectorAll('[data-count="'+k+'"]').forEach(function(c){c.textContent=by[k].length})});
 document.querySelectorAll(".head[data-key]").forEach(function(d){var r=st(d,now),b=badge(r),bd=d.querySelector(".badge");bd.textContent=b[0];bd.className="badge "+b[1];
  var c=d.querySelector(".cta");c.textContent="";c.appendChild(btn(d,r,true,now))})}
/* 목록 → 상세(#n-단지) 이동, 뒤로 가면 목록 스크롤 위치 그대로 */
var LIST=document.getElementById("list"),VIEWS=document.querySelectorAll(".view"),KEY="onepage-y",T=document.title,came=false;
if("scrollRestoration" in history)history.scrollRestoration="manual";
function route(first){var id="",v=null;try{id=decodeURIComponent(location.hash.slice(1))}catch(e){}
 if(id)v=document.getElementById(id);if(v&&!v.classList.contains("view"))v=null;
 VIEWS.forEach(function(x){x.classList.toggle("on",x===v)});LIST.hidden=!!v;
 document.getElementById("gone").hidden=!(!v&&/^n-/.test(id));
 if(v){document.title=v.dataset.title||T;window.scrollTo(0,0)}else{document.title=T;window.scrollTo(0,first?0:+sessionStorage.getItem(KEY)||0)}}
document.addEventListener("click",function(e){var a=e.target.closest&&e.target.closest("a");if(!a)return;
 if(/^#n-/.test(a.getAttribute("href")||"")){if(!LIST.hidden)sessionStorage.setItem(KEY,String(window.scrollY));came=true}
 else if(a.classList.contains("back")){e.preventDefault();if(came){history.back()}else{history.pushState(null,"",location.pathname+location.search);route()}}});
window.addEventListener("hashchange",function(){route(false)});
window.addEventListener("pagehide",function(){if(!LIST.hidden)sessionStorage.setItem(KEY,String(window.scrollY))});
run();route(true);setInterval(run,60000);
})();
""".replace("__SOON__", str(SOON_DAYS)).replace("__DDAY__", str(DDAY_BADGE_DAYS))


def _badge(sec: str, d: int | None) -> str:
    t = badge_text(sec, d)
    cls = {"pre": "b-pre", "closed": "b-closed"}.get(sec) or (
        "b-open" if t == "신청 중" else "b-soon" if t == "D-DAY" else "b-d1" if t == "D-1" else "b-dn")
    return f'<span class="badge {cls}">{_e(t)}</span>'


_CHK = {"ok": ("ok", "✓ 통과"), "fail": ("fail", "! 실패"), "pending": ("pending", "점검 전"), "mac": ("mac", "맥북 점검")}


def _chk(it: dict) -> str:
    cls, t = _CHK.get(it.get("check"), _CHK["pending"])
    return f'<span class="chk {cls}">{t}</span>'


def _btn(it: dict, sec: str, detail: bool, now: dt.datetime) -> str:
    """[변경 3차] 신청하기 버튼 3단계(슬랙과 같은 규칙): 신청 기간 = 초록 활성 · 시작 전 = 회색 + '12/21 10:00부터' · 마감 후 = '마감'."""
    a, go = it.get("apply_url"), started(it, now)
    if a and go and sec != "closed":
        return f'<a class="btn go" href="{_e(a)}" target="_blank" rel="noopener">신청하기</a>'
    if sec == "closed":
        t = "마감"
    elif not go:                                  # 시작 전: 회색 + 시작 일시
        s = _start_eff(it)
        if detail:
            t = _md(s, it.get("start_t"), True) + "부터 신청"
        else:
            if s.date() == now.date() or not it.get("start_t"):
                t = (f"{s:%H:%M}" if it.get("start_t") else _md(s, False, False)) + "부터"
            else:                                  # 휴대폰 버튼 폭에 맞춰 날짜 / 시각부터 두 줄
                return (f'<span class="btn off" aria-disabled="true"><span>{s.month}/{s.day}</span>'
                        f'<span>{s:%H:%M}부터</span></span>')
    else:
        t = "신청 링크 공고문 확인" if detail else ""
    return f'<span class="btn off" aria-disabled="true">{_e(t)}</span>' if t else "<span></span>"


def _data(it: dict) -> str:
    return (f'data-key="{_e(it["key"])}" data-name="{_e(it["name"])}" data-start="{_e(it.get("start"))}" '
            f'data-start-t="{int(bool(it.get("start_t")))}" data-end="{_e(it.get("end"))}" '
            f'data-end-t="{int(bool(it.get("end_t")))}" data-apply="{_e(it.get("apply_url"))}"')


def _foot(collected: dt.datetime) -> str:
    return (f'<footer>수집 {collected:%Y-%m-%d %H:%M} (한국 시간) · 상태와 버튼은 페이지를 연 시각 기준<br>'
            f'자동 수집 결과 · 최종 확인은 공고문 원문에서</footer>')


# ─────────────────────────── 목록 화면 ───────────────────────────
# [변경 3차] 섹션 순서 1 마감 임박 → 2 지금 신청 가능 → 3 예고. 공고는 state_of 가 정한 한 섹션에만 나온다.
_SECS = [("soon", "마감 임박", "D-DAY·D-1 · 마감 빠른 순", "오늘·내일 마감 공고 없음"),
         ("open", "지금 신청 가능", "마감 빠른 순", "지금 신청 가능한 공고 없음"),
         ("pre", "예고", "신청 시작 빠른 순", "신청 시작 전 공고 없음")]


_SRC_SHORT = {"청년안심주택": "청년안심", "마이홈·LH": "LH", "롯데 엘리스": "엘리스", "수동 알림": "수동"}


def _src_badge(label: str) -> str:
    """[변경 3차] 출처 배지. 휴대폰 폭(560px 미만)에서는 짧은 이름으로 바꿔 단지명 자리를 남긴다."""
    sh = _SRC_SHORT.get(label, label)
    if sh == label:
        return f'<span class="src">{_e(label)}</span>'
    return f'<span class="src" title="{_e(label)}"><span class="lg">{_e(label)}</span><span class="sh">{_e(sh)}</span></span>'


def _row(it: dict, sec: str, d: int | None, now: dt.datetime) -> str:
    """[변경 3차] 두 줄 행. 1줄 = 상태 배지 + 단지명 + (점검 실패 !) + 출처 배지 / 2줄 = 신청 기간 · 보증금/월세(만원) · 세대수.
    행 전체가 상세(#n-단지) 링크, 오른쪽 신청 버튼은 상세에 안 들어가도 바로 누를 수 있게 링크 위에 둔다."""
    ng = ('<span class="ng" title="자동 점검 실패" aria-label="자동 점검 실패">!</span>'
          if it.get("check") == "fail" else "")
    a, b = period_short(it)
    parts, plain = [], []
    if a or b:
        m = re.fullmatch(r"(\d{1,2}/\d{1,2}) (\d{2}:\d{2})", b)   # 날짜+시각 마감은 시각을 따로 감싼다(휴대폰 예고 행에서만 숨김, 시작 시각은 버튼·상세에)
        bh = f'{_e(m[1])}<span class="t"> {_e(m[2])}</span>' if m else _e(b)
        parts.append(f'<span>{_e(a)}<b class="end">{bh}</b></span>' if b else f'<span>{_e(a)}</span>')
        plain.append(a + b)
    sup = it.get("supply") or ""
    for cls, x in (("mo", money_text(it)), ("su", sup if re.search(r"\d", sup) else "")):   # 모르는 값·세대수가 아닌 글은 행에서 빼고 상세에
        if x:
            parts.append(f'<span class="{cls}">{_e(x)}</span>'); plain.append(x)
    return (f'<div class="row" data-sec="{sec}" {_data(it)}>'
            f'<div class="l1">{_badge(sec, d)}'
            f'<a class="nm" href="#n-{_e(it["slug"])}">{_e(it["name"])}</a>{ng}'
            f'{_src_badge(it["src_label"])}</div>'
            f'<div class="l2" title="{_e(" · ".join(plain))}">{"<i>·</i>".join(parts)}</div>'
            f'<div class="slot">{_btn(it, sec, False, now)}</div></div>')


def _sort_key(it: dict, sec: str) -> str:
    """예고 = 신청 시작 빠른 순, 나머지 = 마감 빠른 순. 날짜만 있는 마감은 그날 23:59로 본다(JS 와 같은 규칙)."""
    v = it.get("start" if sec == "pre" else "end") or "9999"
    if sec != "pre" and v != "9999" and not it.get("end_t"):
        v = v[:11] + "23:59"
    return v + it["name"]


def _list_view(items: list[dict], now: dt.datetime, collected: dt.datetime) -> tuple[str, dict]:
    by: dict[str, list] = {"soon": [], "open": [], "pre": []}
    for it in items:
        sec, d = state_of(it, now)
        if sec != "closed":                       # 마감된 공고는 목록에서 뺀다
            by[sec].append((it, d))
    secs = []
    for n, (key, title, sort, empty) in enumerate(_SECS, 1):
        rows = [_row(it, key, d, now) for it, d in sorted(by[key], key=lambda x: _sort_key(x[0], key))]
        secs.append(
            f'<section class="sec"><h2><span class="n">{n}</span>{title} <span data-count="{key}">{len(rows)}</span>'
            f'<small>{sort}</small></h2><div class="list"><div data-list="{key}">{"".join(rows)}</div>'
            f'<p class="empty" data-empty="{key}"{" hidden" if rows else ""}>{empty}</p></div></section>')
    date = f"{now.year}년 {now.month}월 {now.day}일 ({WD[now.weekday()]})"
    counts = "".join(f'<li><b data-count="{k}">{len(by[k])}</b><span>{t}</span></li>' for k, t, _, _ in _SECS)
    html = (f'<div id="list"><header class="cover"><p class="date">{date}</p><h1>{TITLE}</h1>'
            f'<ul class="counts">{counts}</ul>'
            f'<p class="sub">공고당 최신 상태 하나 · 단지를 누르면 상세 · 금액 단위 만원</p></header>'
            f'<p class="gone" id="gone" hidden>마감되어 목록에서 빠진 공고 · 지금 열린 공고는 아래 목록에</p><main>{"".join(secs)}</main>{_foot(collected)}</div>')
    return html, by


# ─────────────────────────── 상세 화면 ───────────────────────────
def _kv(pairs) -> str:
    return '<dl class="kv">' + "".join(
        f"<dt>{_e(k)}</dt><dd{' class=muted' if v == CHECK else ''}>{_e(v)}</dd>" for k, v in pairs) + "</dl>"


def _man(v: str) -> str:
    return v + "만원" if v != CHECK and _num(v) and "만원" not in v else v


def _tl_order(tl):
    """일정은 시간 순으로: 모집공고(공고일)가 있으면 맨 앞, 나머지는 원본 순서(신청 시작 → 마감 → 발표 → 계약)."""
    return sorted(tl, key=lambda kv: 0 if "모집공고" in kv[0] or kv[0] == "공고" else 1)


def _detail_view(it: dict, now: dt.datetime, collected: dt.datetime) -> str:
    """[변경 3차] 상세 = 같은 파일 안의 화면(#n-단지). 임대조건 타입별 카드(표 없음) · 자격 항목별 행 · 일정 타임라인 ·
    주소·역 · 점검 실패는 한 줄 경고 + 접기. 공고 보기·공고문 사본은 작은 보조 버튼."""
    sec, d = state_of(it, now)
    chips = f'{_badge(sec, d)}<span class="src">{_e(it["src_label"])}</span>{_chk(it)}'
    missing = list(it.get("missing") or [])
    prices = [p for g in it.get("types") or [] for p in g["prices"]]
    no_dep = bool(prices) and all(dep == CHECK for _, dep, _ in prices)    # 모든 타입에 없는 값은
    no_rent = bool(prices) and all(rent == CHECK for _, _, rent in prices)  # 카드 위에 한 번만, 타입마다 반복하지 않음
    missing += [x for x, on in (("보증금", no_dep), ("월세", no_rent)) if on and x not in missing]
    mis = f'<p class="mis">{_e("·".join(missing))} {CHECK}</p>' if missing and prices else ""
    subs = []
    if it.get("notice_url"):
        subs.append(f'<a class="btn sub" href="{_e(it["notice_url"])}" target="_blank" rel="noopener">공고 보기</a>')
    if it.get("file"):                             # 공고문 사본은 한 개만(JPG 중복 제거는 entry 에서)
        k = it["file"].get("kind") or ""
        subs.append(f'<a class="btn sub" href="{_e(it["file"]["url"])}" target="_blank" rel="noopener">'
                    f'공고문 사본{(" " + _e(k)) if k else ""}</a>')
    warn = ""
    if it.get("gate"):
        what = "·".join(dict.fromkeys(re.split(r"\s*[—:]\s*", g)[0] for g in it["gate"]))
        warn = ('<details class="warn"><summary>! 자동 점검 실패: ' + _e(what) + ' · 공고문으로 직접 확인</summary><ul>'
                + "".join(f"<li>{_e(g)}</li>" for g in it["gate"]) + "</ul></details>")
    head = (f'<div class="head" {_data(it)}><div class="chips">{chips}</div><h1>{_e(it["name"])}</h1>'
            f'<p class="per">신청 <b>{_e(period_text(it))}</b></p>'
            f'<div class="cta">{_btn(it, sec, True, now)}</div>'
            f'<div class="subs">{"".join(subs)}</div>{warn}</div>')
    tcards = []
    for g in it.get("types") or []:
        meta = []
        if "전용면적" not in missing:
            meta.append(f"전용 {g['area']}㎡" if g["area"] != CHECK else f"전용면적 {CHECK}")
        if "대상" not in missing and g["kind"] != CHECK:
            meta.append(g["kind"])
        meta += [f"{h} {v}" for h, v in g.get("extra") or []]
        def _pl(r, dep, rent):
            if dep == CHECK and rent == CHECK and not (no_dep and no_rent):
                cells = f"<span>금액 {CHECK}</span>"
            else:
                cells = (("" if no_dep else f"<span>보증금 {_e(_man(dep))}</span>")
                         + ("" if no_rent else f"<span>월세 {_e(_man(rent))}</span>"))
            return f'<li>{f"<b>{_e(r)}</b>" if r else ""}{cells}</li>' if cells or r else ""
        lines = "".join(_pl(*p) for p in g["prices"])
        tcards.append(f'<div class="type"><p class="tn">{_e(g["type"])}</p>'
                      + (f'<p class="tm">{_e(" · ".join(meta))}</p>' if meta else "")
                      + (f'<ul class="prices">{lines}</ul>' if lines else "") + '</div>')
    cond = (f'{mis}<div class="types">{"".join(tcards)}</div>' if tcards
            else f'<p class="mis" style="margin-top:10px">임대조건 {CHECK}</p>')
    note = " · ".join(x for x in (it.get("note"), *(it.get("flags") or [])) if x)
    blocks = [
        f'<section class="blk"><h2>임대조건<small>단위 만원 · 타입별</small></h2>'
        f'{_kv([("모집 세대", it.get("supply_full") or CHECK)])}{cond}'
        + (f'<p class="note">{_e(note)}</p>' if note else "") + '</section>',
        f'<section class="blk"><h2>자격</h2>{_kv([(k, _val(v)) for k, v in it.get("elig") or []] or [("자격", CHECK)])}</section>',
        '<section class="blk"><h2>일정</h2><ol class="tl">' + ("".join(
            f"<li><span>{_e(k)}</span>{_e(v)}</li>" for k, v in _tl_order(it.get("timeline") or [])) or f"<li>{CHECK}</li>") + "</ol></section>",
        f'<section class="blk"><h2>주소·역</h2>{_kv([("주소", it.get("addr") or CHECK), ("역", it.get("station") or CHECK)])}</section>']
    return (f'<section class="view" id="n-{_e(it["slug"])}" data-title="{_e(it["name"])} · {TITLE}">'
            f'<nav class="top"><a class="back" href="./">← 목록</a></nav>{head}{"".join(blocks)}{_foot(collected)}</section>')


def render_page(items: list[dict], now: dt.datetime, collected: dt.datetime | None = None) -> str:
    """[변경 3차] 정적 HTML 한 파일: 목록 + 모든 단지 상세. 외부 라이브러리 없음, 스타일·스크립트 인라인, 최대 720px."""
    collected = collected or now
    lst, by = _list_view(items, now, collected)
    shown = [it for k in by for it, _ in by[k]]
    views = "".join(_detail_view(it, now, collected) for it in shown)
    return ('<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            '<meta name="robots" content="noindex,nofollow">'
            f'<title>{_e(TITLE)} · {now.month}/{now.day}</title><style>{CSS}</style></head>'
            f'<body><div class="wrap">{lst}{views}</div><script>{JS}</script></body></html>')


# ─────────────────────────── 슬랙: [한 페이지로 보기] 버튼 ───────────────────────────
def _mrk(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def button_payload(head: str, footer: str, page_url: str) -> dict:
    """[변경 3차] 예전 요약 메시지(머리 줄 *굵게* + 아랫줄) 그대로에 [한 페이지로 보기] 버튼만 붙인 Block Kit 1건.
    공고별 메시지·마감임박 반복 알림은 이 뒤에 예전 그대로 나간다. 머리 줄 글자는 bot.py 가 만들던 것을 그대로 받는다."""
    text = "\n".join(x for x in (f"*{_mrk(head)}*" if head else "", _mrk(footer) if footer else "") if x)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900] or "한 페이지 목록"}}]
    if _url(page_url):
        blocks.append({"type": "actions", "elements": [{
            "type": "button", "action_id": "open_onepage", "style": "primary", "url": page_url,
            "text": {"type": "plain_text", "text": "한 페이지로 보기"}}]})
    fallback = "\n".join(x for x in (head, footer) if x) or "한 페이지 목록"
    return {"text": fallback, "blocks": blocks}


# ─────────────────────────── 파일 쓰기(호스팅) ───────────────────────────
def pages_base() -> str:
    base = os.environ.get("PAGES_BASE", "").rstrip("/")
    if not base:
        owner, _, repo = (os.environ.get("GITHUB_REPOSITORY") or "galchikeeper/seoul-notice-bot").partition("/")
        base = f"https://{owner}.github.io/{repo}"
    return base


def publish(items: list[dict], now: dt.datetime, collected: dt.datetime | None = None, docs: Path | None = None) -> str:
    """[변경 3차] docs/index.html 한 파일(목록 + 상세)만 쓴다. 2차의 docs/n/*.html 은 지운다.
    슬랙 버튼 주소에는 실행 시각을 붙여 휴대폰 브라우저가 옛 화면을 띄우지 않게 한다."""
    collected = collected or now
    docs = docs or DOCS
    docs.mkdir(parents=True, exist_ok=True)
    old = docs / "n"
    if old.is_dir():
        for f in old.glob("*.html"):
            f.unlink()
        try:
            old.rmdir()
        except OSError:
            pass
    (docs / "index.html").write_text(render_page(items, now, collected), encoding="utf-8")
    (docs / ".nojekyll").write_text("", encoding="utf-8")
    return f"{pages_base()}/?v={now:%Y%m%d%H%M}"


# ─────────────────────────── [변경 2026-12-18 4차] 슬랙 안에서 보는 목록 ───────────────────────────
# 사용자 요청: 별도 사이트로 넘어가지 않고 슬랙 메시지 안에서 정보와 신청을 한 번에.
# 한 페이지와 같은 저장소(state["page_items"])·같은 섹션 규칙(state_of)으로 요약 메시지 1건(블록 50개를 넘으면 여러 건)을 만든다.
# 밖으로 나가는 링크는 공고마다 하나: 공식 신청 페이지(신청 링크가 없으면 공식 공고 페이지). 예고는 버튼 없이 시작 시각만.
SLACK_MAX_BLOCKS = 50
_SLACK_SECS = [("soon", "마감 임박", "D-DAY·D-1", "오늘·내일 마감 공고 없음"),
               ("open", "지금 신청 가능", "마감 빠른 순", "지금 신청 가능한 공고 없음"),
               ("pre", "예고", "신청 시작 빠른 순", "신청 시작 전 공고 없음")]


def slack_row(it: dict, sec: str, d: int | None, now: dt.datetime, idx: int = 0) -> dict:
    """목록 한 줄 = section 블록 1개. 1줄 `배지` *단지명* / 2줄 신청 기간 · 보증금/월세 · 세대수 / (시작 전) ⏰ 신청 …부터.
    신청이 시작됐으면 오른쪽에 [신청하기] 버튼(공식 신청 페이지)."""
    from slack import tidy                        # [5차] 제목 꼬리('모집공고'·'(접수기간: …)') 정리
    a, b = period_short(it)
    l1 = f"`{badge_text(sec, d)}` *{_mrk(tidy(it.get('name') or '') or CHECK)}*"   # [5차] 점검 실패 ⚠️ 표시 뺌
    parts = []
    if a or b:
        parts.append(_mrk(a) + _mrk(b))           # [5차] '~*12/20 18:00*' 처럼 별표가 그대로 보여 굵게 뺌
    sup = it.get("supply") or ""
    parts += [x for x in (money_text(it), sup if re.search(r"\d", sup) else "") if x]
    lines = [l1] + ([" · ".join(parts)] if parts else [])
    s = _start_eff(it)
    go = started(it, now) and sec != "pre"
    if s and not go:
        when = _md(s, it.get('start_t'), False)
        if when not in (lines[1] if len(lines) > 1 else ""):   # [5차] 둘째 줄에 같은 시작 시각이 있으면 되풀이하지 않음
            lines.append(f"⏰ 신청 {when}부터")
    blk = {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)[:2900]}}
    url = _url(it.get("apply_url")) or _url(it.get("notice_url"))
    if go and url and len(url) <= 3000:
        btn = {"type": "button", "action_id": f"list_{idx}", "url": url,
               "text": {"type": "plain_text", "text": "신청하기" if _url(it.get("apply_url")) else "공고 보기"}}
        if _url(it.get("apply_url")):
            btn["style"] = "primary"
        blk["accessory"] = btn
    return blk


def list_payloads(items: list[dict], now: dt.datetime, notes: list[str] | tuple = (), has_details: bool = False,
                  collected: dt.datetime | None = None) -> list[dict]:
    """슬랙 요약 목록 메시지(들). 1 마감 임박 · 2 지금 신청 가능 · 3 예고, 섹션 간 중복 없음. 마감된 공고는 뺀다."""
    collected = collected or now
    by: dict[str, list] = {"soon": [], "open": [], "pre": []}
    for it in items:
        sec, d = state_of(it, now)
        if sec != "closed":
            by[sec].append((it, d))
    counts = [f"{t} {len(by[k])}" for k, t, _, _ in _SLACK_SECS if by[k] or k != "soon"]
    head = f"🏠 {now.month}/{now.day}({WD[now.weekday()]}) 서울 임대주택 · " + (
        " · ".join(counts) if any(by.values()) else "열린 공고 없음")
    body: list[dict] = []
    idx = 0
    for n, (key, title, sort, empty) in enumerate(_SLACK_SECS, 1):
        if n > 1:
            body.append({"type": "divider"})
        rows = sorted(by[key], key=lambda x: _sort_key(x[0], key))
        body.append({"type": "section", "text": {"type": "mrkdwn", "text": (
            f"*{n} {title}*  {len(rows)}건" + ("" if rows else f"\n{empty}"))}})   # [5차] 정렬 설명 뺌
        for it, d in rows:
            body.append(slack_row(it, key, d, now, idx))
            idx += 1
    foot = f"금액 단위 만원(보증금/월세) · 수집 {collected:%H:%M}" + (" · 공고별 상세는 아래 메시지" if has_details else "")
    notes_t = "\n".join(_mrk(re.sub(r"^\*|\*$", "", x)) for x in notes if x)
    context = {"type": "context", "elements": [{"type": "mrkdwn", "text": (foot + ("\n" + notes_t if notes_t else ""))[:2900]}]}
    header = {"type": "header", "text": {"type": "plain_text", "text": head[:150]}}
    context = None                                   # [5차] 맺음 줄(단위·수집 시각·이번 알림 건수) 뺌 — 금액 옆에 '만원'이 이미 있음
    room = SLACK_MAX_BLOCKS - 1                      # 머리(또는 '이어서') 1
    chunks = [body[i:i + room] for i in range(0, len(body), room)] or [[]]
    out = []
    for i, ch in enumerate(chunks):
        top = header if i == 0 else {"type": "context", "elements": [{"type": "mrkdwn", "text": f"{_mrk(head)} · 이어서"}]}
        blocks = [top] + ch + ([context] if context and i == len(chunks) - 1 else [])
        out.append({"text": head, "blocks": blocks})
    return out
