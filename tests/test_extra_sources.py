"""청약홈·GH 직접 수집 파싱 + 마이홈 같은 제목 합침 (2026-11-30)."""
import datetime as dt, pathlib, unittest
import extra_sources as X, myhome as MH

FX = pathlib.Path(__file__).parent / "fixtures"
T = dt.date(2026, 11, 30)


class ApplyhomeTest(unittest.TestCase):
    def test_uiwang_found_others_excluded(self):
        rows = X.parse_applyhome((FX / "applyhome_list_261130.html").read_text(encoding="utf-8"), T)
        names = [r["title"] for r in rows]
        self.assertIn("의왕 백운밸리 리젠시빌 란트", names)
        r = next(r for r in rows if r["title"].startswith("의왕"))
        self.assertEqual((r["begin"], r["end"]), ("2026-11-30", "2026-11-30"))
        self.assertFalse([n for n in names if "더샵 퍼스트월드" in n])        # 서울 오피스텔 분양은 제외
        self.assertFalse([n for n in names if "부경경마" in n])               # 부산 제외

    def test_detail_url_opens_same_notice(self):      # 2026-12-01: 목록 행 값(data-pbno·hmno·hsecd)으로 만든 상세 주소(GET)
        rows = X.parse_applyhome((FX / "applyhome_list_261130.html").read_text(encoding="utf-8"), T)
        r = next(r for r in rows if r["title"].startswith("의왕"))
        self.assertEqual(r["url"], "https://www.applyhome.co.kr/ai/aia/selectPRMOLttotPblancDetailView.do"
                                   "?houseManageNo=2026850057&pblancNo=2026850057&houseSecd=03")

    def test_view_table(self):
        t = X.parse_applyhome_view((FX / "applyhome_view_2026850057.html").read_text(encoding="utf-8"))
        self.assertEqual([(x["label"], x["area"], x["prices"][0]["deposit"]) for x in t][:3],
                         [("59A", "59.98", 51000), ("59AT", "59.98", 37000), ("59B", "59.96", 51000)])
        self.assertEqual(len(t), 7)

    def test_closed_dropped(self):
        rows = X.parse_applyhome((FX / "applyhome_list_261130.html").read_text(encoding="utf-8"), dt.date(2026, 12, 2))
        self.assertFalse([r for r in rows if r["title"].startswith("의왕")])


class GhTest(unittest.TestCase):
    def test_list_filters_housing_recruit(self):
        rows = X.parse_gh_list((FX / "gh_list_261130.html").read_text(encoding="utf-8"), T)
        ids = {r["id"] for r in rows}
        self.assertTrue({"65394", "65397"} <= ids)
        self.assertNotIn("65324", ids)                                        # 용지 공지

    def test_view_period_and_city(self):
        v = X.parse_gh_view((FX / "gh_view_65397.html").read_text(encoding="utf-8"))
        self.assertEqual((v["begin"], v["end"], v["cities"]), ("2026-12-09", "2026-12-11", ["광명"]))
        v = X.parse_gh_view((FX / "gh_view_65394.html").read_text(encoding="utf-8"))
        self.assertEqual((v["cities"], v["end"]), (["안양"], ""))             # 접수 날짜 없음 → 공고문 확인


class GhSiteOnlyTest(unittest.TestCase):
    """공고문 첨부가 없고 GH주택청약센터에만 있는 글(65394) — 카드는 '공고문 확인' + 신청 링크, 관문은 실패로 세지 않는다(2026-12-01)."""
    def test_apply_link(self):
        v = X.parse_gh_view((FX / "gh_view_65394.html").read_text(encoding="utf-8"))
        self.assertEqual(v["apply_url"], "https://apply.gh.or.kr/")

    def test_gate_does_not_flag_site_only(self):
        import gate
        card = {"top": "안양냉천 · 마감 공고문 확인", "rows": None, "elig_items": [], "notice_url": "", "flags": []}
        self.assertEqual(gate.check(card, {"page_problem": "", "files": [], "site_only": True, "no_files_reason": "x"}, []), [])
        self.assertTrue(gate.check(card, {"page_problem": "", "files": []}, []))       # 그 밖의 파일 없음은 그대로 실패

    def test_site_only_only_when_body_mentions_center(self):      # 메뉴·푸터의 apply.gh.or.kr 링크로는 켜지지 않는다(검수 1/2)
        import reader
        from unittest import mock
        def run(fx):
            html = (FX / fx).read_text(encoding="utf-8")
            resp = mock.Mock(text=html, headers={"content-type": "text/html"}, content=b"")
            with mock.patch.object(reader, "get", return_value=resp), mock.patch.object(reader, "attachments", return_value=[]):
                return reader.read({"source": "gh", "title": "t", "url": "https://www.gh.or.kr/x"})
        self.assertTrue(run("gh_view_65394.html").get("site_only"))
        self.assertFalse(run("gh_view_65397.html").get("site_only"))

    def test_card_uses_apply_link(self):
        import bot
        n = bot.extra_notice("gh", {"id": "65394", "title": "안양냉천 경기행복주택 모집", "cities": ["안양"], "end": "",
                                    "url": "https://www.gh.or.kr/x", "apply_url": "https://apply.gh.or.kr/"}, T)
        self.assertEqual((n["url"], n["apply_url"]), ("https://www.gh.or.kr/x", "https://apply.gh.or.kr/"))


class GhFailTest(unittest.TestCase):
    """상세 글 읽기 실패는 조용히 넘기지 않고 '확인 실패'로 알리고, seen 에 올리지 않는다(2026-12-01)."""
    def _pages(self):
        lst = (FX / "gh_list_261130.html").read_text(encoding="utf-8")
        ok = (FX / "gh_view_65397.html").read_text(encoding="utf-8")
        def fake_get(url):
            if "articleNo=65394" in url:
                raise ConnectionError("boom")
            return ok if "articleNo=" in url else lst
        return fake_get

    def test_fetch_returns_failures(self):
        from unittest import mock
        with mock.patch.object(X, "_get", self._pages()):
            rows, fails = X.fetch_gh(T)
        self.assertEqual([f["id"] for f in fails], ["65394"])
        self.assertIn("65397", [r["id"] for r in rows])
        self.assertNotIn("65394", [r["id"] for r in rows])

    def test_collect_reports_and_keeps_unseen(self):
        from unittest import mock
        import bot, sources as S
        st = {**bot.DEFAULT_STATE, "soco_last_board_id": 1, "hillstate_seen": [], "gh_seen": [], "applyhome_seen": []}
        fails = [{"id": "65394", "title": "26년 안양냉천 경기행복주택 입주자 모집 공고문입니다"}]
        with mock.patch.object(S, "fetch_soco", return_value=[]), mock.patch.object(S, "fetch_hillstate", side_effect=Exception("x")), \
             mock.patch("extra_sources.fetch_applyhome", return_value=[]), mock.patch("extra_sources.fetch_gh", return_value=([], fails)):
            _, errors, _ = bot.collect(st, T)
        self.assertTrue([e for e in errors if e.startswith("GH 상세 1건 읽기 실패")], errors)
        self.assertNotIn("65394", st.get("_new_gh_seen", []))


class MergeTest(unittest.TestCase):
    def test_same_title_merged(self):
        mk = lambda i, nm: {"pblancId": i, "pblancNm": nm, "brtcNm": "서울특별시", "signguNm": "송파구", "suplyInsttNm": "LH",
                            "suplyTyNm": "행복주택", "beginDe": "20261130", "endDe": "20261201", "rentGtn": "84400000",
                            "mtRntchrg": "351660", "hsmpNm": "삼전"}
        t = "서울삼전,강동천호,LH수서1,LH수서2 행복주택 예비입주자 모집공고"
        out = MH.notices([mk("1", t), mk("2", "[정정공고] " + t)], T, log=lambda *a: None)
        self.assertEqual([o["id"] for o in out], ["2"])


if __name__ == "__main__":
    unittest.main()
