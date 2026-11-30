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
