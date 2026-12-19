"""[변경 2026-12-18 4차] 슬랙 안에서 다 보기 — 요약 목록 메시지와 공고별 일정·위치·버튼 하나."""
import datetime as dt, json, os, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import onepage as OP
import slack as SL

NOW = dt.datetime(2026, 12, 18, 20, 25)


def item(name, start, end, apply="https://apply.example/x", **kw):
    it = {"key": name, "slug": name, "src": "soco", "src_label": "청년안심주택", "name": name,
          "start": start, "start_t": bool(start and len(start) > 10 and start[11:] != "00:00"),
          "end": end, "end_t": bool(end and len(end) > 10), "supply": "", "deposit": "1,000", "rent": "62.5",
          "apply_url": apply, "notice_url": "https://soco.example/n", "check": "ok"}
    it.update(kw)
    return it


def texts(blocks):
    return [b["text"]["text"] for b in blocks if b.get("type") == "section"]


def test_list_sections_buttons():
    items = [item("열린단지", "2026-12-18T00:00", "2026-12-20T18:00"),
             item("예고단지", "2026-12-21T09:00", "2026-12-23T17:00", start_t=True),
             item("오늘마감", "2026-12-17T00:00", "2026-12-18T23:00"),
             item("지난공고", "2026-12-01T00:00", "2026-12-10T18:00")]
    pls = OP.list_payloads(items, NOW, ["이번 알림 신규 1건"], has_details=True)
    assert len(pls) == 1
    b = pls[0]["blocks"]
    assert b[0]["type"] == "header" and "마감 임박 1 · 지금 신청 가능 1 · 예고 1" in b[0]["text"]["text"]
    t = texts(b)
    assert "*1 마감 임박*  1건" in t and "*2 지금 신청 가능*  1건" in t      # [5차] 정렬 설명 없음
    assert not any("지난공고" in x for x in t)                     # 마감된 공고는 뺀다
    rows = {x["text"]["text"].split("*")[1]: x for x in b if x.get("type") == "section" and x["text"]["text"].startswith("`")}
    assert rows["열린단지"]["accessory"]["text"]["text"] == "신청하기"
    assert rows["열린단지"]["accessory"]["url"] == "https://apply.example/x"
    assert "accessory" not in rows["예고단지"]                      # 예고는 버튼 없이
    assert "⏰ 신청 12/21 09:00부터" in rows["예고단지"]["text"]["text"]
    assert "`D-DAY`" in rows["오늘마감"]["text"]["text"]
    assert b[-1]["type"] == "section" and not any(x["type"] == "context" for x in b)   # [5차] 맺음 줄 없음
    assert "*" not in rows["열린단지"]["text"]["text"].split("\n")[1]                  # '~*12/20 18:00*' 별표 없음
    # 밖으로 나가는 링크는 공식 신청 페이지뿐(한 페이지 주소 없음)
    assert "github.io" not in json.dumps(pls, ensure_ascii=False)


def test_list_no_apply_url_uses_notice_page():
    pls = OP.list_payloads([item("링크없음", "2026-12-18T00:00", "2026-12-24", apply="")], NOW)
    acc = [x for x in pls[0]["blocks"] if x.get("accessory")][0]["accessory"]
    assert (acc["text"]["text"], acc["url"]) == ("공고 보기", "https://soco.example/n") and "style" not in acc


def test_list_empty_and_split():
    pls = OP.list_payloads([], NOW)
    assert "열린 공고 없음" in pls[0]["text"] and len(pls) == 1
    many = [item(f"단지{i:02d}", "2026-12-18T00:00", f"2026-12-{25 + i % 5}") for i in range(70)]
    pls = OP.list_payloads(many, NOW)
    assert len(pls) == 2 and all(len(p["blocks"]) <= 50 for p in pls)
    names = [x["text"]["text"] for p in pls for x in p["blocks"] if x.get("type") == "section" and x["text"]["text"].startswith("`")]
    assert len(names) == 70


def test_notice_detail_lines_and_one_button():
    import bot
    n = {"source": "soco", "board_id": 6941, "name": "미아 헤리츠타워", "title": "미아 헤리츠타워",
         "url": "https://soco.example/view?boardId=6941", "apply_start": "2026-12-21 09:00", "deadline": "2026-12-23 17:00",
         "addr": "서울특별시 성북구 월계로 38", "station": "4호선 미아사거리역 2번 출구", "body": ""}
    c = {"top": "예고 · 미아 헤리츠타워", "flags": [], "rows": None, "fallback_text": "임대조건: 공고문 확인",
         "note": "단위: 만원", "notice_url": n["url"], "apply_url": "", "elig_items": [],
         "files": [{"url": "https://github.com/x/y.pdf", "kind": "pdf"}]}
    bot.attach_detail(c, n, NOW.date(), now=NOW)
    assert c["sched_lines"][0] == "신청 12/21(월) 09:00 ~ 12/23(수) 17:00"
    assert c["loc"] == "서울특별시 성북구 월계로 38 · 4호선 미아사거리역 2번 출구"
    blocks = SL.notice_blocks(c, "text", "box")
    s = json.dumps(blocks, ensure_ascii=False)
    assert "*📅 일정*" in s and "*📍 위치*" in s
    btns = [e for b in blocks if b.get("type") == "actions" for e in b["elements"]]
    assert [(e["text"]["text"], e["url"]) for e in btns] == [("공고문 보기(신청 12/21 09:00부터)", n["url"])]
    c2 = {**c, "apply_url": "https://apply.example/a", "start_hint": ""}   # 신청 중이면 [신청하기] 하나만
    btns = [e for b in SL.notice_blocks(c2, "text", "box") if b.get("type") == "actions" for e in b["elements"]]
    assert [(e["text"]["text"], e["url"], e.get("style")) for e in btns] == [("신청하기", "https://apply.example/a", "primary")]


def test_main_sends_list_payload(tmp_path, monkeypatch):
    """정기 실행 흐름: 요약은 목록 메시지 1건(send_payload), 예전 글 요약(send_text)은 나가지 않는다."""
    import bot
    from unittest import mock
    sent = {"payload": [], "text": [], "notice": []}

    class Fake:
        table_mode = "x"
        def send_text(self, t): sent["text"].append(t); return True
        def send_payload(self, p): sent["payload"].append(p); return True
        def send_notice(self, c): sent["notice"].append(c); return True

    news = [{"board_id": i, "name": f"공고{i}", "title": f"공고{i}", "url": f"https://soco.example/{i}",
             "deadline": "2099-01-01", "source": "soco"} for i in (1, 2)]
    card = lambda n, t: {"top": n["name"], "flags": [], "rows": None, "urgent": False, "skip": False, "files": [],
                         "notice_url": n["url"], "apply_url": "", "fallback_text": "x", "note": "n", "elig_items": []}
    (tmp_path / "s.json").write_text(json.dumps(bot.DEFAULT_STATE), encoding="utf-8")
    with mock.patch.object(bot, "STATE", tmp_path / "s.json"), mock.patch.object(bot, "collect", lambda st, t: (news, [], [])), \
         mock.patch.object(bot, "refresh_tracking", lambda st, o, t: []), mock.patch.object(bot, "gated", card), \
         mock.patch.object(bot.SL, "from_env", lambda: Fake()), mock.patch.object(bot, "QUIET", False), \
         mock.patch.object(bot.OP, "publish", mock.Mock(side_effect=AssertionError("페이지를 쓰면 안 됨"))), \
         mock.patch.dict(os.environ, {"KAKAO_ENABLED": "0", "DRY_RUN": "", "GITHUB_EVENT_NAME": "", "RUN_KIND": ""}):
        assert bot.main() == 0
    assert len(sent["payload"]) == 1 and sent["text"] == [] and len(sent["notice"]) == 2
    s = json.dumps(sent["payload"][0], ensure_ascii=False)
    assert "공고1" in s and "공고2" in s
    assert all(c.get("sched_lines") for c in sent["notice"])


def test_clean_notice_core_only():
    """[5차] 실제 슬랙 화면에서 본 군더더기가 빠지는지: 점검 줄·확인 필요 표시·단위/일정 반복 줄·'공고문 확인' 빈 줄·제목 꼬리."""
    c = {"top": "⚠️ D-1 · [어바니엘 천호] 공실세대 모집공고 (접수기간: 12/18~12/20) · 마감 12/20(일) 18:00",
         "flags": ["📐 면적 확인 필요", "⌛ 오늘 18:00 마감 시각이 지났을 수 있음", "🎨 예술인 대상 공급·자격 언급 있음 — 공고문 확인"],
         "rows": None, "fallback_text": "임대조건: 공고문 확인", "note": "단위: 만원 · 신청 12/18 · ✅",
         "notice_url": "https://soco.example/n", "apply_url": "https://apply.example/a", "elig_items": [],
         "gate": ["링크 — 봇 실행 서버에서 접속 안 됨"], "files": [{"url": "https://github.com/x.pdf", "kind": "pdf"}],
         "sched_lines": ["신청 12/18(금) 18:00 ~ 12/20(일) 18:00", "발표·계약 공고문 확인"], "loc": "서울특별시 강동구"}
    b = SL.notice_blocks(c, "text", "box")
    s = json.dumps(b, ensure_ascii=False)
    for junk in ("면적 확인 필요", "마감 시각이 지났을 수", "자동 점검", "단위: 만원", "임대조건: 공고문 확인",
                 "발표·계약 공고문 확인", "모집공고", "접수기간", "공고문 사본", "github.com"):
        assert junk not in s, junk
    assert b[0]["text"]["text"].startswith("*⚠️ D-1 · 어바니엘 천호 공실세대 · 마감 12/20(일) 18:00*")
    assert "🎨 예술인" in b[0]["text"]["text"]                                   # 신청 판단에 쓰는 표시는 남김
    assert [x["type"] for x in b] == ["section", "section", "actions"]   # 맨 위 · 위치 · 버튼 (신청 기간만 있는 일정은 맨 위 줄과 같아서 뺌)
    assert "📅 일정" not in s
    c2 = dict(c, sched_lines=["신청 12/18(금) 18:00 ~ 12/20(일) 18:00", "발표 12/21(월) 10:00"])
    b2 = SL.notice_blocks(c2, "text", "box")
    assert [x["type"] for x in b2] == ["section", "section", "section", "actions"]  # 발표가 있으면 일정 칸을 보여줌


def test_tidy_titles():
    assert SL.tidy("[어바니엘 충정로] 공실세대 모집공고 (공고일:'26.12.17)") == "어바니엘 충정로 공실세대"
    assert SL.tidy("2026 다자녀 전세임대 입주자 수시모집 공고") == "2026 다자녀 전세임대"
    assert SL.tidy("[서울지역본부] 일반 매입임대주택 예비입주자 모집공고") == "서울지역본부 일반 매입임대주택 예비입주자"
    assert SL.tidy("미아사거리역 미아 헤리츠타워") == "미아사거리역 미아 헤리츠타워"


def test_pre_row_no_repeat():
    """[5차] 예고 줄: 둘째 줄에 같은 시작 시각이 이미 있으면 '⏰ 신청 …부터' 줄을 붙이지 않는다."""
    now = dt.datetime(2026, 12, 19, 9, 0)
    same = OP.slack_row(item("같은날", "2026-12-21T10:00", "2026-12-21T18:00"), "pre", 2, now)
    assert "⏰" not in same["text"]["text"] and "12/21 10:00" in same["text"]["text"]
    diff = OP.slack_row(item("여러날", "2026-12-21T09:00", "2026-12-23T17:00"), "pre", 2, now)
    assert "⏰ 신청 12/21 09:00부터" in diff["text"]["text"]
