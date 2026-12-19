"""롯데 엘리스: 제목·공고문 이미지에서 마감·임대조건 읽기, 마감 지난 공고 거르기.  실행: python -m unittest discover tests"""
import datetime as dt, pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import bot, elyes_ocr as OCR, slack as SL, sources as S

FIX = pathlib.Path(__file__).resolve().parent / "fixtures"
D = dt.datetime


def notice(title, posted="2026.11.20"):
    return {"board_id": "elyes:x", "source": "elyes", "title": f"롯데 엘리스 — {title}", "name": title[:40],
            "raw_title": title, "url": S.elyes_detail_url("ab+c=="), "pdf": None, "images": [], "posted": posted}


class TitleDeadline(unittest.TestCase):
    def test_formats(self):
        cases = {
            "[어바니엘 천호] 공실세대 모집공고 (접수기간: 11/20~11/22)": (dt.date(2026, 11, 22), None),
            "[사송 롯데캐슬] 재임대 모집공고(접수기간: 26.11.11~26.11.15)": (dt.date(2026, 11, 15), None),
            "[독산역 롯데캐슬] 재임대 모집공고(접수: '26.11.13(금) 10~15시)": (dt.date(2026, 11, 13), 15),
            "[용산원효루미니] 추가모집공고(접수일 '26.11.17)": (dt.date(2026, 11, 17), None),
            "[남영역 롯데캐슬] 공실세대 모집공고 (공고일:'26.11.20)": None,      # 공고일은 마감이 아니다
        }
        for t, want in cases.items():
            self.assertEqual(S.elyes_title_deadline(t, "2026.11.20"), want, t)

    def test_title_start(self):                    # 공고문 글자 인식이 실패해도 제목으로 접수 시작(2026-12-13 검수 1/2)
        cases = {
            "[어바니엘 염창] 공실세대 모집공고 (접수기간: 12/11~12/13)": (dt.date(2026, 12, 11), None),
            "[독산역 롯데캐슬] 59타입 재임대 모집공고(접수일시: '26. 12.18(금) 10시~15시)": (dt.date(2026, 12, 18), 10),
            "[독산역 롯데캐슬] 재임대 모집공고(접수: '26.11.13(금) 10~15시)": (dt.date(2026, 11, 13), 10),
            "[용산원효루미니] 추가모집공고(접수일 '26.12.15)": (dt.date(2026, 12, 15), None),
            "[사송 롯데캐슬] 재임대 모집공고(접수기간: 26.11.11~26.11.15)": (dt.date(2026, 11, 11), None),
            "[남영역 롯데캐슬] 공실세대 모집공고 (공고일:'26.12.11)": None,
        }
        for t, want in cases.items():
            self.assertEqual(S.elyes_title_start(t, "2026.12.11"), want, t)
        self.assertEqual(S.elyes_title_start("[x] 모집공고 (접수기간: 12/30~1/2)", "2026.12.29"), (dt.date(2026, 12, 30), None))

    def test_year_wrap(self):
        self.assertEqual(S.elyes_title_deadline("[x] 모집공고 (접수기간: 12/30~1/2)", "2026.12.29"),
                         (dt.date(2027, 1, 2), None))

    def test_apply_url(self):                     # 2026-12-13: 엘리스 카드에 신청하기 버튼이 없었음 → 단지 페이지로
        urls = {"어바니엘 천호": "https://www.elyes.co.kr/complex/detail?pid=cheonho",
                "어바니엘 충정로(청년안심주택)": "https://www.elyes.co.kr/complex/detail?pid=chungjeongro",
                "어바니엘 염창역": "https://www.elyes.co.kr/complex/detail?pid=yeomchang",
                "용산 남영역 롯데캐슬 헤리티지(청년안심주택)": "https://www.elyes.co.kr/complex/detail?pid=namyoung",
                "용산 원효 루미니(청년안심주택)": "https://www.elyes.co.kr/complex/detail?pid=youngsan",
                "한강 롯데캐슬 22단지": "https://www.elyes.co.kr/complex/detail?pid=kimpo",
                "어바니엘 한강": "https://www.elyes.co.kr/complex/detail?pid=hankang",
                "문래 롯데캐슬": "https://www.elyes.co.kr/complex/detail?pid=munrae",
                "문래 롯데캐슬 오피스텔": "https://www.elyes.co.kr/complex/detail?pid=munrae2"}
        for title, pid in [("[어바니엘 천호] 공실세대 모집공고 (접수기간: 12/11~12/13)", "cheonho"),
                           ("[어바니엘 충정로] 공실세대 모집공고 (공고일:'26.12.11)", "chungjeongro"),
                           ("[어바니엘 염창] 공실세대 모집공고", "yeomchang"),
                           ("[남영역 롯데캐슬] 공실세대 모집공고", "namyoung"),
                           ("[용산원효루미니] 추가모집공고(접수일 12/12)", "youngsan"),
                           ("[어바니엘 한강] 공실세대 모집공고", "hankang")]:
            self.assertEqual(S.elyes_apply_url(title, urls), f"https://www.elyes.co.kr/complex/detail?pid={pid}", title)
        self.assertEqual(S.elyes_apply_url("[문래 롯데캐슬] 재임대 모집공고", urls), "")    # 아파트·오피스텔 둘 다 걸림
        self.assertEqual(S.elyes_apply_url("[없는 단지] 모집공고", urls), "")
        self.assertEqual(S.elyes_apply_url("제목에 단지명 괄호 없음", urls), "")
        n = {**notice("[어바니엘 천호] 공실세대 모집공고 (접수기간: 12/11~12/13)"),
             "apply_url": "https://www.elyes.co.kr/complex/detail?pid=cheonho", "deadline": "12/13(일) 18:00", "days_left": 1,
             "ely_rows": []}                                # 실제 엘리스 공고는 elyes_enrich 뒤 항상 ely_rows 가 있다
        c = bot.slack_item(n, dt.date(2026, 12, 12))
        self.assertEqual(c["apply_url"], "https://www.elyes.co.kr/complex/detail?pid=cheonho")
        for mode in ("data_table", "table", "text"):                    # 실제 발송 블록에 [신청하기] 버튼
            btns = [e for b in SL.notice_blocks(c, mode) if b.get("type") == "actions" for e in b["elements"]]
            self.assertIn(("신청하기", "https://www.elyes.co.kr/complex/detail?pid=cheonho"),
                          [(e["text"]["text"], e.get("url")) for e in btns], mode)
        # 단지 페이지를 못 찾으면(문래 롯데캐슬 등) 신청하기는 그 공실세대 게시물로 — 버튼은 항상 보인다
        c2 = bot.slack_item({**n, "apply_url": ""}, dt.date(2026, 12, 12))
        self.assertEqual(c2["apply_url"], n["url"])
        # 버튼 글자에 신청 기간(시작 전 '…부터', 시작 뒤 '…까지')
        sc = {"apply": (D(2026, 12, 11, 18), D(2026, 12, 13, 18))}
        self.assertEqual(bot.slack_item({**n, "ely_sched": sc}, dt.date(2026, 12, 11))["apply_label"],
                         "신청하기 · 12/11(금) 18:00부터")          # 그 날 정오 기준 → 18시 전
        self.assertEqual(bot.slack_item({**n, "ely_sched": sc}, dt.date(2026, 12, 12))["apply_label"],
                         "신청하기 · 12/13(일) 18:00까지")
        # 카드 만들기가 실패해 대체 카드로 나가도 신청하기는 남는다
        self.assertEqual(bot.fallback_card(n)["apply_url"], "https://www.elyes.co.kr/complex/detail?pid=cheonho")
        self.assertEqual(bot.fallback_card({**n, "apply_url": ""})["apply_url"], n["url"])
        # 시작 시각을 모르면(제목에 날짜만, 00:00) 시작일 당일까지 '…부터', 다음 날부터 '…까지'
        sd = {"apply": (D(2026, 12, 15), D(2026, 12, 15, 23, 59))}
        self.assertEqual(bot._ely_apply_label(sd, None, D(2026, 12, 15, 9)), "신청하기 · 12/15(화)부터")
        self.assertEqual(bot._ely_apply_label(sd, None, D(2026, 12, 14, 20)), "신청하기 · 12/15(화)부터")
        self.assertEqual(bot._ely_apply_label({"apply": (D(2026, 12, 11), D(2026, 12, 13, 23, 59))}, None,
                                              D(2026, 12, 12, 9)), "신청하기 · 12/13(일)까지")
        # 지정 시각(미리보기) 기준: 18시 시작 공고를 19시에 보면 '까지'
        self.assertEqual(bot._ely_apply_label(sc, None, D(2026, 12, 11, 19)), "신청하기 · 12/13(일) 18:00까지")
        # 공고문 인식 실패(이미지 없음) → 제목으로 시작·마감: 독산 12/18 10시~15시, 12/13 기준 '…부터'
        e = bot.elyes_enrich({**notice("[독산역 롯데캐슬] 59타입 재임대 모집공고(접수일시: '26. 12.18(금) 10시~15시)", "2026.12.11"),
                              "ely_rows": []}, D(2026, 12, 13, 12), images=[])
        self.assertEqual(e["ely_sched"]["apply"], (D(2026, 12, 18, 10), D(2026, 12, 18, 15)))
        self.assertEqual(bot.slack_item(e, dt.date(2026, 12, 13))["apply_label"], "신청하기 · 12/18(금) 10:00부터")
        # 공고문 일정이 제목 마감과 다르면 버튼·머리 마감 모두 제목 기준(어긋나지 않게)
        from unittest import mock
        fake = {"rows": [], "apply": (D(2026, 12, 1, 18), D(2026, 12, 3, 18)), "winner": None,
                "contract": (None, None), "raw_apply": "", "errors": []}
        with mock.patch.object(bot.OCR, "read_images", return_value=fake):
            e2 = bot.elyes_enrich({**notice("[어바니엘 천호] 공실세대 모집공고 (접수기간: 12/11~12/13)", "2026.12.11"),
                                   "ely_rows": []}, D(2026, 12, 12, 12), images=[b"x"])
        self.assertEqual(e2["ely_sched"]["apply"], (D(2026, 12, 11), D(2026, 12, 13, 23, 59)))
        self.assertEqual(e2["deadline"], "12/13(일)")
        self.assertEqual(bot.slack_item(e2, dt.date(2026, 12, 12))["apply_label"], "신청하기 · 12/13(일)까지")
        c3 = bot.slack_item({**n, "ely_sched": sc}, dt.date(2026, 12, 12))
        btns = [e for b in SL.notice_blocks(c3, "data_table") if b.get("type") == "actions" for e in b["elements"]]
        self.assertIn("신청하기 · 12/13(일) 18:00까지", [e["text"]["text"] for e in btns])

    def test_detail_url(self):
        self.assertEqual(S.elyes_detail_url("HQf+P2==", "BHCT"),
                         "https://www.elyes.co.kr/post/recruit/detail?i_sNtCode=BHCT&nt_idx=HQf%2BP2%3D%3D")


class Parse(unittest.TestCase):
    def test_when(self):
        self.assertEqual(OCR.parse_when("2026.11.20( 금 ) 18 시\n~ 2026.11.22( 일 ) 18 시"),
                         (D(2026, 11, 20, 18), D(2026, 11, 22, 18)))
        self.assertEqual(OCR.parse_when("2026.11.23( 월 )\n09 시 ~ 18 시 까 지"),
                         (D(2026, 11, 23, 9), D(2026, 11, 23, 18)))
        self.assertEqual(OCR.parse_when("26.11.20( 금 ) 18 시 ~ 26.11.22( 일 ) 18 시")[1], D(2026, 11, 22, 18))
        self.assertEqual(OCR.parse_when("2026.11.23(월) ~ 2026.11.27(금)")[1], D(2026, 11, 27, 23, 59))
        self.assertEqual(OCR.parse_when("공고문 확인"), (None, None))

    def test_money(self):
        self.assertEqual(OCR.money("10,000,000"), 10_000_000)
        self.assertEqual(OCR.money("1,500 만"), 15_000_000)
        self.assertEqual(OCR.money("1.500만"), 15_000_000)               # GitHub(우분투) tesseract 가 읽은 그대로
        self.assertEqual(OCR.money("10.000.000"), 10_000_000)
        self.assertEqual(OCR.money("1억 9,900만"), 199_000_000)
        self.assertIsNone(OCR.money("주의사항 필독"))

    def test_plausible(self):
        self.assertTrue(OCR.plausible({"deposit": 10_000_000, "rent": 628_000}))
        self.assertFalse(OCR.plausible({"deposit": 15008, "rent": 690_000}))      # 자릿수를 잘못 읽은 값


class Enrich(unittest.TestCase):
    def test_expired_not_sent(self):
        n = notice("[어바니엘 천호] 공실세대 모집공고 (접수기간: 11/20~11/22)")
        self.assertIsNone(bot.elyes_enrich(n, D(2026, 11, 23, 7, 47), images=[]))

    def test_open_until_end_of_day(self):        # 제목에 시각이 없으면 그날 23:59 까지 열린 것으로 본다
        n = notice("[어바니엘 천호] 공실세대 모집공고 (접수기간: 11/20~11/22)")
        e = bot.elyes_enrich(n, D(2026, 11, 22, 20, 0), images=[])
        self.assertEqual(e["deadline"], "11/22(일)")
        c = bot.slack_item(e, dt.date(2026, 11, 22))
        self.assertIn("D-DAY", c["top"])
        self.assertIsNone(c["rows"])
        self.assertIn("공고문 확인", c["fallback_text"])
        self.assertTrue(c["notice_url"].startswith("https://www.elyes.co.kr/post/recruit/detail?"))

    def test_unknown_deadline_flag(self):
        n = notice("[남영역 롯데캐슬] 공실세대 모집공고 (공고일:'26.11.20)")
        e = bot.elyes_enrich(n, D(2026, 11, 23, 7, 47), images=[])
        c = bot.slack_item(e, dt.date(2026, 11, 23))
        self.assertIn("⏰ 마감일 확인 필요", c["flags"])
        self.assertIn("마감 확인 필요", c["top"])
        self.assertEqual(c["top"].split(" · ")[0], "남영역 롯데캐슬 공실세대 모집공고")

    def test_area_rule(self):
        rows = [{"type": "A2", "deposit": 15_000_000, "rent": 698_000, "area": "14.98"},
                {"type": "B", "deposit": 20_000_000, "rent": 870_000, "area": "34.10"}]
        n = {**notice("[x] 모집공고 (접수기간: 11/20~11/22)"), "ely_rows": rows, "deadline": "11/22(일)"}
        c = bot.slack_item(n, dt.date(2026, 11, 21))
        self.assertEqual([r[0] for r in c["rows"]], ["B"])
        self.assertNotIn("📐 면적 확인 필요", c["flags"])
        self.assertTrue(bot.slack_item({**n, "ely_rows": rows[:1]}, dt.date(2026, 11, 21))["skip"])

    def test_table_blocks(self):
        from unittest import mock
        mock.patch.object(SL, "INLINE", False).start()     # 예전 형식(SLACK_INLINE=0) 그대로 확인
        self.addCleanup(mock.patch.stopall)
        rows = [{"type": "A", "deposit": 10_000_000, "rent": 628_000, "floor": "10층", "dir": "남향", "use": "도생"}]
        n = {**notice("[어바니엘 천호] 공실세대 모집공고 (접수기간: 11/20~11/22)"), "ely_rows": rows,
             "deadline": "11/22(일) 18:00", "days_left": 1, "dday": "D-1",
             "ely_sched": {"apply": (D(2026, 11, 20, 18), D(2026, 11, 22, 18)), "winner": D(2026, 11, 23, 10),
                           "contract": (D(2026, 11, 23, 10), D(2026, 11, 27, 17))}}
        c = bot.slack_item(n, dt.date(2026, 11, 21))
        self.assertEqual(c["rows"], [["A", "1,000", "62.8", "10층", "남향", "도생"]])
        self.assertIn("신청 11/20(금) 18:00~11/22(일) 18:00 · 발표 11/23(월) 10:00 · 계약 11/23(월)~11/27(금)", c["note"])
        for mode in ("data_table", "table", "text"):
            b = SL.notice_blocks(c, mode)
            if mode != "text":
                tb = b[1]
                self.assertTrue(all(len(r) == 6 for r in tb["rows"]))
                if mode == "data_table":
                    self.assertEqual(tb["rows"][1][1], {"type": "raw_number", "value": 1000.0, "text": "1,000"})
                else:
                    self.assertEqual(len(tb["column_settings"]), 6)
            else:
                self.assertIn("A · 보증금 1,000만 · 월 62.8만 · 10층 남향 도생", b[1]["text"]["text"])


class EligBox(unittest.TestCase):
    def card(self, elig):
        rows = [{"type": "A", "deposit": 10_000_000, "rent": 628_000}]
        n = {**notice("[어바니엘 천호] 공실세대 모집공고 (접수기간: 11/20~11/22)"), "ely_rows": rows,
             "deadline": "11/22(일)", "elig": elig}
        return bot.slack_item(n, dt.date(2026, 11, 21))

    def setUp(self):
        from unittest import mock
        mock.patch.object(SL, "INLINE", False).start()     # 예전 형식(SLACK_INLINE=0) 그대로 확인
        self.addCleanup(mock.patch.stopall)

    def test_tables_adjacent(self):               # 임대조건 표 바로 다음이 자격 표 — 사이에 다른 줄 없음
        c = self.card([("입주", "12/27까지 가능해야 함"), ("불가", "법인·외국인")])
        b = SL.notice_blocks(c, "data_table", "table")
        self.assertEqual([x["type"] for x in b], ["section", "data_table", "table", "context", "actions"])
        et = b[2]
        self.assertEqual([[x["text"] for x in r] for r in et["rows"]],
                         [["자격", "내용"], ["입주", "12/27까지 가능해야 함"], ["제한", "법인·외국인 불가"]])
        self.assertEqual(et["column_settings"], [{"is_wrapped": True}, {"is_wrapped": True}])   # 잘림 방지

    def test_fallback_box_and_no_elig(self):
        c = self.card([("입주", "12/27까지 가능해야 함"), ("불가", "법인·외국인")])
        b = SL.notice_blocks(c, "data_table", "box")
        self.assertEqual(b[2]["text"]["text"], "*👤 자격*\n```입주  12/27까지 가능해야 함\n제한  법인·외국인 불가```")
        t = SL.notice_blocks(c, "text", "box")[1]["text"]["text"]        # 표를 못 보내면 임대조건·자격을 한 칸에
        self.assertTrue(t.startswith("*🏠 임대조건 · 👤 자격*\n```A · 보증금 1,000만 · 월 62.8만"))
        c2 = self.card([])
        self.assertEqual(SL.notice_blocks(c2, "data_table", "table")[2]["text"]["text"], "*👤 자격*  공고문 확인")

    def test_rejected_two_tables_falls_back(self):
        c = self.card([("소득", "공고문 참고"), ("불가", "법인·외국인")])
        sent = []
        sl = SL.Slack("https://example.invalid/hook")
        def fake_post(payload):
            if sum(x["type"] in ("data_table", "table") for x in payload["blocks"]) > 1:
                sl.last_error = "400 invalid_blocks"
                return False
            sent.append(payload); sl.last_error = ""
            return True
        sl._post = fake_post
        self.assertTrue(sl.send_notice(c))
        self.assertEqual([x["type"] for x in sent[0]["blocks"]][:3], ["section", "data_table", "section"])
        self.assertEqual((sl.table_mode, sl.elig_mode), ("data_table", "box"))
        sent.clear(); sl2 = SL.Slack("https://example.invalid/hook")
        sl2._post = lambda payload: sent.append(payload) or True
        self.assertTrue(sl2.send_notice(c))
        self.assertEqual(sl2.elig_mode, "table")

    def test_note_dedup(self):                      # 비고 '여성만 입주가능'은 자격 칸(성별 여성만)과 겹쳐서 뺀다
        rows = [{"type": "B", "deposit": 15_000_000, "rent": 690_000, "note": "여성만입주가능"}]
        n = {**notice("[어바니엘 한강] 공실세대 모집공고 (접수기간: 11/20~11/22)"), "ely_rows": rows,
             "deadline": "11/22(일)", "elig": [("성별", "여성만")]}
        self.assertNotIn("비고", bot.slack_item(n, dt.date(2026, 11, 21))["note"])
        n2 = {**n, "ely_rows": [{**rows[0], "note": "청년일반공급"}], "elig": [("공급", "일반")]}
        self.assertNotIn("비고", bot.slack_item(n2, dt.date(2026, 11, 21))["note"])

    def test_rent_range_and_kind(self):             # 문래 롯데캐슬 2026-12-04: 월세 변동폭 · 보증금 고정형/선택형 구분
        rows = [{"type": "24A", "deposit": 15_000_000, "rent": 560_000, "rent_max": 571_000, "kind": "보증금선택형"},
                {"type": "24A", "deposit": 50_000_000, "rent": 470_000, "kind": "보증금고정형"}]
        self.assertTrue(all(OCR.plausible(r) for r in rows))
        self.assertFalse(OCR.plausible({**rows[0], "rent_max": 550_000}))      # 범위 끝이 시작보다 작으면 잘못 읽은 값
        n = {**notice("[문래 롯데캐슬] 재임대 모집공고(공고일 26.12.04)"), "ely_rows": rows, "deadline": "12/7(월) 12:00"}
        c = bot.slack_item(n, dt.date(2026, 12, 5))
        self.assertEqual(c["head"][:4], ["구분", "타입", "보증금(만원)", "월세(만원)"])
        self.assertEqual(c["rows"][0][:4], ["보증금선택형", "24A", "1,500", "56~57.1"])
        self.assertEqual(c["rows"][1][3], "47")
        self.assertEqual(c["money_cols"], [2, 3])


@unittest.skipUnless(OCR.available(), "tesseract 없음")
class ReadImage(unittest.TestCase):
    def test_cheonho(self):                       # 어바니엘 천호 2026-11-20 공고문 이미지
        r = OCR.read_images([(FIX / "elyes_cheonho_261120.jpg").read_bytes()])
        self.assertEqual(r["errors"], [])
        self.assertEqual([(x["type"], x["deposit"], x["rent"], x["floor"], x["dir"], x["use"]) for x in r["rows"]],
                         [("A", 10_000_000, 628_000, "10층", "남향", "도생")])
        self.assertEqual(r["apply"], (D(2026, 11, 20, 18), D(2026, 11, 22, 18)))
        self.assertEqual(r["winner"], D(2026, 11, 23, 10))
        self.assertEqual(r["contract"], (D(2026, 11, 23, 10), D(2026, 11, 27, 17)))


if __name__ == "__main__":
    unittest.main()
