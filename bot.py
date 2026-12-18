#!/usr/bin/env python3
"""서울 공공지원민간임대·청년안심주택 신규 공고 → 슬랙 알림 (카카오톡은 KAKAO_ENABLED 로 켜고 끔).

GitHub Actions 에서 매일 07:47 KST + 금요일 18:17 KST(추가 실행)에 예약된다(실제 시작은 GitHub 대기열로 몇 시간 늦을 수 있음).
  1) state.json 의 마지막 확인 지점을 읽고
  2) 소스 4곳에서 신규 공고를 찾고
  3) 상위 N건은 공고문 PDF까지 열어 카드 이미지를 만들고
  4) 카카오톡 '나에게 보내기' 피드 템플릿으로 이미지째 보내고
  5) state.json 과 카드 이미지를 저장소에 커밋한다.
"""
from __future__ import annotations
import asyncio, datetime as dt, json, os, re, sys, unicodedata
from pathlib import Path

import sources as S
import myhome as MH
import extra_sources as XS
import elyes_ocr as OCR
import eligibility as ELIG
from pdfparse import fetch_types, type_lines, fmt_num
from card import render
from kakao import Kakao, update_github_secret
from slack import Slack
import slack as SL
import gate as GATE
import archive as AR
import onepage as OP                 # [변경 2026-12-18] 슬랙 요약 1건 + 한 페이지 HTML

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state.json"
CARDS = ROOT / "cards"
KST = dt.timezone(dt.timedelta(hours=9))

CARD_LIMIT = int(os.environ.get("CARD_LIMIT", "3"))   # 카드로 보낼 최대 건수
REPO = os.environ.get("GITHUB_REPOSITORY", "")        # owner/name
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")
CDN = "https://cdn.jsdelivr.net/gh/{repo}@{branch}/cards/{name}"

URGENT_DAYS = int(os.environ.get("URGENT_DAYS", "3"))  # 마감 N일 이내면 마감임박
ELYES_TRACK_DAYS = int(os.environ.get("ELYES_TRACK_DAYS", "14"))  # 엘리스: 이 기간 안에 올라온 글은 마감 추적
SPACEREITS_ENABLED = os.environ.get("SPACEREITS_ENABLED", "0") == "1"  # 공간지원리츠는 맥북에서 확인(해외 IP 차단)
# 마이홈 카드는 여기서 보내지 않고 state['myhome_queue'] 에 넣는다 → 맥북(housing-local/myhome_local.py)이
# 한국 IP 로 공고 페이지·첨부를 읽어 보낸다(myhome.go.kr 은 GitHub 서버에서 접속이 막힘, 2026-11-24)
MYHOME_ON_MAC = os.environ.get("MYHOME_ON_MAC", "1") == "1"
MYHOME_QUEUE_DAYS = 14
# 추가 실행(금요일 저녁): 새 공고만 보낸다 — 마감임박 재알림·'신규 없음' 줄은 아침 실행에서만
QUIET = os.environ.get("RUN_KIND", "") == "extra"
WD = "월화수목금토일"

DEFAULT_STATE = {
    "soco_last_board_id": 6645,
    "hillstate_count": 28,
    "spacereits": {k: "" for k in S.SPACEREITS},
    "applyhome_seen": [],   # 청약홈·GH 직접 수집 — 빈 목록으로 시작해 지금 접수 중인 공고도 처음에 알린다
    "gh_seen": [],
    "apply_hold": [],    # 신청 시작 전이라 카드를 미룬 공고(시작 시각 뒤 실행에서 발송)
    "tracking": [],      # 접수 진행 중인 공고 — 신규가 아니어도 마감을 계속 본다
    "checked": "",
}


# ─────────────────────────── 유틸 ───────────────────────────

def load_state() -> dict:
    if STATE.exists():
        s = json.loads(STATE.read_text(encoding="utf-8"))
        return {**DEFAULT_STATE, **s}
    return dict(DEFAULT_STATE)


def save_state(s: dict) -> None:
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


def slug(text: str) -> str:
    t = unicodedata.normalize("NFKC", text)
    t = re.sub(r"\[.*?\]", "", t)
    t = re.sub(r"[^0-9A-Za-z가-힣]+", "-", t).strip("-")
    return t[:40] or "notice"


def kind_of(title: str) -> str:
    if "최초" in title:
        return "최초모집"
    if "추가" in title:
        return "추가모집"
    if "예비" in title:
        return "예비임차인"
    return "모집공고"


def priority(n: dict) -> int:
    """작을수록 먼저. 마감임박 > 최초모집 > 회전빠른단지 > 추가모집 > 관심단지 공지

    이전에는 hillstate/spacereits 를 1순위에 둬서, 모집도 아닌 공지 3건이
    CARD_LIMIT 을 다 먹고 진짜 신규 모집공고 카드가 안 나가는 일이 있었다.
    """
    if n.get("urgent"):
        return 0
    t = n.get("title", "")
    if n["source"] == "soco":
        if "최초" in t:
            return 1
        if any(k in t for k in S.FAST_TURNOVER):
            return 2
        return 3
    return 4 if n.get("is_recruit") else 5


# ─────────────────────────── 수집 ───────────────────────────

def collect(state: dict, today: dt.date):
    news: list[dict] = []
    errors: list[str] = []
    open_now: list[dict] = []        # 접수 진행 중(신규 여부와 무관)

    # (A) 청년안심주택 — 최근 2페이지를 통째로 읽는다.
    #     신규 판정은 board_id 로 하되, 접수가 열려 있는 공고는 '이미 알던 것'이라도
    #     마감 추적 목록에 넣는다. (신규만 보던 예전 방식은 어제 알린 공고가
    #     오늘 마감인 경우를 놓쳤다.)
    last_id = state["soco_last_board_id"]
    # 신청 시작 전이라 보류한 공고: 신청 시작 시각이 지난 실행에서 카드로 보낸다(2026-11-27 사용자 지시 —
    # 카드의 신청 링크가 '신청기간이 아님'으로 뜨는 혼동을 없앰). APPLY_HOLD=0 이면 예전처럼 발견 즉시 보냄.
    hold_on = os.environ.get("APPLY_HOLD", "1") == "1"
    still = []
    for h in state.get("apply_hold") or []:
        left_h = S.dday_days(h.get("deadline", ""), today)
        if left_h is not None and left_h < 0:
            print(f"hold: 마감돼 버림 — {h.get('title', '')[:40]}")
        elif _not_started(h.get("apply_start", ""), today):
            still.append(h)
        else:
            h["days_left"], h["dday"] = left_h, S.dday(h["deadline"], today)
            h["urgent"] = left_h is not None and 0 <= left_h <= URGENT_DAYS
            news.append(h)
            print(f"hold: 신청 시작 — 발송 대상으로 올림: {h.get('title', '')[:40]}")
    state["apply_hold"] = still
    try:
        fetched = S.fetch_soco(0, max_pages=3)   # 3쪽(30건): 하루 새 글이 많아도 접수 중 공고가 밀려나 추적에서 빠지지 않게
        if fetched:
            state["_soco_max_seen"] = max(x["board_id"] for x in fetched)
        for n in fetched:
            left = S.dday_days(n["deadline"], today)
            n["days_left"] = left
            n["dday"] = S.dday(n["deadline"], today)
            n["urgent"] = left is not None and 0 <= left <= URGENT_DAYS
            n["is_recruit"] = True

            held_now = hold_on and n.get("apply_start") and _not_started(n["apply_start"], today)
            if left is not None and left >= 0 and not held_now:   # 신청 시작 전 보류 공고는 시작 뒤에 보낸다(마감임박 카드가 먼저 나가면 보류 지시와 어긋남)
                open_now.append({
                    "board_id": n.get("board_id"), "name": clean_name(n["title"]),
                    "deadline": n["deadline"], "apply_start": n.get("apply_start", ""), "url": n["url"],
                    "addr": n.get("addr", ""),
                    "title": n.get("title", ""), "pdf": n.get("pdf"),
                    "apply_url": _apply_url(n),
                })
            if n["board_id"] <= last_id:
                continue                       # 이미 알린 공고
            if left is not None and left < 0:
                # 봇이 하루 걸렀을 때 이미 끝난 공고를 신규로 알리지 않는다
                print(f"skip(마감됨): {n['title'][:50]} — {n['deadline']}")
                continue
            if held_now:
                if not any(h.get("board_id") == n["board_id"] for h in state["apply_hold"]):
                    state["apply_hold"].append(n)
                    # 게시를 처음 본 실행에서 '예고' 카드 1장(2026-12-01 사용자 선택). 본 카드는 신청 시작 뒤 지금처럼 한 번 더 나간다.
                    # 키를 '<번호>:preview' 로 따로 둬 sent_keys 로 같은 날 중복을 막고, 본 카드(<번호>)와 섞이지 않게 한다.
                    news.append({**n, "board_id": f"{n['board_id']}:preview", "preview": True, "urgent": False})
                print(f"hold: 신청 시작({n['apply_start']}) 전 — 시작 후 발송: {n['title'][:40]}")
                continue
            news.append(n)
    except Exception as e:
        errors.append(f"청년안심주택 수집 실패: {e}")

    # (B) 힐스테이트 관악 뉴포레 — 처음 보는 글(등록일|제목) 중 모집공고만 알림.
    #     글 수만 비교하면 여러 글이 한꺼번에 올라오거나 글이 바뀔 때 모집 글을 놓친다.
    try:
        h = S.fetch_hillstate()
        if not h["rows"]:
            raise ValueError("글 목록 0건")
        seen = state.get("hillstate_seen")
        keys = [x["key"] for x in h["rows"]]
        if seen is None:
            print(f"hillstate: 처음 실행 — 현재 글 {len(keys)}개를 본 것으로 기록(알림 없음)")
        else:
            for x in h["rows"]:
                if x["key"] in seen:
                    continue
                if not x["is_recruit"]:
                    print(f"skip(모집 아님): 힐스테이트 — {x['title'][:50]}")
                    continue
                news.append({
                    "board_id": f"hill:{x['key']}",            # 같은 게시판 URL 이라 글마다 따로 구분
                    "source": "hillstate", "title": f"힐스테이트 관악 뉴포레 — {x['title']}",
                    "name": f"힐스테이트 관악 뉴포레 — {x['title'][:30]}", "kicker": "예비임차인 모집 · 공공지원민간임대",
                    "addr": "서울 관악구 조원로 25", "station": "신림동",
                    "supply": "", "operator": "",           # 공고마다 달라 고정값을 넣지 않는다
                    "deadline": "", "dday": "", "urgent": False, "is_recruit": True,
                    "types": [], "url": h["url"], "site": "hillstatenewfore.co.kr", "pdf": None,
                })
        state["_hillstate_seen_new"] = (keys + [k for k in (seen or []) if k not in keys])[:max(200, len(keys))]
        state["_hillstate_count_new"] = h["count"]
    except Exception as e:
        errors.append(f"힐스테이트 뉴포레 확인 실패: {e}")

    # (C) 공간지원리츠 — 제목+작성일이 바뀌고, 그게 모집공고일 때만 알림
    # 2026-11-19부터 꺼 둠: spacereits.co.kr 이 GitHub Actions(해외) IP 를 접속 단계에서 끊는다.
    # 맥북 galchi-automations/housing-local/spacereits.py 가 평일 08:10 에 대신 확인한다.
    # 되살리려면 워크플로 env SPACEREITS_ENABLED: "1".
    for i, (sl, name) in enumerate(S.SPACEREITS.items() if SPACEREITS_ENABLED else []):
        r = S.fetch_spacereits(sl)
        if r.get("error"):
            print(f"공간지원리츠: {name} 실패 — {r.get('why')}")
            if r.get("unreachable"):
                # 다섯 단지가 한 서버라, 접속이 안 되면 나머지도 안 된다 — 기다리지 않고 건너뛴다
                rest = len(S.SPACEREITS) - i - 1
                print(f"공간지원리츠: 접속 안 됨 — 나머지 {rest}곳 건너뜀(상태는 그대로, 다음 실행에서 다시 확인)")
                errors.append(f"공간지원리츠 접속 안 됨({r.get('why')})")
                break
            errors.append(f"{name} 확인 실패({r.get('why')})")
            continue
        prev = state["spacereits"].get(sl, "")
        changed = bool(r["key"]) and r["key"] != prev
        if changed and r["is_recruit"]:
            news.append({
                "source": "spacereits", "title": f"{name} — {r['title'][:60]}",
                "name": name, "kicker": "임차인 모집 · 공공지원민간임대",
                "addr": name, "station": "", "supply": "", "operator": "공간지원리츠",
                "deadline": "", "dday": "", "urgent": False, "is_recruit": True,
                "types": [], "url": r["url"], "site": "", "pdf": None,
            })
        elif changed:
            # 추첨결과·등기·안내문 같은 후속 공지는 조용히 상태만 갱신한다
            print(f"skip(모집 아님): {name} — {r['title'][:50]}")
        state.setdefault("_space_new", {})[sl] = r["key"]

    # (D) SH 주택임대 공고 · (E) 롯데 엘리스 모집공고 — 처음 보는 글 중 조건에 맞는 모집공고만
    def board(label, key, rows, mk):
        seen = state.get(key)
        ids = [str(x["id"]) for x in rows]
        if seen is None:
            print(f"{label}: 처음 실행 — 현재 글 {len(ids)}개를 본 것으로 기록(알림 없음)")
        else:
            for x in rows:
                if str(x["id"]) in seen:
                    continue
                if not x["mine"]:
                    print(f"skip(조건 밖·모집 아님): {label} — {x['title'][:50]}")
                    continue
                news.append(mk(x))
        # 지금 목록에 보이는 글은 절대 잘라내지 않는다(고정 공지가 빠지면 매일 다시 알리게 됨)
        state["_new_" + key] = (ids + [x for x in (seen or []) if x not in ids])[:max(300, len(ids))]

    try:
        sh = [{**x, "id": x["seq"]} for x in S.fetch_sh()]
        if not sh:
            raise ValueError("글 목록 0건")
        board("SH", "sh_seen", sh, lambda x: {
            "board_id": f"sh:{x['id']}", "source": "sh", "title": f"SH — {x['title']}", "name": x["title"][:40],
            "raw_title": x["title"],
            "kicker": "SH 주택임대 공고", "addr": "", "deadline": "", "dday": "", "urgent": False,
            "is_recruit": True, "types": [], "url": x["url"], "site": "", "pdf": None})
    except Exception as e:
        errors.append(f"SH 주택임대 확인 실패: {type(e).__name__}")

    try:
        # 지역 기준이 '서울'에서 '서울+근교 7곳'으로 바뀌어(2026-11-19) 판정을 새로 저장한다(elyes_regions2)
        regions = S.elyes_regions(state.get("elyes_regions2", {}))
        state["_new_elyes_regions2"] = regions
        el = S.fetch_elyes(regions)
        if not el:
            raise ValueError("글 목록 0건")
        def ely_notice(x):
            return {
                "board_id": f"elyes:{x['id']}", "source": "elyes", "title": f"롯데 엘리스 — {x['title']}"
                                            + (" (지역 미확인)" if x["region"] == "미확인" else ""),
                "name": x["title"][:40], "raw_title": x["title"], "kicker": "롯데 엘리스 모집공고", "addr": "",
                "deadline": "", "dday": "", "urgent": False, "is_recruit": True, "types": [],
                "url": x["url"], "apply_url": x.get("apply_url", ""), "site": "", "pdf": None,
                "images": x.get("images", []), "posted": x.get("date", "")}
        board("엘리스", "elyes_seen", el, ely_notice)
        now = dt.datetime.now(KST).replace(tzinfo=None)
        if now.date() != today:                       # 시험에서 today 를 바꾼 경우
            now = dt.datetime.combine(today, dt.time(12, 0))
        def _safe_enrich(n, report=True):             # OCR 중 예외가 나도 이미지 없이 제목 마감만으로 처리
            try:
                return elyes_enrich(n, now)
            except Exception as ex:
                msg = f"엘리스 공고문 읽기 실패({type(ex).__name__}) — 제목 마감만 사용"
                print(f"elyes: {msg} — {str(n.get('title'))[:30]}")
                if report and msg not in errors:      # 추적 글마다 쌓여 '확인 일부 실패' 머리글이 매번 붙지 않게 한 번만
                    errors.append(msg)
                return elyes_enrich({**n, "images": []}, now)
        news[:] = [e for e in (_safe_enrich(n) if n.get("source") == "elyes" else n for n in news) if e]
        # 엘리스도 접수가 열려 있는 동안은 마감 추적에 올린다(2026-11-30: 원효루미니·남영 롯데캐슬이 마감 당일에도
        # 슬랙에 안 나온 건 — 엘리스는 처음 한 번만 보내고 추적 목록에 없었다). 이미 알린 공고는 최근 글만 다시 읽는다.
        new_ids = {n.get("board_id") for n in news if n.get("source") == "elyes"}
        # 이미 마이홈으로 알린 같은 제목은 dedupe 가 신규에서 빼므로 추적에서도 뺀다(마감임박 카드로 또 나가지 않게)
        mh_done = set(state.get("myhome_alerted", []))
        def _by_myhome(title):
            k = tnorm(title)
            return len(k) >= 10 and k in mh_done
        open_now.extend(n for n in news if n.get("source") == "elyes" and (n.get("days_left") or 0) >= 0
                        and n.get("deadline") and not _by_myhome(n.get("raw_title") or n.get("title")))
        cut = today - dt.timedelta(days=ELYES_TRACK_DAYS)
        for x in el:
            if not x["mine"] or f"elyes:{x['id']}" in new_ids or _by_myhome(x["title"]):
                continue
            m = re.match(r"(\d{4})\.(\d{1,2})\.(\d{1,2})", x.get("date") or "")
            try:
                posted = dt.date(int(m[1]), int(m[2]), int(m[3])) if m else None
            except ValueError:
                posted = None
            if posted is None or posted < cut:
                continue
            try:                                  # 재확인 중 예외가 신규 처리 결과까지 '확인 실패'로 만들지 않게 글마다 따로
                e = _safe_enrich(ely_notice(x), report=False)
            except Exception as ex:
                print(f"elyes: 재확인 실패 {type(ex).__name__} — {x['title'][:30]}")
                continue
            if e and not e.get("deadline"):
                print(f"elyes: 마감일을 못 읽어 추적 못 함 — {x['title'][:40]}")      # 공고문 OCR·제목 모두 실패(남영 롯데캐슬 유형)
            if e and e.get("deadline") and (e.get("days_left") or 0) >= 0:
                open_now.append(e)
    except Exception as e:
        errors.append(f"롯데 엘리스 확인 실패: {type(e).__name__}")

    # (F) 마이홈 공공데이터 API — 서울+근교 7곳 공공임대 모집공고. 면적 정보 없음(📐 표시)
    if os.environ.get("MYHOME_API_KEY", "").strip():
        try:
            mh = MH.fetch_notices(today)
            board("마이홈", "myhome_seen", [{**x, "mine": S.mine(x["title"])} for x in mh], myhome_notice)
            # 마이홈도 접수 중인 동안은 마감 추적에 올린다(2026-11-30: 신규 때 한 번만 알리고 마감임박 재알림이 없었음).
            # 이미 다른 출처로 알린 같은 제목은 그쪽이 맡으므로 뺀다
            sent_titles = set(state.get("alerted_titles", []))
            cur = {n.get("board_id") for n in news}
            for x in mh:
                nn = myhome_notice(x)
                if (S.mine(x["title"]) and x.get("deadline") and (x.get("days_left") or 0) >= 0
                        and nn["board_id"] not in cur and tnorm(x["title"]) not in sent_titles):
                    open_now.append(nn)
        except Exception as e:
            errors.append(f"마이홈 API 확인 실패: {MH.redact(str(e))[:60]}")
    else:
        print("myhome: MYHOME_API_KEY 없음 — 건너뜀")

    # (G) 청약홈·GH 직접 수집 — 마이홈에 안 올라오는 공고(2026-11-30: 의왕 백운밸리 리젠시빌 란트·안양냉천 행복주택 누락)
    for label, key, fetch, src in (("청약홈", "applyhome_seen", XS.fetch_applyhome, "applyhome"),
                                    ("GH", "gh_seen", XS.fetch_gh, "gh")):
        mk = lambda x, src=src: extra_notice(src, x, today)
        try:
            res = fetch(today)
            rows, fails = res if isinstance(res, tuple) else (res, [])     # GH 는 (공고, 읽기 실패한 글)
            if fails:                                                      # 못 읽은 글은 seen 에 안 올라가 다음 실행에서 다시 시도된다
                errors.append(f"{label} 상세 {len(fails)}건 읽기 실패: " + " / ".join(f["title"][:20] + "…" for f in fails[:3]))
            board(label, key, [{**x, "mine": not S.for_others(x["title"])} for x in rows], mk)
            cur = {n.get("board_id") for n in news}
            for x in rows:                              # 접수 중인 동안은 마감 추적에 올린다(마감 당일 카드)
                nn = mk(x)
                if (x.get("end") and nn["board_id"] not in cur and (nn.get("days_left") or 0) >= 0
                        and not S.for_others(x["title"])
                        and tnorm(x["title"]) not in set(state.get("myhome_alerted", []))):   # 마이홈이 알린 같은 제목은 그쪽이 맡는다
                    open_now.append(nn)
        except Exception as e:
            errors.append(f"{label} 확인 실패: {type(e).__name__}")

    news = dedupe(news, state)
    news.sort(key=priority)
    return news, errors, open_now


def extra_notice(src: str, x: dict, today: dt.date) -> dict:
    """청약홈(src=applyhome)·GH(src=gh) 항목 → 공고 1건. 마감은 날짜만(시각 모름). 조건표가 없어 카드 관문이 '공고문 확인'으로 보낸다."""
    end = x.get("end") or ""
    left = S.dday_days(end, today) if end else None
    kicker = "청약홈" if src == "applyhome" else "GH"
    title = x["title"]
    region = (x.get("region") or "") + (" " + "·".join(x["cities"]) if x.get("cities") else "")
    return {"board_id": f"{src}:{x['id']}", "source": src, "title": f"{kicker} — {title}", "name": title[:40],
            "raw_title": title, "kicker": f"{kicker} {x.get('kind') or '모집공고'}".strip(), "addr": region.strip(),
            "deadline": end or "공고문 확인", "days_left": left,
            "dday": ("D-DAY" if left == 0 else f"D-{left}") if left is not None else "",
            "urgent": left is not None and 0 <= left <= URGENT_DAYS,
            "is_recruit": True, "types": [], "url": x["url"], "apply_url": x.get("apply_url") or x["url"], "site": "", "pdf": None}


def myhome_notice(x: dict) -> dict:
    """마이홈 API 항목(MH.fetch_notices) → 공고 1건."""
    return {
        "board_id": f"myhome:{x['id']}", "source": "myhome", "title": f"마이홈 — {x['title']}",
        "name": x["title"][:40], "raw_title": x["title"], "kicker": f"{x['insttNm']} {x['suplyTyNm']}",
        "addr": x["region"], "deadline": x["deadline"] or "공고문 확인", "days_left": x["days_left"],
        "dday": ("D-DAY" if x["days_left"] == 0 else f"D-{x['days_left']}") if x["days_left"] is not None else "",
        "urgent": x["days_left"] is not None and 0 <= x["days_left"] <= URGENT_DAYS,
        "is_recruit": True, "types": x["types"], "types_complete": True,
        "url": x["url"], "apply_url": x["url"], "site": "", "pdf": None}


def tnorm(t: str) -> str:
    """제목 비교용: 한글·영문·숫자만, '공고문'→'공고'."""
    return re.sub(r"[^0-9A-Za-z가-힣]", "", (t or "").replace("공고문", "공고"))


def dedupe(news: list[dict], state: dict) -> list[dict]:
    """같은 공고가 마이홈과 다른 출처에 함께 오면 한 번만 알린다. 제목(정규화)이 정확히 같을 때만 같은 공고로 본다
    ('[정정]' 같은 앞뒤 글자가 붙은 새 공고를 빼지 않으려고 부분 일치는 쓰지 않는다).
    - 같은 실행: 마이홈 쪽을 빼고, 남는 공고에 없는 마감 정보를 마이홈에서 옮긴다.
    - 이전 실행: 다른 출처로 먼저 알린 제목(alerted_titles)이면 마이홈을 빼고,
      마이홈으로 먼저 알린 제목(myhome_alerted)이면 SH·엘리스 쪽을 뺀다.
      청년안심주택(soco)은 빼지 않는다('추가모집공고'가 같은 제목으로 매달 새로 올라온다)."""
    before = set(state.get("alerted_titles", []))
    mh_before = set(state.get("myhome_alerted", []))
    key = lambda n: tnorm(n.get("raw_title") or n.get("title"))
    others = {key(n): n for n in news if n.get("source") != "myhome" and len(key(n)) >= 10}
    keep, mh_sent = [], []
    for n in news:
        k = key(n)
        if n.get("source") == "myhome" and len(k) >= 10:
            twin = others.get(k)
            if twin is not None:
                for f in ("deadline", "days_left", "dday", "urgent"):
                    if not twin.get(f) and n.get(f):
                        twin[f] = n[f]                    # 마감 정보는 살린다
                print(f"skip(다른 출처와 중복·합침): 마이홈 — {(n.get('raw_title') or n['title'])[:50]}")
                continue
            if k in before:
                print(f"skip(이미 다른 출처로 알림): 마이홈 — {(n.get('raw_title') or n['title'])[:50]}")
                continue
            mh_sent.append(k)
        elif n.get("source") in ("sh", "elyes", "applyhome", "gh") and k in mh_before:
            print(f"skip(이미 마이홈으로 알림): {n.get('source')} — {(n.get('raw_title') or n['title'])[:50]}")
            continue
        keep.append(n)
    state["_new_alerted_titles"] = (list(others) + [o for o in state.get("alerted_titles", []) if o not in others])[:500]
    state["_new_myhome_alerted"] = (mh_sent + [o for o in state.get("myhome_alerted", []) if o not in mh_sent])[:500]
    return keep


def refresh_tracking(state: dict, open_now: list[dict], today: dt.date) -> list[dict]:
    """접수 중인 공고를 state 에 쌓아두고, 매 실행마다 D-day 를 다시 센다.

    신규 공고만 보던 예전 방식은 '어제 이미 알린 공고가 오늘 마감'인 경우를
    통째로 놓쳤다(천호한강 9/9 마감을 마감임박 0건으로 보고한 건).
    """
    keep: dict = {}
    for row in list(state.get("tracking", [])) + open_now:
        key = str(row.get("board_id") or row.get("url"))
        keep[key] = {**keep.get(key, {}), **row}

    held = {str(h.get("board_id")) for h in state.get("apply_hold") or []}   # 신청 시작 전 보류 공고는 시작 뒤에 보낸다
    alive, urgent = [], []
    for row in keep.values():
        if str(row.get("board_id")) in held:
            continue
        if S.for_others(row.get("raw_title") or row.get("title") or ""):   # 배포 전부터 추적하던 신혼·고령자 전용도 뺀다(2026-12-13)
            continue
        left = S.dday_days(row.get("deadline", ""), today)
        if left is None or left < 0:
            continue                      # 마감된 건 목록에서 뺀다
        row["days_left"] = left
        row["dday"] = S.dday(row["deadline"], today)
        alive.append(row)
        if left <= URGENT_DAYS:
            urgent.append(row)
    alive.sort(key=lambda r: deadline_key(r, today))
    urgent.sort(key=lambda r: deadline_key(r, today))
    # 엘리스 행은 공고문 읽은 값(날짜 객체 등)이 들어 있어 저장하지 않는다 — 매 실행마다 다시 읽어 채운다
    state["tracking"] = [r for r in alive if r.get("source") != "elyes"]
    return urgent


def deadline_key(n: dict, today: dt.date) -> tuple[int, int]:
    """마감이 빠른 순 정렬 키: (남은 일수, 마감 시각 분). 시각이 없으면 하루의 끝으로 본다."""
    d = n.get("deadline") or ""
    left = S.dday_days(d, today)
    m = re.search(r"(\d{1,2}):(\d{2})", d)
    return (left if left is not None else 999, int(m[1]) * 60 + int(m[2]) if m else 24 * 60)


# ─────────────────────────── 카드 ───────────────────────────

def clean_name(raw: str) -> str:
    """'[민간임대] 태릉입구역 세이지움 태릉입구역 최초모집공고' → '세이지움 태릉입구역'"""
    s = re.sub(r"^\[.*?\]\s*", "", raw)
    s = re.sub(r"\s*(최초|추가|예비임차인)?\s*모집\s*공고.*$", "", s).strip()
    toks, seen = [], set()
    for t in s.split():                      # 역명이 두 번 들어간 공고명이 흔하다
        if t in seen:
            continue
        seen.add(t)
        toks.append(t)
    return " ".join(toks).strip()


def short_supply(s: str) -> str:
    """'총 927세대 중 공공지원민간임대 546세대 (특별공급 111세대, 일반공급 435세대)'
       → '546세대 · 특별 111 / 일반 435'"""
    if not s:
        return ""
    m = re.search(r"공공지원민간임대\s*([\d,]+)\s*세대", s) or re.search(r"([\d,]+)\s*세대", s)
    head = f"{m.group(1)}세대" if m else s[:20]
    sp = re.search(r"특별\S*\s*([\d,]+)", s)
    gn = re.search(r"일반\S*\s*([\d,]+)", s)
    if sp and gn:
        return f"{head} · 특별 {sp.group(1)} / 일반 {gn.group(1)}"
    return head


def card_data(n: dict, today: dt.date) -> dict:
    name = n.get("name") or clean_name(n["title"])

    types = n.get("types") or []
    if not types and n.get("pdf"):
        types = fetch_types(n["pdf"])
    def _rng(vals):
        lo, hi = min(vals), max(vals)
        return fmt_num(lo) if lo == hi else f"{fmt_num(lo)}~{fmt_num(hi)}"
    rows = [{"name": t["label"] or "타입",
             "area": f"전용 {t['area']}㎡" if t["area"] else "전용면적 확인 실패",
             "deposit": _rng([p["deposit"] for p in t["prices"]]),
             "rent": _rng([p["rent"] for p in t["prices"]])} for t in types[:4]]
    if not rows:
        rows = [{"name": "평형별 조건", "area": "확인 실패",
                 "deposit": "—", "rent": "—"}]

    # 자격은 공고마다 달라 지어내지 않는다(예전엔 '만 19~39세 무주택' 등을 고정으로 넣었음)
    quals = ["자격 조건: 공고문 확인"]

    return {
        "kicker": n.get("kicker") or f"{kind_of(n['title'])} · 청년안심주택",
        "name": name[:22],
        "subtitle": f"공공지원민간임대 · {n.get('posted') or today} 공고",
        "deadline": n.get("deadline") or "공고문 확인",
        "dday": n.get("dday") or "확인",
        "addr": n.get("addr") or "공고문 확인",
        "station": n.get("station") or "",
        "supply": short_supply(n.get("supply", "")) or "공고문 확인",
        "operator": (n.get("operator") or "")[:28],
        "types": rows,
        "quals": quals,
        "url": n.get("site") and f"https://{n['site'].replace('https://','')}" or n["url"],
        "url_label": (n.get("site") or n["url"]).replace("https://", "")[:40],
    }


# ─────────────────────────── 메인 ───────────────────────────

def _apply_url(n: dict) -> str:
    """신청 버튼 주소. 공고 본문의 '청약신청 페이지' 줄(sources.parse_body)에 적힌 주소만 인정한다."""
    u = (n.get("apply_url") or "").strip()
    return u if u and len(u) <= 3000 and "soco.seoul.go.kr" not in u else ""


# [변경 2026-12-18 3차] "1"(기본): 슬랙 발송은 예전 그대로(요약 + 공고별 메시지 + 마감임박 반복 알림), 요약 메시지에
#   [한 페이지로 보기] 버튼만 붙이고 한 페이지(docs/index.html)를 갱신 · "0": 버튼·페이지 없이 예전 흐름 그대로(되돌리기용)
ONEPAGE = os.environ.get("SLACK_ONEPAGE", "0") == "1"   # [변경 2026-12-18] 사용자 요청으로 버튼·한 페이지 끔(슬랙은 예전 그대로). 다시 켜려면 SLACK_ONEPAGE=1

MIN_AREA = float(os.environ.get("MIN_AREA", "30"))   # 전용 이 값(㎡) 미만 타입은 표에서 뺀다


def newlywed_only(text: str) -> bool:
    """표 행의 유형·타입 글자가 신혼부부·신생아 전용인지('신혼부부 특별공급'). '청년 또는 신혼부부'는 청년도 되므로 아님.
    사용자는 신혼부부 자격이 없어(2026-12-13) 이런 행은 카드에 싣지 않는다."""
    t = re.sub(r"신혼희망타운", "", re.sub(r"\s+", "", text or ""))   # 단지 이름('과천 S4 신혼희망타운 46A')은 유형이 아니다(검수 1/2)
    return bool(re.search(r"신혼|신생아", t)) and not re.search(r"청년|예술|대학생|사회초년", t)


def short_kind(kind: str) -> str:
    """'청년 또는 신혼 부부 특별' → '청년 특별' (표 칸이 좁아 짧게, 신혼은 사용자 조건 밖이라 적지 않음)."""
    k = kind or ""
    base = "청년" if "청년" in k else ""
    sup = "특별" if "특별" in k else "일반" if "일반" in k else ""
    return " ".join(x for x in (base, sup) if x) or k[:10]


def _area_val(t: dict) -> float | None:
    try:
        return float(t["area"]) if t.get("area") else None
    except ValueError:
        return None


# ─────────────────────────── 자격 조건 ───────────────────────────

_ELIG_CACHE: dict[str, list[str]] = {}


def eligibility_of(n: dict) -> list[str]:
    """공고문 글자에서 자격 조건 요약(판정 없음). 청년안심주택=공고문 PDF, SH·힐스테이트·마이홈=공고 페이지 본문.
    못 읽으면 빈 목록 → 카드에 '자격: 공고문 확인'. 같은 실행 안에서는 주소별로 한 번만 읽는다."""
    src = n.get("pdf") or n.get("url") or ""
    if not src or n.get("source") == "myhome":
        return []          # myhome.go.kr 은 GitHub 실행 환경에서 접속이 막힌다(2026-11-18 점검, 11/23 미리보기에서 시간 초과 재확인)
    if src in _ELIG_CACHE:
        return _ELIG_CACHE[src]
    try:
        text = ELIG.pdf_text(src) if n.get("pdf") else ELIG.html_text(src)
        items = ELIG.summarize(text)
        if items and not n.get("pdf"):
            items.append(ELIG.MORE)                 # 페이지 본문은 공고문 일부만 담고 있다
    except Exception as e:
        print(f"자격: 읽기 실패 {str(n.get('board_id') or '')[:20]} ({type(e).__name__})")
        items = []
    _ELIG_CACHE[src] = items
    return items


# ─────────────────────────── 롯데 엘리스 ───────────────────────────

def _md(d: dt.datetime, with_time: bool = True) -> str:
    s = f"{d.month}/{d.day}({WD[d.weekday()]})"
    return s + (f" {d:%H:%M}" if with_time and d.time() not in (dt.time(0, 0), dt.time(23, 59)) else "")


def elyes_enrich(n: dict, now: dt.datetime, images: list[bytes] | None = None) -> dict | None:
    """엘리스 공고 1건: 공고문 이미지를 읽어 임대조건·일정을 채운다. 신청 마감이 지났으면 None(보내지 않음).
    마감은 공고문 표 → 제목 '(접수기간: …)' 순으로 찾고, 둘 다 없으면 '마감일 확인 필요'로 보낸다."""
    title = n.get("raw_title") or n.get("title", "")
    td = S.elyes_title_deadline(title, n.get("posted", ""))
    if images is None:
        images = S.elyes_images(n.get("images") or [])
    r = OCR.read_images(images) if images else {"rows": [], "apply": (None, None), "winner": None,
                                                 "contract": (None, None), "errors": ["공고문 이미지 없음"]}
    for e in r["errors"]:
        print(f"elyes: {title[:30]} — {e}")
    end = r["apply"][1]
    ocr_ok = True                          # 공고문 일정이 제목과 맞는지(다르면 공고문 시작도 믿지 않는다)
    if end and td and end.date() != td[0]:
        ocr_ok = False
        print(f"elyes: 제목 마감 {td[0]} 와 공고문 {end:%Y-%m-%d} 가 달라 제목 날짜를 씀 — {title[:40]}")
        end = None
    if end is None and td:
        hh = td[1] if td[1] is not None and td[1] < 24 else None
        end = dt.datetime.combine(td[0], dt.time(hh, 0) if hh is not None else dt.time(23, 59))
    if end and end < now:
        print(f"skip(마감됨): 엘리스 — {title[:50]} — 마감 {end:%m/%d %H:%M}")
        return None
    rows = r["rows"] if r["rows"] and all(OCR.plausible(x) for x in r["rows"]) else []
    m = dict(n)
    try:                                   # 자격: 공고문 이미지 본문(표 밖 글자) + 표 비고 칸
        m["elig"] = ELIG.summarize(ELIG.image_text(images) + "\n" + " ".join(x.get("note", "") for x in r["rows"]))
    except Exception as e:
        print(f"elyes: 자격 읽기 실패 ({type(e).__name__})")
        m["elig"] = []
    m["ely_rows"] = rows
    a0 = r["apply"][0] if r["apply"][1] and ocr_ok else None
    ts = S.elyes_title_start(title, n.get("posted", ""))
    if a0 is None and ts:                  # 공고문에서 시작을 못 읽으면 제목의 접수 시작(날짜만이면 시각 00:00 = 모름)
        a0 = dt.datetime.combine(ts[0], dt.time(ts[1], 0) if ts[1] is not None else dt.time(0, 0))
        if end and a0 > end:
            a0 = None
    elif a0 is not None and ts and ts[1] is not None and a0.date() == ts[0] and a0.time() == dt.time(0, 0):
        a0 = dt.datetime.combine(ts[0], dt.time(ts[1], 0))   # 공고문은 날짜만 읽힘 → 같은 날 제목의 시각으로 보충(독산 10시)
    # 신청 끝은 카드 머리의 마감과 같은 값(end) — 공고문·제목 마감이 다를 때 버튼 '…까지'와 머리 마감이 어긋나지 않게
    m["ely_sched"] = {"apply": (a0, end), "winner": r["winner"],
                      "contract": r["contract"]}
    if end:
        left = (end.date() - now.date()).days
        m.update(deadline=_md(end), days_left=left, dday="D-DAY" if left == 0 else f"D-{left}",
                 urgent=0 <= left <= URGENT_DAYS)
    else:
        m.update(deadline="", days_left=None, dday="", urgent=False)
    return m


def _man(won: int) -> str:
    """원 → 만원 문자열: 10000000 → '1,000' · 628000 → '62.8'."""
    return f"{won / 10000:,.1f}".rstrip("0").rstrip(".")


def _ely_rent(r: dict) -> str:
    """월세(만원). 세대별 변동폭이 있으면 '56~57.1'."""
    return _man(r["rent"]) + (f"~{_man(r['rent_max'])}" if r.get("rent_max") else "")


def _ely_dep(r: dict) -> str:
    """보증금(만원). 공고문이 범위로 적었으면 그대로 '1,000~1,500'(어바니엘 한강 2026-12-10, 사용자 결정 2026-12-11)."""
    return _man(r["deposit"]) + (f"~{_man(r['deposit_max'])}" if r.get("deposit_max") else "")


def _ely_sched_text(sc: dict) -> str:
    a0, a1 = sc.get("apply") or (None, None)
    c0, c1 = sc.get("contract") or (None, None)
    parts = []
    if a1:
        parts.append("신청 " + (f"{_md(a0)}~" if a0 else "") + (
            f"{a1:%H:%M}" if a0 and a0.date() == a1.date() else _md(a1)))
    if sc.get("winner"):
        parts.append(f"발표 {_md(sc['winner'])}")
    if c1:
        parts.append("계약 " + (f"{_md(c0, False)}~" if c0 else "") + _md(c1, False))
    return " · ".join(parts)


def _ely_apply_label(sc: dict, today: dt.date | None, now: dt.datetime | None = None) -> str:
    """신청하기 버튼 글자에 신청 기간: 시작 전 '신청하기 · 12/11(금) 18:00부터', 시작 뒤 '신청하기 · 12/13(일) 18:00까지'
    (2026-12-13 사용자 요청 — 엘리스는 계약신청 창을 주소로 바로 열 수 없어 날짜를 버튼에 보인다)."""
    a0, a1 = sc.get("apply") or (None, None)
    if now is None:
        now = dt.datetime.now(KST).replace(tzinfo=None)
        if today and now.date() != today:          # 시험·재현에서 today 를 바꾼 경우: 그 날 정오 기준
            now = dt.datetime.combine(today, dt.time(12, 0))
    # 시작 시각을 모르면(00:00 — 제목에 날짜만) 시작일 당일까지 '…부터'(그날 몇 시에 열리는지 모르므로 '까지'로 단정하지 않음)
    if a0 and (a0 > now if a0.time() != dt.time(0, 0) else now.date() <= a0.date()):
        return f"신청하기 · {_md(a0)}부터"
    if a1:
        return f"신청하기 · {_md(a1)}까지"
    return "신청하기"


def elyes_slack_item(n: dict, today: dt.date | None = None) -> dict:
    """엘리스 공고 카드. 표: 타입 · 보증금 · 월세 (+ 공고문에 있는 층·향·용도·세대수). 못 읽은 값은 '공고문 확인'."""
    raw = n.get("raw_title") or n.get("name") or ""
    name = re.sub(r"\s*[(（][^)）]*[)）][^\]]*$", "", raw)            # 끝의 '(접수기간: …)' · '(공고일: …)' 떼기
    name = re.sub(r"\s+", " ", re.sub(r"\[([^\]]+)\]", r"\1 ", name)).strip()[:40] or "엘리스 공고"
    left, dd = n.get("days_left"), n.get("dday", "")
    urgent = left is not None and 0 <= left <= URGENT_DAYS
    top = (f"⚠️ {dd} · " if urgent and dd else "") + f"{name} · 마감 {n.get('deadline') or '확인 필요'}"
    flags = [] if n.get("deadline") else ["⏰ 마감일 확인 필요"]
    if n.get("deadline") and deadline_passed(n["deadline"], today or dt.datetime.now(KST).date()):
        flags.append(f"⌛ 오늘 {n['deadline'].split()[-1]} 마감 시각이 지났을 수 있음 — 신청 가능 여부 확인")
    allr0 = n.get("ely_rows") or []
    allr = [r for r in allr0 if not newlywed_only(f"{r.get('type', '')} {r.get('kind', '')}")]   # 신혼 전용 타입 빼기
    # 전용면적이 적힌 공고(예: 어바니엘 염창)는 다른 출처와 같은 기준으로 MIN_AREA㎡ 미만 타입을 뺀다
    src = [r for r in allr if not r.get("area") or float(r["area"]) >= MIN_AREA]
    skip = (bool(allr) and not src) or (bool(allr0) and not allr)
    dropped = len(allr) - len(src)
    if not src or any(not r.get("area") for r in src):
        flags.append("📐 면적 확인 필요")
    sched = _ely_sched_text(n.get("ely_sched") or {})
    if src:
        opt = [(k, h) for k, h in (("area", "전용㎡"), ("floor", "층"), ("dir", "향"), ("use", "용도"), ("units", "세대수"))
               if any(r.get(k) for r in src)]
        pre = [("kind", "구분")] if any(r.get("kind") for r in src) else []      # 보증금 고정형/선택형(문래 롯데캐슬)
        head = [h for _, h in pre] + ["타입", "보증금(만원)", "월세(만원)"] + [h for _, h in opt]
        rows = [[r.get(k) or "-" for k, _ in pre] + [r["type"] or "확인 실패", _ely_dep(r), _ely_rent(r)]
                + [r.get(k) or "-" for k, _ in opt] for r in src]
        fallback = "\n".join(" · ".join(x for x in [
            r.get("kind", ""), r["type"] or "타입 확인 실패", f"보증금 {_ely_dep(r)}만", f"월 {_ely_rent(r)}만",
            " ".join(x for x in (r.get("floor"), r.get("dir"), r.get("use")) if x)] if x) for r in src)
    else:
        head, rows, fallback = None, None, "임대조건: 공고문 확인"
    if sched:
        fallback += "\n" + sched
    # 비고 중 자격 칸에 이미 들어간 것(예: '여성만 입주가능' → 성별 여성만, '청년 일반 공급' → 공급 일반)은 빼서 중복을 없앤다
    notes = sorted({r["note"] for r in src if r.get("note") and not ELIG.summarize(" ".join([r["note"]] * 6))})
    note = " · ".join(x for x in [
        "단위: 만원" if rows else "", sched or "신청 일정: 공고문 확인",
        ("비고 " + ", ".join(notes)) if notes else "",
        f"전용 {MIN_AREA:g}㎡ 미만 {dropped}개 타입 제외" if dropped and not skip else "",
        ] if x)
    return {"top": top, "flags": flags, "rows": rows, "head": head, "money_cols": [len(pre) + 1, len(pre) + 2] if src else [1, 2],
            "elig": ELIG.line(n.get("elig") or []), "elig_items": list(n.get("elig") or []),
            "caption": f"{name} 임대조건", "note": note, "fallback_text": fallback,
            "urgent": urgent, "skip": skip, "dropped_types": dropped,
            # 단지 페이지(타입별 계약신청 버튼) — 못 찾으면 그 공실세대 게시물로(버튼은 항상 보이게, 2026-12-13 사용자 요청)
            "notice_url": n["url"], "apply_url": _apply_url(n) or n["url"],
            "apply_label": _ely_apply_label(n.get("ely_sched") or {}, today),
            "title": top, "summary": fallback, "meta": note}


def _not_started(start: str, today: dt.date) -> bool:
    """'11/30(월) 00:00' 이 오늘 이후(시각까지 비교)인지. 연도는 오늘 기준(연말·연초 걸침은 6개월 넘게 과거면 다음 해)."""
    m = re.match(r"(\d{1,2})/(\d{1,2})(?:\([^)]*\))?\s*(?:(\d{1,2}):(\d{2}))?", start or "")
    if not m:
        return False
    now = dt.datetime.now(KST).replace(tzinfo=None)
    if now.date() != today:                        # 시험·재현에서 today 를 바꾼 경우: 그 날 정오 기준(실제 시계에 기대지 않는다)
        now = dt.datetime.combine(today, dt.time(12, 0))
    d = dt.datetime(today.year, int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), int(m.group(4) or 0))
    if (now - d).days > 180:
        d = d.replace(year=d.year + 1)
    elif (d - now).days > 180:                     # 1/1 에 '12/31' 시작 → 작년 12/31(이미 시작함)
        d = d.replace(year=d.year - 1)
    return d > now


def slack_item(n: dict, today: dt.date, fetch_pdf: bool = True) -> dict:
    """공고 1건 → 슬랙 메시지 1개에 들어갈 값. 모르는 값은 지어내지 않고 '확인 실패'·'공고문 확인'.
    전용 MIN_AREA㎡ 미만 타입은 표에서 빼고, 모든 타입이 미만이면 skip=True(보내지 않음)."""
    if n.get("source") == "elyes" and "ely_rows" in n:
        return elyes_slack_item(n, today)
    title = n.get("title", "")
    name = n.get("name") or clean_name(title) or "공고"
    left = n.get("days_left")
    if left is None and n.get("deadline"):
        left = S.dday_days(n["deadline"], today)
    dd = n.get("dday") or (S.dday(n["deadline"], today) if n.get("deadline") else "")
    urgent = left is not None and 0 <= left <= URGENT_DAYS
    deadline = n.get("deadline") or "공고문 확인"
    start = n.get("apply_start") or ""
    period = f"신청 {start} ~ 마감 {deadline}" if start and n.get("deadline") else f"마감 {deadline}"
    top = (f"⚠️ {dd} · " if urgent and dd else "") + f"{name} · {period}"

    types = n.get("types") or []
    complete = n.get("types_complete", True)
    if not types and fetch_pdf and n.get("pdf"):
        try:
            types, complete = fetch_types(n["pdf"], with_status=True)
        except Exception as e:
            print(f"slack: PDF 읽기 실패 {n.get('board_id')} ({type(e).__name__})")
            types, complete = [], False

    all_types = types
    types = [t for t in types if not newlywed_only(f"{t.get('kind', '')} {t.get('label', '')}")]   # 신혼 전용 행 빼기
    newly = len(all_types) - len(types)
    known = [t for t in types if _area_val(t) is not None]
    kept = [t for t in types if _area_val(t) is None or _area_val(t) >= MIN_AREA]
    # 모든 타입이 면적 미만일 때만 뺀다. 표 일부를 못 읽었으면(못 읽은 쪽에 큰 타입이 있을 수 있음) 빼지 않는다
    skip = bool(types) and complete and len(known) == len(types) and not kept
    if all_types and not types and complete:      # 읽은 표가 전부 신혼 전용 — 사용자가 넣을 수 있는 집이 없음
        skip = True
    area_unknown = (not types) or (not complete) or any(_area_val(t) is None for t in kept)

    if kept:
        rows = [[t["label"] or "확인 실패", t["area"] or "확인 실패", short_kind(t["kind"]), p["ratio"],
                 fmt_num(p["deposit"]), fmt_num(p["rent"])] for t in kept for p in t["prices"]]
        fallback = type_lines(kept)
    elif n.get("pdf"):
        rows = None                    # 표를 못 읽음 — '확인 실패'만 찬 표 대신 한 줄(2026-11-23 사용자 지시)
        fallback = "임대조건: 공고문 확인"
    else:
        rows = None                                                      # PDF 가 없는 출처(힐스테이트·SH·엘리스 등)
        fallback = "임대조건: 공고문 확인"

    if rows and kept and not complete:
        rows.append(["확인 실패"] * 6)                                   # 읽지 못한 표가 더 있음
    kind = kind_of(title) if title else "모집공고"
    note = f"단위: 만원 · 보증금 비율마다 한 행 · {kind}" if rows else kind     # 표가 없으면 단위 설명은 군더더기
    if not complete and types:
        note += " · 일부 표를 읽지 못함(공고문 확인)"
    if len(kept) < len(types) and not skip:
        note += f" · 전용 {MIN_AREA:g}㎡ 미만 {len(types) - len(kept)}개 타입 제외"
    if newly and not skip:
        note += f" · 내 조건 밖 {newly}개 타입 제외"     # 신혼 글자는 싣지 않는다(2026-12-13 사용자 지시)
    if "elig" not in n and fetch_pdf:
        n = {**n, "elig": eligibility_of(n)}
    elig = list(n.get("elig") or [])
    flags = ["📐 면적 확인 필요"] if area_unknown else []
    if not n.get("deadline") or n["deadline"] == "공고문 확인":
        flags.insert(0, "⏰ 마감일 확인 필요")
    elif deadline_passed(n["deadline"], today):
        flags.insert(0, f"⌛ 오늘 {n['deadline'].split()[-1]} 마감 시각이 지났을 수 있음 — 신청 가능 여부 확인")
    if start and _not_started(start, today):       # 신청 링크가 '신청기간이 아님'으로 뜨는 때를 미리 알린다
        flags.insert(0, f"⏳ 신청 시작 전 — {start}부터 신청 가능")
    kinds = [t.get("kind") or "" for t in kept]
    if any("특별" in k for k in kinds) and any("일반" in k for k in kinds):
        flags.append("🎯 소득 낮음 → 특별공급 행 지원 가능(소득 순위·기준은 공고문 확인)")
    if "예술인" in title or any(k == "예술인" for k, _ in elig):
        flags.append("🎨 예술인 대상 공급·자격 언급 있음 — 공고문 확인")
    if area_unknown and n.get("area_rule"):        # 매입임대처럼 집별 면적이 없고 가구원수별 기준만 있는 공고
        # 표가 이미 기준 행(면적 칸에 '40㎡ 이하' 등)이면 위 줄은 겹치니 붙이지 않는다
        in_rows = kept and all(str(t.get("area", "")).endswith(("이하", "초과", "미만")) for t in kept)
        keep = [f for f in flags if f.startswith(("⏰", "⌛", "⏳", "🎯", "🎨"))]   # 마감·신청 시작·내 조건 표시는 남긴다
        flags = keep if in_rows else keep + [f"📐 전용면적 기준: {n['area_rule']}"]
    return {"top": top, "flags": flags,
            "elig": ELIG.line(elig), "elig_items": elig,
            "rows": rows, "caption": f"{name} 임대조건", "note": note, "fallback_text": fallback,
            "urgent": urgent, "skip": skip, "dropped_types": len(types) - len(kept), "dropped_newlywed": newly,
            "notice_url": n["url"], "apply_url": _apply_url(n),
            # 예전 카드 형식(send_notices)과의 호환용
            "title": top, "summary": fallback, "meta": note}


def attach_detail(c: dict, n: dict, today: dt.date, now: dt.datetime | None = None) -> None:
    """[변경 2026-12-18 4차] 공고별 슬랙 메시지에 📅 일정·📍 위치 줄을 붙인다(값은 공고 원본에 있는 것만, 한 페이지 항목과 같은 규칙).
    예고면 [공고문 보기] 버튼 글자에 신청 시작 시각. 실패해도 카드는 그대로 나간다."""
    try:
        now = now or dt.datetime.now(KST).replace(tzinfo=None)
        it = OP.entry(c, n, today, apply_url=c.get("apply_url") or "", now=now)
        per = OP.period_text(it)
        lines = [f"신청 {per}" if per != OP.CHECK else f"신청 기간 {OP.CHECK}"]
        lines += [f"{k} {v}" for k, v in it.get("timeline") or [] if k not in ("신청 시작", "신청 마감")]
        c["sched_lines"] = lines
        c["loc"] = " · ".join(x for x in (it.get("addr"), it.get("station")) if x)
        s = OP._start_eff(it)
        if s and now < s:
            c["start_hint"] = OP._md(s, it.get("start_t"), False)
    except Exception as ex:
        print(f"slack: 일정·위치 줄 생략({type(ex).__name__}) — {str(n.get('name') or n.get('title'))[:20]}")


def gated(n: dict, today: dt.date) -> dict:
    """공고 1건 → 공통 읽기(reader) → 카드 → 보내기 전 관문(gate). 실패는 카드에 '무엇이 왜'로 적고 실패 목록에 쌓는다."""
    try:
        dry = os.environ.get("DRY_RUN") == "1"   # 드라이런은 사본 보관(릴리스 업로드)도 하지 않는다
        card, res, probs = GATE.prepare(n, lambda m: slack_item(m, today), archive=None if dry else AR.to_github)
    except Exception as e:                       # 관문 자체가 터져도 카드는 보낸다(표시 달고)
        print(f"gate: 오류 {type(e).__name__} — {str(n.get('title'))[:30]}")
        card = slack_item(n, today)
        card["gate"] = [f"점검 — 자동 점검 중 오류({type(e).__name__})"]
        res, probs = {"files": []}, card["gate"]
    print(f"gate: {'통과' if not probs else '실패 ' + '; '.join(probs)[:200]} — {card['top'][:40]}"
          f" | {' / '.join(card.get('read_how', []))[:200]}")
    if probs and os.environ.get("DRY_RUN") != "1" and not os.environ.get("TEST_SEND"):
        GATE.record(n, probs, res)
    return card


def fallback_card(n: dict) -> dict:
    """카드 만들기가 예외로 실패했을 때 — 이름·마감·링크만 담은 최소 카드(공고를 놓치지 않기 위함)."""
    name = n.get("name") or n.get("title") or "공고"
    top = f"{name} · 마감 {n.get('deadline') or '공고문 확인'}"
    return {"top": top, "flags": ["⚠ 카드 자동 작성 실패 — 공고문 확인"], "elig": "", "elig_items": [], "rows": None,
            "caption": f"{name} 임대조건", "note": "", "fallback_text": "임대조건: 공고문 확인",
            "urgent": bool(n.get("urgent")), "skip": False, "dropped_types": 0,
            "notice_url": n.get("url") or "https://soco.seoul.go.kr",
            # 엘리스는 대체 카드에도 신청하기(단지 페이지, 없으면 공실세대 게시물) — 2026-12-13 사용자 요청 '버튼은 항상 보이게'
            "apply_url": _apply_url(n) if n.get("source") == "soco"
            else (_apply_url(n) or n.get("url") or "") if n.get("source") == "elyes" else "",
            "title": top, "summary": "임대조건: 공고문 확인", "meta": ""}


def deadline_passed(deadline: str, today: dt.date) -> bool:
    """오늘 마감인데 마감 시각('11/30(월) 10:00')이 이미 지났는지. 시각이 없으면 False.
    정기 실행이 몇 시간씩 늦어 오전 마감 공고가 마감 뒤에 나가는 일이 있어 카드에 알린다."""
    m = re.search(r"(\d{1,2}):(\d{2})", deadline or "")
    if not m or S.dday_days(deadline, today) != 0:
        return False
    now = dt.datetime.now(KST).replace(tzinfo=None)
    if now.date() != today:
        now = dt.datetime.combine(today, dt.time(12, 0))
    return now.time() > dt.time(int(m.group(1)) % 24, int(m.group(2)))


def myhome_queue_item(n: dict, kind: str, today: dt.date) -> dict:
    """맥북 대기열 1건. key 는 공고·종류(new/urgent)·날짜 — 마감임박은 날마다 새로 알린다(GitHub 에서 보내던 때와 같게).
    n 은 JSON 으로 저장할 수 있는 값만 남긴다(날짜 등은 글자로)."""
    n = json.loads(json.dumps(n, ensure_ascii=False, default=str))
    return {"key": f"{n.get('board_id') or n.get('url')}|{kind}|{today}", "kind": kind, "queued": str(today), "n": n}


def myhome_queue_merge(old: list[dict], new: list[dict], today: dt.date) -> list[dict]:
    """대기열 = 새 항목 + 기존 항목(같은 key 는 하나), MYHOME_QUEUE_DAYS 일 지난 것은 뺀다.
    보냈는지는 맥북 쪽 기록(housing-local/myhome_state.json)이 맡는다 — 이 저장소에는 쓰지 않는다."""
    cut = str(today - dt.timedelta(days=MYHOME_QUEUE_DAYS))
    out, keys = [], set()
    for q in new + list(old or []):
        if not isinstance(q, dict) or not q.get("key") or q["key"] in keys or str(q.get("queued", "")) < cut:
            continue
        qn = q.get("n") or {}
        if S.for_others(qn.get("raw_title") or qn.get("title") or ""):   # 이미 들어가 있던 신혼·고령자 전용도 뺀다(2026-12-13)
            continue
        keys.add(q["key"])
        out.append(q)
    return out


def test_send(spec: str) -> int:
    """수동 시험 발송: TEST_SEND='sh:313647' 처럼 출처:번호 1건을 관문까지 거쳐 슬랙에 '🧪 시험'으로. 상태 파일 변경 없음."""
    src, _, nid = spec.partition(":")
    today = dt.datetime.now(KST).date()
    if src == "myhome":
        # 마이홈은 여기(GitHub)서 공고 페이지를 못 연다 → API 값으로 대기열 항목만 만들어 로그에 찍는다(발송 안 함).
        # 맥북: housing-local/myhome_local.py --test <이 줄의 JSON 을 담은 파일> 로 🧪 시험 카드를 보낸다.
        x = next((x for x in MH.fetch_notices(today) if str(x["id"]) == nid), None)
        if not x:
            print(f"시험 발송: 마이홈 {nid} 를 API 결과(범위 안)에서 못 찾음")
            return 1
        print("MYHOME_ITEM_JSON " + json.dumps(myhome_queue_item(myhome_notice(x), "new", today), ensure_ascii=False))
        return 0
    if src != "sh":
        print(f"시험 발송: 지원 안 하는 출처 {src}")
        return 1
    x = next((x for x in S.fetch_sh(3) if x["seq"] == nid), None)
    if not x:
        print(f"시험 발송: SH {nid} 를 목록 3쪽 안에서 못 찾음")
        return 1
    n = {"board_id": f"sh:{nid}", "source": "sh", "title": f"SH — {x['title']}", "name": x["title"][:40],
         "raw_title": x["title"], "kicker": "SH 주택임대 공고", "addr": "", "deadline": "", "dday": "",
         "urgent": False, "is_recruit": True, "types": [], "url": x["url"], "site": "", "pdf": None}
    c = gated(n, today)
    slk = SL.from_env()
    if not slk or os.environ.get("DRY_RUN") == "1":
        print("시험 발송: 보낼 곳 없음/드라이런 — 카드만 출력")
        _print_card("시험", c)
        return 0
    ok = slk.send_notice({**c, "top": "🧪 시험 · " + c["top"]})
    if ok and isinstance(slk, SL.SlackBot) and c.get("files"):
        slk.upload_thread(c["files"])
    print(f"시험 발송: {'성공' if ok else '실패 ' + slk.last_error}")
    return 0 if ok else 1


def _with_deadline(n: dict, d: dt.date) -> dict:
    """견본용: 마감일만 바꾼 사본. 미리 계산된 D-day 값은 지워서 새 마감일로 다시 센다."""
    m = {k: v for k, v in n.items() if k not in ("dday", "days_left")}
    m["deadline"] = f"{d.month}/{d.day}"
    return m


def slack_test() -> int:
    """수동 실행 '슬랙 시험': 최근 실제 공고로 견본 3건을 보낸다(공고 1건 = 메시지 1개, 표 형식).
    1) 일반  2) 마감 임박(D-1)  3) 면적 확인 필요(PDF 표에 전용면적이 없는 공고).
    마감일은 견본용 가상값. 상태 파일·카톡은 건드리지 않는다."""
    slk = Slack.from_env()
    if not slk:
        print("slack test: SLACK_WEBHOOK_URL 이 없습니다")
        return 1
    today = dt.datetime.now(KST).date()
    picks: dict[str, dict] = {}
    try:
        for n in S.fetch_soco(0, max_pages=3):
            if len(picks) == 3:
                break
            if not n.get("pdf"):
                continue
            n["types"], n["types_complete"] = fetch_types(n["pdf"], with_status=True)
            if not n["types"]:
                continue
            c = slack_item(n, today, fetch_pdf=False)
            if c["skip"]:
                continue
            if c["flags"]:
                picks.setdefault("area", n)
            elif "normal" not in picks:
                picks["normal"] = n
            elif "soon" not in picks:
                picks["soon"] = n
    except Exception as e:
        print(f"slack test: 견본 공고 읽기 실패 ({type(e).__name__})")
    if len(picks) < 3:
        print(f"slack test: 견본으로 쓸 공고를 다 찾지 못함 ({sorted(picks)})")
        slk.send_text("🧪 seoul-notice-bot 슬랙 시험: 견본 공고를 다 찾지 못했습니다(연결만 확인됨)")
        return 1

    plan = [("normal", "일반", today + dt.timedelta(days=10)),
            ("soon", "마감 임박 D-1", today + dt.timedelta(days=1)),
            ("area", "면적 확인 필요", today + dt.timedelta(days=10))]
    samples = [(label, slack_item(_with_deadline(picks[k], d), today, fetch_pdf=False), picks[k].get("board_id"))
               for k, label, d in plan]
    # 4) 마이홈 API 공고(실제 값 그대로, 면적 없음 → 📐) — 키가 있을 때만
    if os.environ.get("MYHOME_API_KEY", "").strip():
        try:
            mh = [x for x in MH.fetch_notices(today) if S.mine(x["title"])]
            if mh:
                x = mh[0]
                n = {"title": x["title"], "name": x["title"][:40], "deadline": x["deadline"],
                     "days_left": x["days_left"], "dday": f"D-{x['days_left']}" if x["days_left"] else "D-DAY",
                     "types": x["types"], "types_complete": True, "url": x["url"], "apply_url": x["url"], "pdf": None}
                samples.append(("마이홈 API", slack_item(n, today, fetch_pdf=False), f"myhome:{x['id']}"))
            else:
                print("slack test: 마이홈 견본으로 쓸 범위 안 모집공고 없음")
        except Exception as e:
            print(f"slack test: 마이홈 견본 읽기 실패 ({MH.redact(str(e))[:60]})")
    all_ok = True
    total = len(samples)
    for i, (label, c, bid) in enumerate(samples, 1):
        c["top"] = f"[견본 {i}/{total}] " + c["top"]
        c["note"] += (" · 🧪 시험(실제 값, 상태 파일 변경 없음)" if label == "마이홈 API"
                      else " · 🧪 시험(마감일은 견본용 가상값, 상태 파일 변경 없음)")
        ok = slk.send_notice(c)
        all_ok = all_ok and ok
        print(f"slack test: 견본 {i}/{total} {label} — {'ok' if ok else 'fail'} "
              f"(board_id {bid}, 표 {len(c['rows'] or [])}행, 형식 {slk.table_mode or 'text'})")
    print(f"slack test: {'ok' if all_ok else 'fail'} · 표 형식 {slk.table_mode or '없음'}")
    return 0 if all_ok else 1


PREVIEW_CARDS: list[tuple[str, dict]] = []      # 미리보기에서 만든 카드 (출처, 카드) — 시험 발송용


def elyes_preview(days: int = 4) -> int:
    """엘리스 최근 글을 '처음 보는 글'로 치고 카드만 로그에 찍는다. 슬랙·상태 파일은 건드리지 않는다.
    (워크플로 수동 실행 elyes_preview=1 — 실행 환경에서 글자 인식이 되는지 확인용)"""
    now = dt.datetime.now(KST).replace(tzinfo=None)
    at = os.environ.get("ELYES_PREVIEW_AT", "").strip()       # 예: 2026-11-21T09:00 — 그 시각에 돌았다고 치고 본다
    if at:
        now = dt.datetime.fromisoformat(at)
    since = (now.date() - dt.timedelta(days=days)).strftime("%Y.%m.%d")
    rows = [x for x in S.fetch_elyes(S.elyes_regions({})) if x["date"] >= since]
    print(f"엘리스 미리보기 · 기준 {now:%Y-%m-%d %H:%M} KST · {since} 이후 글 {len(rows)}건 · OCR {'가능' if OCR.available() else '불가'}")
    for x in rows:
        if not x["mine"]:
            print(f"\n[제외: 조건 밖·모집 아님] {x['title']}")
            continue
        n = {"board_id": f"elyes:{x['id']}", "source": "elyes", "title": f"롯데 엘리스 — {x['title']}",
             "name": x["title"][:40], "raw_title": x["title"], "url": x["url"], "apply_url": x.get("apply_url", ""),
             "pdf": None, "images": x["images"], "posted": x["date"]}
        e = elyes_enrich(n, now)
        if e is None:
            print(f"\n[보내지 않음: 마감 지남] {x['title']}")
            continue
        c = slack_item(e, now.date())
        if "apply_label" in c:                     # 미리보기는 지정 시각(ELYES_PREVIEW_AT) 기준으로 버튼 글자를 다시 쓴다(검수 1/2)
            c["apply_label"] = _ely_apply_label(e.get("ely_sched") or {}, now.date(), now)
        if c["skip"]:
            print(f"\n[보내지 않음: 모든 타입 전용 {MIN_AREA:g}㎡ 미만] {x['title']}")
            continue
        PREVIEW_CARDS.append(("엘리스", c))
        print(f"\n[보냄] {x['title']}\n  " + "\n  ".join(c["flags"] + [c["top"]]))
        if c["rows"]:
            for r in [c["head"]] + c["rows"]:
                print("  | " + " | ".join(r) + " |")
        else:
            print("  " + c["fallback_text"])
        print("  👤 자격\n" + "\n".join("    │ " + x for x in ELIG.box_lines(c["elig_items"]) or ["공고문 확인"])
              + f"\n  {c['note']}\n  [공고 보기] {c['notice_url']}")
    _preview_others(dt.datetime.now(KST).replace(tzinfo=None))   # 다른 출처는 지금 기준
    if os.environ.get("PREVIEW_SEND") == "1":
        return preview_send(now)
    return 0


def button_test() -> int:
    """[변경 2026-12-18] 수동 실행 slack_test=1 + page_only=1: [한 페이지로 보기] 버튼이 붙은 요약 메시지 1건만
    '🧪 시험'으로 보낸다. 공고별 메시지·카톡·상태 파일·한 페이지 HTML은 건드리지 않는다(이미 배포된 페이지로 연결)."""
    slk = SL.from_env()
    if not slk:
        print("버튼 시험: SLACK_WEBHOOK_URL 없음 — 보내지 않음")
        return 1
    now = dt.datetime.now(KST).replace(tzinfo=None)
    head = f"🧪 시험 · {now:%-m/%-d} 한 페이지 버튼 확인"
    foot = "실제 알림 아님 · 상태 파일 변경 없음 · 다음 정기 실행부터 요약 메시지에 이 버튼이 붙어요"
    url = f"{OP.pages_base()}/?v={now:%Y%m%d%H%M}"
    ok = slk.send_payload(OP.button_payload(head, foot, url))
    print(f"버튼 시험: 메시지 {1 if ok else 0}건 성공 / {0 if ok else 1}건 실패 → {url}")
    return 0 if ok else 1


def preview_send(now: dt.datetime) -> int:
    """미리보기 카드 몇 개를 슬랙에 '🧪 시험'으로 보낸다(카드 형식 확인용). 상태 파일은 건드리지 않는다.
    고르는 것: 엘리스 2건 + 자격 줄이 긴 청년안심주택 1건 + 자격을 읽은 SH 1건."""
    slk = Slack.from_env()
    if not slk:
        print("시험 발송: SLACK_WEBHOOK_URL 없음 — 보내지 않음")
        return 1
    ok_elig = lambda c: bool(c.get("elig_items"))
    pick = [c for src, c in PREVIEW_CARDS if src == "엘리스"][:2]
    soco = [c for src, c in PREVIEW_CARDS if src == "청년안심주택" and ok_elig(c)]
    pick += sorted(soco, key=lambda c: -len(c["elig_items"]))[:1]
    pick += [c for src, c in PREVIEW_CARDS if src == "SH" and ok_elig(c)][:1]
    head = (f"🧪 *시험 발송* — 카드 형식 확인용, 실제 알림 아님 · 상태 파일 변경 없음 · {len(pick)}건\n"
            f"엘리스 카드는 {now:%m/%d %H:%M} 에 돌았다고 친 재현이라 마감·D-day 가 그 시각 기준입니다.")
    sent = failed = 0
    for i, c in enumerate([None] + pick):
        good = slk.send_text(head) if c is None else slk.send_notice({**c, "top": "🧪 시험 · " + c["top"]})
        sent, failed = sent + bool(good), failed + (not good)
    print(f"시험 발송: 메시지 {sent}건 성공 / {failed}건 실패 / 표 형식 {slk.table_mode or '없음'}")
    return 1 if failed else 0


def _print_card(label: str, c: dict) -> None:
    PREVIEW_CARDS.append((label, c))
    print(f"\n[{label}]\n  " + "\n  ".join(c["flags"] + [c["top"]]))
    if c["rows"]:
        head = c.get("head") or ["타입", "전용㎡", "대상", "보증금 비율", "보증금(만원)", "월세(만원)"]
        for r in [head] + c["rows"][:6]:
            print("  | " + " | ".join(str(x) for x in r) + " |")
    else:
        print("  " + c["fallback_text"])
    print("  👤 자격\n" + "\n".join("    │ " + x for x in ELIG.box_lines(c["elig_items"]) or ["공고문 확인"])
          + f"\n  {c['note']}\n  [공고 보기] {c['notice_url']}")


def _preview_others(now: dt.datetime) -> None:
    """미리보기 2부: 다른 출처 카드(자격 줄 확인용). 청년안심주택=접수 중 목록, 마이홈·SH=지금 목록의 조건 맞는 글."""
    today = now.date()
    print("\n\n===== 청년안심주택 (접수 중 공고) =====")
    for r in load_state().get("tracking", []):
        _print_card("청년안심주택", slack_item(r, today))
    if os.environ.get("MYHOME_API_KEY", "").strip():
        print("\n\n===== 마이홈 (범위 안 공고) =====")
        try:
            for x in [x for x in MH.fetch_notices(today, log=lambda *_: None) if S.mine(x["title"])][:6]:
                n = {"source": "myhome", "title": f"마이홈 — {x['title']}", "name": x["title"][:40],
                     "deadline": x["deadline"] or "", "days_left": x["days_left"], "types": x["types"],
                     "types_complete": True, "url": x["url"], "apply_url": x["url"], "pdf": None}
                _print_card("마이홈", slack_item(n, today))
        except Exception as e:
            print(f"마이홈 미리보기 실패: {MH.redact(str(e))[:60]}")
    print("\n\n===== SH (지금 목록의 조건 맞는 글) =====")
    try:
        for x in [x for x in S.fetch_sh(1) if x["mine"]][:3]:
            n = {"source": "sh", "title": f"SH — {x['title']}", "name": x["title"][:40], "deadline": "",
                 "url": x["url"], "pdf": None, "types": []}
            _print_card("SH", slack_item(n, today))
    except Exception as e:
        print(f"SH 미리보기 실패: {type(e).__name__}")


def main() -> int:
    if os.environ.get("TEST_SEND"):
        return test_send(os.environ["TEST_SEND"])
    if os.environ.get("ELYES_PREVIEW") == "1":
        return elyes_preview()
    if os.environ.get("SLACK_TEST") == "1" and os.environ.get("PAGE_ONLY") == "1":
        return button_test()                 # [변경 2026-12-18] slack_test=1 + page_only=1: 버튼 요약 1건만 시험 발송
    if os.environ.get("SLACK_TEST") == "1":
        if os.environ.get("DRY_RUN") == "1":
            print("slack test: dry_run=1 이라 보내지 않음")
            return 0
        return slack_test()

    today = dt.datetime.now(KST).date()
    state = load_state()
    news, errors, open_now = collect(state, today)
    urgent_open = refresh_tracking(state, open_now, today)

    rest_key = os.environ.get("KAKAO_REST_KEY", "")
    refresh = os.environ.get("KAKAO_REFRESH_TOKEN", "")
    secret  = os.environ.get("KAKAO_CLIENT_SECRET", "")
    # 카톡 스위치: KAKAO_ENABLED=0 이면 카톡 발송·토큰 갱신을 하지 않는다(코드는 그대로 둠).
    # 되살리려면 워크플로의 KAKAO_ENABLED 를 "1" 로 바꾼다.
    kakao_on = os.environ.get("KAKAO_ENABLED", "1") == "1" and bool(rest_key and refresh)
    slk = SL.from_env()
    dry = os.environ.get("DRY_RUN") == "1" or not (kakao_on or slk)

    kk = None
    if not dry and kakao_on:
        kk = Kakao(rest_key, refresh, secret)
        kk.refresh()
    # 슬랙: 카톡과 같은 내용(신규는 전부). 드라이런이면 보내지 않는다.
    if dry:
        slk = None
    if os.environ.get("PAGE_ONLY") == "1" and ONEPAGE:
        # [변경 2026-12-18 3차] 한 페이지만 새로 만들기: 수집·카드 만들기는 평소와 같고, 슬랙 대신 가짜 발송기(아무것도 안 보냄).
        # 워크플로가 DRY_RUN=1 도 함께 켜서 상태 저장·사본 보관·실패 기록은 하지 않는다
        slk = SL.NullSlack()
        print("page_only: 슬랙 발송 없음 · 한 페이지만 만듦")
    print(f"channels: kakao={'on' if kk else 'off'} slack={'on' if slk else 'off'}")
    if not kk and not slk and os.environ.get("DRY_RUN") != "1":
        print("⚠ 보낼 채널이 없습니다(카톡 꺼짐 + SLACK_WEBHOOK_URL 없음) — 상태 저장 없이 종료")
        return 1

    stamp = today.strftime("%-m/%-d")

    # 1) 헤더 — 신규 목록과 마감임박 목록을 링크까지 같이 적는다. (카톡)
    #    카드 이미지가 안 뜨거나 CARD_LIMIT 에 밀려도 최소한 링크는 남게.
    blocks: list[tuple[str, str]] = []   # (본문, 링크)
    if news or urgent_open:
        summary = (f"{stamp} 서울 임대주택\n"
                   f"신규 {len(news)}건 · 마감임박 {len(urgent_open)}건")
    else:
        summary = (f"{stamp} 확인 완료\n신규·마감임박 없음\n"
                   f"청년안심 {state['soco_last_board_id']} · 뉴포레 {state['hillstate_count']}건")
    if errors:
        summary += f"\n⚠ 확인 실패 {len(errors)}건"
    blocks.append((summary, "https://soco.seoul.go.kr/youth/main/main.do"))

    for r in urgent_open[:5]:
        blocks.append((f"⚠ 마감임박 {r['dday']} · {r['name']}\n"
                       f"마감 {r['deadline']}\n{r.get('addr','')}\n{r['url']}", r["url"]))
    shown = {str(r.get("board_id") or r.get("url")) for r in urgent_open[:5]}
    for n in news[:5]:
        if str(n.get("board_id") or n.get("url")) in shown:
            continue                     # 마감임박으로 이미 위에 올린 건 두 번 쓰지 않는다
        nm = n.get("name") or clean_name(n["title"])
        blocks.append((f"🆕 {nm}\n마감 {n.get('deadline') or '공고문 확인'}\n"
                       f"{n.get('addr','')}\n{n['url']}", n["url"]))

    if kk:
        for body, link in blocks:
            print(body, "\n---")
            kk.send_text(body, link=link)

    # 2) 카드 (카톡) — 카톡이 꺼져 있으면 카드 이미지도 만들지 않는다
    sent = 0
    if kk:
        CARDS.mkdir(exist_ok=True)
        for n in news[:CARD_LIMIT]:
            d = card_data(n, today)
            fname = f"{today:%Y%m%d}-{slug(d['name'])}.png"
            path = CARDS / fname
            asyncio.run(render(d, str(path)))
            print("card:", fname)

            if REPO:
                img = CDN.format(repo=REPO, branch=BRANCH, name=fname)
                dep = next((t["deposit"] for t in d["types"] if t["deposit"] != "—"), "")
                desc = " · ".join(x for x in [
                    d["addr"], d["supply"], f"마감 {d['deadline']}",
                    f"보증금 {dep}만원" if dep else "", d["url"]] if x)
                items = [(t["name"][:6], f"{t['area'].replace('전용 ','')} {t['deposit']}")
                         for t in d["types"] if t["deposit"] != "—"]
                kk.send_feed(title=f"{d['name']} {d['dday']}", desc=desc,
                             image_url=img, link=n["url"],
                             button="공고 보기", items=items)
                sent += 1

    # 2-b) 슬랙 — 공고 1건 = 카드 1개. 마감임박을 먼저, 신규는 전부.
    slack_msgs = slack_failed = 0
    queued_keys: list[str] = []                  # 맥북 대기열에 넣은 마이홈 공고 키(저장 성공 때만 '오늘 처리함'으로 기록)
    sent_now: list[str] = []                     # 이번 실행에서 슬랙에 실제로 나간 공고 키
    done_today = set(state.get("sent_keys", {}).get("keys", [])) if state.get("sent_keys", {}).get("date") == str(today) else set()
    # 같은 날 여러 번 도는 정기 실행(GitHub 예약이 몇 시간씩 밀려 아침 실행을 앞당겨 추가함): 첫 실행 뒤에는 '없음' 줄을 보내지 않는다
    quiet = QUIET or (os.environ.get("GITHUB_EVENT_NAME") == "schedule" and state.get("checked") == str(today))
    queued: list[dict] = []                      # 맥북으로 넘기는 마이홈 공고
    if slk:
        cards: list[dict] = []
        seen: set[str] = set()
        by_key = {str(n.get("board_id") or n.get("url")): n for n in news}

        order: dict[int, tuple[int, int]] = {}       # 카드 → 마감 정렬 키

        keymap: dict[int, str] = {}
        nmap: dict[int, dict] = {}                   # [변경] 카드 → 공고 원본(한 페이지에 일정·주소를 옮길 때만 읽음, 값은 바꾸지 않음)

        def take(n: dict, kind: str) -> None:
            if MYHOME_ON_MAC and n.get("source") == "myhome":
                queued.append(myhome_queue_item(n, kind, today))
                queued_keys.append(str(n.get("board_id") or n.get("url")))
            else:
                try:
                    c = gated(n, today)
                    if n.get("preview"):               # 신청 시작 전 공고의 예고 카드: 머리에 표시하고 마감임박 정렬에서 뺀다
                        c["top"] = "⏳ 예고 · " + re.sub(r"^⚠️ D-\d+ · ", "", c["top"])   # 마감임박 머리말과 겹치지 않게
                        c["title"] = c["top"]
                        c["urgent"] = False
                        c["apply_url"] = ""            # 신청 시작 전이라 '신청하기' 버튼을 달지 않는다(보류 이유와 같음)
                except Exception as ex:               # 한 건이 터져도 나머지 카드는 보낸다(2026-11-30 점검)
                    print(f"slack: 카드 만들기 실패 {type(ex).__name__} — {str(n.get('title'))[:30]}")
                    errors.append(f"카드 만들기 실패({type(ex).__name__}): {str(n.get('name') or n.get('title'))[:20]}")
                    c = fallback_card(n)
                if SL.INLINE:
                    attach_detail(c, n, today)        # [변경 4차] 📅 일정 · 📍 위치
                order[id(c)] = deadline_key(n, today)
                keymap[id(c)] = str(n.get("board_id") or n.get("url"))
                nmap[id(c)] = n                       # [변경]
                cards.append(c)
        for r in urgent_open:
            key = str(r.get("board_id") or r.get("url"))
            if key in done_today:
                print(f"slack: 오늘 이미 보냄 — 건너뜀 {str(r.get('name'))[:20]}")
                seen.add(key)
                continue
            seen.add(key)
            if key in by_key:            # 신규이면서 마감임박이면 신규 쪽 자세한 값(평형·PDF)을 쓴다
                take({**r, **by_key[key]}, "urgent")
            else:
                take(r, "urgent")
        for n in news:
            key = str(n.get("board_id") or n.get("url"))
            if key in seen or key in done_today:
                continue
            seen.add(key)
            take(n, "new")
        if queued:
            print(f"slack: 마이홈 {len(queued)}건은 맥북 대기열로 — " + ", ".join(q["n"]["name"][:20] for q in queued))
        small = [c for c in cards if c["skip"]]
        cards = [c for c in cards if not c["skip"]]
        # 마감임박(마감 빠른 순) → 신규(기존 순서). 정렬은 안정 정렬이라 신규끼리 순서는 그대로
        cards.sort(key=lambda c: (0, *order.get(id(c), (999, 0))) if c["urgent"] else (1, 0, 0))
        print(f"slack: 전용 {MIN_AREA:g}㎡ 미만·신혼부부 전용으로 제외 {len(small)}건"
              + (" — " + ", ".join(c["top"][:30] for c in small) if small else ""))
        n_urgent = sum(1 for c in cards if c["urgent"])
        n_new = sum(1 for c in cards if not c["urgent"])
        if len(cards) > 1:
            header = f"🏠 신규 {n_new}건 · 마감임박 {n_urgent}건"
        elif not cards and errors:
            header = f"⚠ {stamp} 확인 일부 실패 · 확인된 곳에는 신규·마감임박 없음"
        elif not cards:
            header = f"✅ {stamp} 확인 완료 · 신규·마감임박 없음"
        else:
            header = ""
        if queued:                                 # '신규 없음'으로 오해하지 않게 마이홈 건수를 함께 적는다
            mh_line = f"🏠 마이홈 공고 {len(queued)}건은 맥북에서 공고문을 읽은 뒤 따로 보냄"
            if len(cards) > 1:
                header = f"{header} · {mh_line}"
            elif not cards and errors:
                header = f"⚠ {stamp} 확인 일부 실패 · {mh_line}"
            else:
                header = f"{stamp} {mh_line}"
        footer = f"⚠ 확인 실패 {len(errors)}건: " + ", ".join(e[:40] for e in errors) if errors else ""
        if quiet and not cards and not queued:
            header = footer = ""                   # 추가 실행은 새 공고가 있을 때만 보낸다
            print("slack: 추가 실행 — 새 공고 없음, 보내지 않음")
        summary = "\n".join(x for x in (f"*{header}*" if header else "", footer) if x)   # 예전 요약 메시지 글 그대로
        page_url = ""
        store: dict | None = None
        now_kst = dt.datetime.now(KST).replace(tzinfo=None)
        if ONEPAGE or SL.INLINE:
            # [변경 2026-12-18 3차] 슬랙 발송 방식은 예전 그대로. 바뀌는 것은 두 가지뿐:
            #   1) 한 페이지 저장소(state["page_items"])를 이번 카드로 갱신 — 공고당 최신 상태 1개(D-3→D-DAY 반복 알림도 한 줄로 합침)
            #      아직 카드로 본 적 없는 추적 중·보류 공고는 가벼운 항목(표만 읽음)으로 채움 — 첫 배포 날에도 목록이 빈칸 없이 나오게
            #   2) 요약 메시지에 [한 페이지로 보기] 버튼을 붙인다. 공고별 메시지·마감임박 알림은 손대지 않는다
            # 페이지 만들기가 어떤 이유로 실패해도 슬랙은 예전 요약 그대로 나간다(try 밖에서 발송)
            # [변경 4차] 같은 저장소를 슬랙 요약 목록(SLACK_INLINE)에도 쓴다. 페이지 파일은 SLACK_ONEPAGE=1 일 때만 쓴다
            try:
                store = state.setdefault("page_items", {})
                for c in cards:
                    n = nmap.get(id(c), {})
                    try:
                        OP.upsert(store, OP.entry(c, n, today, apply_url=c.get("apply_url") or _apply_url(n), now=now_kst))
                    except Exception as ex:               # 한 건이 터져도 페이지와 슬랙은 계속
                        errors.append(f"한 페이지 항목 실패({type(ex).__name__}): {str(n.get('name') or n.get('title'))[:20]}")
                small_keys = {OP.page_key(nmap.get(id(c), {})) for c in small}   # 30㎡ 미만·신혼부부 전용으로 뺀 공고는 페이지에도 넣지 않는다
                for k in small_keys:
                    store.pop(k, None)
                for row in (state.get("tracking") or []) + (state.get("apply_hold") or []) + [q["n"] for q in queued]:
                    key = OP.page_key(row)
                    if key in small_keys:
                        continue
                    old = store.get(key)
                    if old and (old.get("types") or old.get("tried") == str(today)):
                        OP.touch(old, OP.entry({}, row, today, apply_url=_apply_url(row), check="pending", now=now_kst))
                        continue
                    try:                                  # 표가 없을 때만 공고문을 한 번 읽는다(하루 한 번)
                        lc = slack_item(row, today, fetch_pdf=OP.src_of(row) != "myhome")
                    except Exception:
                        lc = {}
                    if lc.get("skip"):                    # 슬랙과 같은 기준(전용 MIN_AREA㎡ 미만만 있는 공고)으로 뺀다
                        store.pop(key, None)
                        continue
                    it = OP.entry(lc, row, today, apply_url=_apply_url(row),
                                  check="mac" if OP.src_of(row) == "myhome" else "pending", now=now_kst)
                    it["tried"] = str(today)
                    OP.upsert(store, it)
                OP.prune(store, now_kst)
                if ONEPAGE:
                    page_url = OP.publish(list(store.values()), now_kst)
                    print(f"slack: 한 페이지 {len(store)}건 → {page_url}")
                else:
                    print(f"slack: 요약 목록 저장소 {len(store)}건")
            except Exception as ex:
                page_url = ""
                store = None
                print(f"⚠ 공고 목록 만들기 실패({type(ex).__name__}: {str(ex)[:80]}) — 슬랙은 예전 요약 그대로 보냄")
        if header or footer or (SL.INLINE and cards):   # 요약은 따로 한 메시지, 공고는 1건 = 메시지 1개
            send_payload = getattr(slk, "send_payload", None)
            ok = False
            if SL.INLINE and store is not None and send_payload:
                # [변경 4차] 슬랙 안에서 다 보는 요약 목록(1 마감 임박 · 2 지금 신청 가능 · 3 예고 + 줄마다 [신청하기])
                try:
                    notes = [re.sub(r"^🏠 ", "이번 알림 ", header)] if header else []
                    notes += [footer] if footer else []
                    for pl in OP.list_payloads(list(store.values()), now_kst, notes, has_details=bool(cards)):
                        if send_payload(pl):
                            ok = True
                            slack_msgs += 1
                        else:
                            if ok:                 # 앞 메시지는 나갔고 이어지는 것만 실패
                                slack_failed += 1
                            break
                    if ok:
                        header = footer = summary = ""   # 아래 예전 글 요약은 보내지 않는다
                except Exception as ex:
                    print(f"⚠ 요약 목록 메시지 실패({type(ex).__name__}) — 예전 요약 글로 보냄")
            elif ONEPAGE and page_url and send_payload and summary:
                try:
                    ok = send_payload(OP.button_payload(header, footer, page_url))  # [변경 3차] 예전 요약 + 버튼
                except Exception as ex:
                    print(f"⚠ 버튼 메시지 실패({type(ex).__name__}) — 예전 요약 글로 다시 보냄")
            if ok and not summary:                 # [변경 4차] 요약 목록이 나감(메시지 수는 위에서 셈)
                pass
            elif not ok and not summary:           # 예전에도 요약이 없던 경우(공고 1건) — 목록이 실패하면 공고 메시지만
                pass
            else:
                if not ok:                         # 버튼·목록 메시지가 실패하거나 페이지가 없으면 예전 글 그대로 다시 시도
                    ok = slk.send_text(summary)
                if ok:
                    slack_msgs += 1
                else:
                    slack_failed += 1
        cards_to_send = cards                      # 공고별 메시지(신규·예고·마감임박 D-3~D-DAY)는 예전 그대로 전부. 되돌리기 SLACK_ONEPAGE=0
        for c in cards_to_send:
            if slk.send_notice(c):
                slack_msgs += 1
                if id(c) in keymap:
                    sent_now.append(keymap[id(c)])
                if isinstance(slk, SL.SlackBot) and c.get("files"):
                    slk.upload_thread(c["files"])         # 봇 토큰 모드: 카드 스레드에 공고문 파일
            else:
                slack_failed += 1
        print(f"slack: 공고 {len(cards)}건 / 메시지 {slack_msgs}건 성공 / {slack_failed}건 실패"
              f" / 표 형식 {slk.table_mode or '없음'}")
        if slack_failed and not kk:
            # 슬랙이 유일한 채널인데 실패하면 상태를 저장하지 않는다 → 다음 실행에서 다시 보낸다
            print("⚠ 슬랙 전송 실패 — 공고 상태는 저장하지 않고 종료(다음 실행에서 재발송). 이미 나간 카드는 오늘 중복 발송하지 않도록 기록만 남김")
            if sent_now and os.environ.get("DRY_RUN") != "1":
                disk = load_state()
                disk["sent_keys"] = {"date": str(today), "keys": sorted(done_today | set(sent_now))}
                save_state(disk)
            return 1

    # 3) 상태 저장
    # 마감돼서 건너뛴 공고도 '본 것'이므로 최댓값으로 올린다 (매일 재평가 방지)
    seen_max = state.pop("_soco_max_seen", 0)
    if seen_max and not any("청년안심주택 수집 실패" in e for e in errors):
        state["soco_last_board_id"] = max(seen_max, state["soco_last_board_id"])
    if "_hillstate_count_new" in state:
        state["hillstate_count"] = state.pop("_hillstate_count_new")
    if "_hillstate_seen_new" in state:
        state["hillstate_seen"] = state.pop("_hillstate_seen_new")
    for k in [k for k in state if k.startswith("_new_")]:
        state[k[len("_new_"):]] = state.pop(k)
    for sl, v in state.pop("_space_new", {}).items():
        state["spacereits"][sl] = v
    state["myhome_queue"] = myhome_queue_merge(state.get("myhome_queue", []), queued, today)
    state["checked"] = str(today)
    state["sent_keys"] = {"date": str(today), "keys": sorted(done_today | set(sent_now) | set(queued_keys))}
    if os.environ.get("DRY_RUN") == "1":
        print("dry_run: 상태 파일 저장 안 함")
    else:
        save_state(state)

    # 4) 리프레시 토큰 회전
    if kk and kk.new_refresh_token:
        ok = update_github_secret(kk.new_refresh_token)
        msg = ("카카오 리프레시 토큰이 갱신되었습니다." if ok else
               "⚠ 카카오 리프레시 토큰이 새로 발급되었으나 자동 저장에 실패했습니다.\n"
               "GitHub Secrets 의 KAKAO_REFRESH_TOKEN 을 직접 갱신해주세요.")
        print(msg)
        if not ok and kk:
            kk.send_text(msg)

    for e in errors:
        print("ERROR:", e, file=sys.stderr)
    print(f"\n신규 {len(news)}건 / 카톡 카드 {sent}건 / 슬랙 메시지 {slack_msgs}건(실패 {slack_failed}) / dry_run={dry}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
