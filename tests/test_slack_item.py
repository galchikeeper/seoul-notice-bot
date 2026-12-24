"""슬랙 공고 메시지: 면적 기준(30㎡)과 '확인 실패' 처리.  실행: python -m unittest discover tests"""
import datetime as dt, pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import bot

TODAY = dt.date(2026, 11, 18)


def t(area, label="25형", kind="청년 일반", dep=6000, rent=57):
    return {"kind": kind, "label": label, "area": area, "prices": [{"ratio": "30%", "deposit": dep, "rent": rent}]}


def n(types, pdf="x.pdf", deadline="11/28"):
    return {"title": "[민간임대] 시험역 시험단지 추가모집공고", "name": "시험단지", "deadline": deadline,
            "url": "https://example.invalid/n", "pdf": pdf, "types": types}


class T(unittest.TestCase):
    def test_apply_period_shown(self):               # 마감만 있고 신청기간이 없던 문제(청량리역 퀸즈W 2026-11-27)
        m = {**n([t("41.40")], deadline="12/1(화) 23:00"), "apply_start": "11/30(월) 00:00"}
        c = bot.slack_item(m, dt.date(2026, 11, 27), fetch_pdf=False)
        self.assertIn("신청 11/30(월) 00:00 ~ 마감 12/1(화) 23:00", c["top"])
        self.assertTrue(any("신청 시작 전" in f for f in c["flags"]))
        c2 = bot.slack_item(n([t("41.40")]), dt.date(2026, 11, 27), fetch_pdf=False)   # 시작을 모르면 예전 표기
        self.assertIn("마감 11/28", c2["top"])
        self.assertNotIn("신청 ", c2["top"])

    def test_apply_start_parse(self):
        import sources as S, reader as R
        self.assertEqual(S._apply_start("‘26. 11. 30. (월) 00:00 ~ 12. 01. (화) 23:00"), "11/30(월) 00:00")
        self.assertEqual(S._apply_start("‘26. 09. 07. (월)"), "")
        self.assertEqual(R.apply_start_from_text("접수기간 2026.11.20.(금) 10:00 ~ 2026.11.22.(일) 18:00"), "11/20(금) 10:00")

    def test_drop_small_types(self):
        c = bot.slack_item(n([t("20.20"), t("43.61", "54형")]), TODAY, fetch_pdf=False)
        self.assertFalse(c["skip"])
        self.assertEqual([r[0] for r in c["rows"]], ["54형"])
        self.assertEqual(c["flags"], [])

    def test_all_small_skip(self):
        c = bot.slack_item(n([t("17.11"), t("29.99")]), TODAY, fetch_pdf=False)
        self.assertTrue(c["skip"])

    def test_unknown_area_flag(self):
        c = bot.slack_item(n([t(""), t("17.11")]), TODAY, fetch_pdf=False)
        self.assertFalse(c["skip"])
        self.assertEqual(c["flags"], ["📐 면적 확인 필요"])
        self.assertEqual(c["rows"][0][1], "확인 실패")

    def test_pdf_fail_not_filled(self):
        c = bot.slack_item(n([], pdf="x.pdf"), TODAY, fetch_pdf=False)
        self.assertIsNone(c["rows"])                         # '확인 실패'만 찬 표 대신 한 줄
        self.assertEqual(c["fallback_text"], "임대조건: 공고문 확인")
        self.assertIn("📐 면적 확인 필요", c["flags"])

    def test_urgent_top_line(self):
        c = bot.slack_item(n([t("43.61")], deadline="11/19(목) 18:00"), TODAY, fetch_pdf=False)
        self.assertEqual(c["top"], "⚠️ D-1 · 시험단지 · 마감 11/19(목) 18:00")


if __name__ == "__main__":
    unittest.main()


class Partial(unittest.TestCase):
    def test_partial_table_not_skipped(self):       # 20㎡ 표만 읽히고 다른 표는 실패 → 빼지 않고 확인 필요 표시
        x = n([t("20.20")]); x["types_complete"] = False
        c = bot.slack_item(x, TODAY, fetch_pdf=False)
        self.assertFalse(c["skip"])
        self.assertIn("📐 면적 확인 필요", c["flags"])
        self.assertIsNone(c["rows"])
        self.assertEqual(c["fallback_text"], "임대조건: 공고문 확인")


class Send(unittest.TestCase):
    def setUp(self):
        import slack
        self.slack = slack
        slack.time.sleep = lambda s: None
        self.calls = []

    def fake_requests(self, responses):
        calls = self.calls
        class R:
            def __init__(self, code, text="", headers=None):
                self.status_code, self.text, self.headers = code, text, headers or {}
        seq = iter(responses)
        def post(url, json=None, timeout=None):
            calls.append([b["type"] for b in json.get("blocks", [])][1:2])
            nx = next(seq)
            if isinstance(nx, Exception):
                raise nx
            return R(*nx)
        self.slack.requests.post = post

    def card(self):
        return {"top": "단지 · 마감 11/28", "flags": [], "rows": [["54형", "43.61", "청년", "30%", "10,790", "90"]],
                "caption": "c", "note": "n", "fallback_text": "f", "notice_url": "https://e.invalid", "apply_url": ""}

    def test_invalid_blocks_falls_back(self):
        self.fake_requests([(400, "invalid_blocks"), (200, "ok")])
        s = self.slack.Slack("https://hooks.invalid/x")
        self.assertTrue(s.send_notice(self.card()))
        self.assertEqual(self.calls, [["table"], ["data_table"]])   # [5차] 검색·확대 아이콘이 없는 일반 표를 먼저

    def test_429_waits_same_format(self):
        self.fake_requests([(429, "", {"Retry-After": "2"}), (200, "ok")])
        s = self.slack.Slack("https://hooks.invalid/x")
        self.assertTrue(s.send_notice(self.card()))
        self.assertEqual(self.calls, [["table"], ["table"]])

    def test_timeout_no_resend(self):
        self.fake_requests([TimeoutError("t")])
        s = self.slack.Slack("https://hooks.invalid/x")
        self.assertFalse(s.send_notice(self.card()))
        self.assertEqual(len(self.calls), 1)


class Hold(unittest.TestCase):
    """신청 시작 전 공고는 보류, 시작 뒤에는 발송 대상으로(2026-11-27)."""
    def _run(self, start, state):
        from unittest import mock
        import sources as S
        row = {"board_id": 7000, "source": "soco", "title": "[민간임대] 시험역 시험단지 추가모집공고", "deadline": "12/1(화) 23:00",
               "apply_start": start, "url": "u", "addr": "", "pdf": None}
        with mock.patch.object(S, "fetch_soco", return_value=[dict(row)]), \
             mock.patch.object(S, "fetch_hillstate", side_effect=Exception("x")), \
             mock.patch("extra_sources.fetch_applyhome", return_value=[]), mock.patch("extra_sources.fetch_gh", return_value=([], [])), \
             mock.patch.object(bot, "_not_started", side_effect=lambda s, t: s == "12/30(수) 00:00"):
            return bot.collect(state, dt.date(2026, 11, 27))

    def test_hold_then_release(self):
        st = {**bot.DEFAULT_STATE, "soco_last_board_id": 6999, "hillstate_seen": []}
        news, *_ = self._run("12/30(수) 00:00", st)
        self.assertFalse([n for n in news if n.get("board_id") == 7000])
        self.assertEqual([h["board_id"] for h in st["apply_hold"]], [7000])
        prev = [n for n in news if n.get("preview")]                    # 첫 실행: 예고 카드 1장(키 '<번호>:preview')
        self.assertEqual([n["board_id"] for n in prev], ["7000:preview"])
        st_b = {**bot.DEFAULT_STATE, "soco_last_board_id": 7000, "hillstate_seen": [], "apply_hold": list(st["apply_hold"])}
        news_b, *_ = self._run("12/30(수) 00:00", st_b)                  # 같은 공고를 다시 보는 실행: 예고 없음
        self.assertFalse([n for n in news_b if n.get("preview")])
        held = st["apply_hold"][0]
        held["apply_start"] = "11/27(금) 00:00"                  # 시작 시각이 지난 뒤 실행
        st2 = {**bot.DEFAULT_STATE, "soco_last_board_id": 7000, "hillstate_seen": [], "apply_hold": [held]}
        news2, *_ = self._run("11/27(금) 00:00", st2)
        self.assertEqual([n["board_id"] for n in news2 if n.get("board_id") == 7000], [7000])
        self.assertEqual(st2["apply_hold"], [])


class PreviewCard(unittest.TestCase):
    def test_top_and_button(self):                    # 검수 1/2: 예고 카드는 '신청하기' 버튼·마감임박 머리말이 없다
        import re
        top = "⚠️ D-1 · 시험단지 · 마감 12/1(화) 23:00"
        self.assertEqual("⏳ 예고 · " + re.sub(r"^⚠️ D-\d+ · ", "", top), "⏳ 예고 · 시험단지 · 마감 12/1(화) 23:00")


class Profile(unittest.TestCase):
    """사용자 조건(2026-12-13): 청년·무주택·예술인·소득 낮음. 신혼부부 자격은 없어 신혼 내용은 싣지 않는다."""

    def test_newlywed_only_notice_dropped(self):
        import sources as S
        for title in ["의왕월암 A-1, A-3블록 신혼희망타운 행복주택 입주자 모집공고",
                      "2026년 신혼부부 매입임대주택 입주자 모집공고",
                      "신생아 특례 전세임대 입주자 모집공고"]:
            self.assertFalse(S.mine(title), title)
            self.assertTrue(S.for_others(title), title)
        for title in ["2026년 마포구 신혼부부,청년(수요자맞춤형)주택 잔여세대 입주자 모집 공고",
                      "[경기북부] 2026년 3차 청년 매입임대주택 예비입주자 모집공고",
                      "2026 예술인 주택 입주자 모집공고",
                      "2026 하남시 장기전세 예비입주자 모집공고",
                      "고령자·청년 복합 공공임대 입주자 모집공고"]:
            self.assertTrue(S.mine(title), title)
        self.assertFalse(S.mine("고령자 전용 공공임대 입주자 모집공고"))

    def test_newlywed_rows_dropped(self):           # 청년안심주택 6718 꼴: 청년·신혼부부 특별/일반이 따로 있는 표
        types = [t("31.10", "31형", "청년 특별공급"), t("56.20", "56형", "신혼부부 특별공급"),
                 t("31.10", "31형", "청년 일반공급"), t("56.20", "56형", "신혼부부 일반공급"),
                 t("52.00", "52A", "청년 또는 신혼부부형 (예비신혼포 함)")]
        c = bot.slack_item(n(types), TODAY, fetch_pdf=False)
        self.assertFalse(c["skip"])
        self.assertEqual([(r[0], r[2]) for r in c["rows"]], [("31형", "청년 특별"), ("31형", "청년 일반"), ("52A", "청년")])
        self.assertFalse(any("신혼" in str(x) for r in c["rows"] for x in r))
        self.assertIn("내 조건 밖 2개 타입 제외", c["note"])
        self.assertNotIn("신혼", c["note"])
        self.assertTrue(any(f.startswith("🎯") for f in c["flags"]))      # 특별·일반이 함께 있으면 특별공급 안내

    def test_all_newlywed_rows_skip(self):
        c = bot.slack_item(n([t("56.20", "56형", "신혼부부 특별공급"), t("61.0", "61형", "신혼부부 일반공급")]),
                           TODAY, fetch_pdf=False)
        self.assertTrue(c["skip"])
        partial = {**n([t("56.20", "56형", "신혼부부 특별공급")]), "types_complete": False}   # 못 읽은 표가 있으면 보낸다
        self.assertFalse(bot.slack_item(partial, TODAY, fetch_pdf=False)["skip"])

    def test_artist_flag(self):
        c = bot.slack_item({**n([t("41.40")]), "title": "2026 예술인 주택 입주자 모집공고"}, TODAY, fetch_pdf=False)
        self.assertTrue(any(f.startswith("🎨") for f in c["flags"]))
        c2 = bot.slack_item({**n([t("41.40")]), "elig": [("예술인", "예술인 대상 언급 있음 — 공고문 확인")]},
                            TODAY, fetch_pdf=False)
        self.assertTrue(any(f.startswith("🎨") for f in c2["flags"]))
        self.assertFalse(any(f.startswith(("🎯", "🎨")) for f in bot.slack_item(n([t("41.40")]), TODAY, fetch_pdf=False)["flags"]))

    def test_elyes_newlywed_rows(self):
        base = {"board_id": "elyes:x", "source": "elyes", "title": "롯데 엘리스 — [x] 공실세대 모집공고", "name": "x",
                "raw_title": "[x] 공실세대 모집공고", "url": "https://example.invalid/e", "deadline": "11/28", "days_left": 5}
        rows = [{"type": "23B 청년", "deposit": 15_000_000, "rent": 400_000, "area": "31.0"},
                {"type": "59A 신혼", "deposit": 50_000_000, "rent": 700_000, "area": "59.0"}]
        c = bot.slack_item({**base, "ely_rows": rows}, TODAY)
        self.assertEqual([r[0] for r in c["rows"]], ["23B 청년"])
        self.assertTrue(bot.slack_item({**base, "ely_rows": rows[1:]}, TODAY)["skip"])


class QueueFilter(unittest.TestCase):
    def test_newlywed_removed_from_mac_queue(self):   # 배포 전에 들어간 신혼 전용 공고도 맥 대기열에서 빠진다
        today = dt.date(2026, 12, 13)
        mk = lambda title, k: {"key": k, "kind": "new", "queued": str(today), "n": {"raw_title": title, "title": title}}
        old = [mk("서울지역본부 26년 4차 신혼·신생아 매입임대 예비입주자 모집공고", "a"),
               mk("[경기북부] 2026년 3차 청년 매입임대주택 예비입주자 모집공고", "b")]
        self.assertEqual([q["key"] for q in bot.myhome_queue_merge(old, [], today)], ["b"])


class ProfileReview(unittest.TestCase):          # 검수 1/2 지적
    def test_complex_name_not_a_type(self):     # 단지명의 '신혼희망타운'으로 일반 행이 빠지면 안 된다
        self.assertFalse(bot.newlywed_only("일반공급 과천 S4 신혼희망타운 46A"))
        self.assertFalse(bot.newlywed_only("행복주택 위례 신혼희망타운 행복주택"))
        self.assertTrue(bot.newlywed_only("신혼부부 특별공급 56형"))
        c = bot.slack_item({**n([t("46.0", "과천 S4 신혼희망타운 46A", "일반공급")]),
                            "title": "과천 신혼희망타운 일반공급 입주자 모집공고"}, TODAY, fetch_pdf=False)
        self.assertFalse(c["skip"])

    def test_priority_phrase_kept(self):
        import sources as S
        for title in ["2026 국민임대 입주자 모집(신생아 가구 우선공급)", "영구임대 예비입주자 모집(신혼·다자녀 우선)",
                      "고령자·주거급여수급자 행복주택 입주자 모집공고"]:
            self.assertTrue(S.mine(title), title)

    def test_lowincome_newlywed_still_dropped(self):
        import sources as S
        self.assertFalse(S.mine("저소득 신혼부부 전세임대 입주자 모집공고"))
        self.assertTrue(S.for_others("2026 신혼부부 일반공급 매입임대 입주자 모집공고"))
        self.assertFalse(S.for_others("행복주택(신혼부부·일반) 입주자 모집공고"))

    def test_job_program_dropped(self):         # failures sh:315476(2026-12-24): SH 게시판의 일자리 사업 참여자 모집은 집 공고가 아님
        import sources as S
        self.assertFalse(S.mine("2027년 매력일자리(홈코디 주거상담가 인큐베이팅) 신규 참여자 모집공고"))
        self.assertTrue(S.mine("일자리연계형 지원주택 입주자 모집공고"))
        self.assertTrue(S.mine("2026년 3차 행복주택 입주자 모집공고(2026.12.23. 공고)"))

    def test_youth_in_parens_kept(self):        # 검수 2/2: 괄호 안의 '청년 포함'도 사용자 대상
        import sources as S
        self.assertTrue(S.mine("신혼·신생아 전세임대 입주자 모집공고(청년 포함)"))
        self.assertTrue(S.mine("고령자 공공임대 입주자 모집공고(청년 우선)"))

    def test_youth_asset_kept_in_run_on_text(self):   # 띄어쓰기 없는 표 글자에서도 청년 금액은 남긴다
        import eligibility as E
        got = dict(E.summarize("입주자격 만 19세 이상 39세 이하 무주택자 신혼부부 총자산 3억4,500만원 이하 청년 총자산 2억5,400만원 이하"))
        self.assertEqual(got["자산"], "2억 5,400만 원 이하")

    def test_artist_title_word(self):           # '예술의전당' 같은 지명에는 🎨 를 붙이지 않는다
        c = bot.slack_item({**n([t("41.40")]), "title": "예술의전당역 청년주택 추가모집공고"}, TODAY, fetch_pdf=False)
        self.assertFalse(any(f.startswith("🎨") for f in c["flags"]))

    def test_tracking_drops_newlywed(self):
        today = dt.date(2026, 12, 13)
        st = {"tracking": [{"board_id": "gh:1", "source": "gh", "title": "GH — 과천 신혼희망타운 행복주택 입주자 모집",
                            "raw_title": "과천 신혼희망타운 행복주택 입주자 모집", "deadline": "12/15"},
                           {"board_id": "gh:2", "source": "gh", "title": "GH — 안양 청년 행복주택 입주자 모집",
                            "raw_title": "안양 청년 행복주택 입주자 모집", "deadline": "12/15"}]}
        urgent = bot.refresh_tracking(st, [], today)
        self.assertEqual([r["board_id"] for r in urgent], ["gh:2"])
        self.assertEqual([r["board_id"] for r in st["tracking"]], ["gh:2"])

    def test_queue_bad_items(self):
        today = dt.date(2026, 12, 13)
        self.assertEqual(bot.myhome_queue_merge([{"queued": str(today)}, "x", None], [], today), [])

    def test_artist_menu_word_not_flagged(self):
        import eligibility as E
        self.assertNotIn("예술인", dict(E.summarize("주택임대 공고 메뉴 예술인 공동체주택 행복주택 만 19세 이상 39세 이하 무주택자")))
        self.assertIn("예술인", dict(E.summarize("예술인 특별공급 물량 배정, 만 19세 이상 39세 이하 무주택자")))
