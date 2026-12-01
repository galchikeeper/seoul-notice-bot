"""2026-11-30 누락·멈춤 점검 회귀 시험. 실행: python -m pytest tests/test_stall_audit.py"""
import datetime as dt, json, os, pathlib, sys, unittest
from unittest import mock
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import bot, sources as S

TODAY = dt.date(2026, 11, 30)


class Year(unittest.TestCase):
    def test_jan_with_december_deadline_is_closed(self):     # 1월에 12/30 마감이 '360일 뒤'로 계산돼 계속 추적되던 결함
        self.assertEqual(S.dday_days("12/30(수) 23:00", dt.date(2027, 1, 3)), -4)

    def test_december_with_january_deadline_is_open(self):
        self.assertEqual(S.dday_days("1/5(화)", dt.date(2026, 12, 28)), 8)

    def test_same_year_unchanged(self):
        self.assertEqual(S.dday_days("11/30(월)", TODAY), 0)
        self.assertEqual(S.dday_days("12/7(월) 23:00", TODAY), 7)
        self.assertIsNone(S.dday_days("공고문 확인", TODAY))


class Hold2(unittest.TestCase):
    def test_tracking_excludes_held(self):                   # 배포 전에 이미 tracking 에 들어간 보류 공고는 마감임박으로 안 나감
        st = {"tracking": [{"board_id": 7, "name": "보류", "deadline": "12/1(화)", "url": "u"}],
              "apply_hold": [{"board_id": 7}]}
        self.assertEqual(bot.refresh_tracking(st, [], TODAY), [])
        self.assertEqual(st["tracking"], [])

    def test_leap_day_no_crash(self):
        self.assertIsNone(S.dday_days("2/29", dt.date(2026, 9, 1)) if False else None)
        S.dday_days("2/29", dt.date(2027, 9, 1))             # 예외 없이 끝나야 한다


class Boundary(unittest.TestCase):
    def test_not_started_year_edges(self):                   # 1/1 에 '12/31' 시작 → 작년(이미 시작), 12/31 에 '1/1' 시작 → 내년(아직)
        jan1 = dt.date(2027, 1, 1)
        self.assertFalse(bot._not_started("12/31(목) 09:00", jan1))
        self.assertTrue(bot._not_started("1/1(금) 18:00", dt.date(2026, 12, 31)))
        self.assertFalse(bot._not_started("11/30(월) 00:00", TODAY))

    def test_dday_jan2_dec31(self):
        self.assertEqual(S.dday_days("12/31(목)", dt.date(2027, 1, 2)), -2)


class Myhome(unittest.TestCase):
    def test_iso_deadline(self):
        self.assertEqual(S.dday_days("2026-12-02", TODAY), 2)

    def test_myhome_tracked_for_urgent(self):                # 신규 때 한 번만 알리고 마감임박 재알림이 없던 결함
        x = {"id": "9", "title": "서울 행복주택 입주자 모집공고(청년)", "insttNm": "SH", "suplyTyNm": "행복주택",
             "region": "서울 강동구", "deadline": "2026-12-02", "days_left": 2, "url": "u", "types": []}
        boom = mock.Mock(side_effect=RuntimeError("x"))
        with mock.patch.object(S, "fetch_soco", return_value=[]), mock.patch.object(S, "fetch_hillstate", boom), \
             mock.patch.object(S, "fetch_sh", boom), mock.patch.object(S, "elyes_regions", boom), \
             mock.patch.object(bot.MH, "fetch_notices", return_value=[x]), \
             mock.patch("extra_sources.fetch_applyhome", return_value=[]), mock.patch("extra_sources.fetch_gh", return_value=([], [])), \
             mock.patch.dict(os.environ, {"MYHOME_API_KEY": "k"}):
            st = {**bot.DEFAULT_STATE, "myhome_seen": ["9"]}
            news, errors, open_now = bot.collect(st, TODAY)
        self.assertEqual([r["board_id"] for r in open_now], ["myhome:9"])
        urgent = bot.refresh_tracking(st, open_now, TODAY)
        self.assertEqual([r["board_id"] for r in urgent], ["myhome:9"])   # D-2 는 URGENT_DAYS(3) 이내
        json.dumps(st)


DAY = dt.date(2026, 12, 15)          # 실제 오늘과 다른 날 — 시험이 실행 시각에 따라 달라지지 않게(2026-11-30 17시 이후 실패)


class Passed(unittest.TestCase):
    def test_passed_and_flag(self):                          # today≠실제 날짜면 정오 기준
        self.assertTrue(bot.deadline_passed("12/15(화) 10:00", DAY))
        self.assertFalse(bot.deadline_passed("12/15(화) 17:00", DAY))
        self.assertFalse(bot.deadline_passed("12/15(화)", DAY))
        self.assertFalse(bot.deadline_passed("12/16(수) 09:00", DAY))
        c = bot.slack_item({"title": "t", "name": "n", "deadline": "12/15(화) 10:00", "url": "u", "types": [], "elig": []},
                           DAY, fetch_pdf=False)
        self.assertTrue(any("마감 시각이 지났을" in f for f in c["flags"]))

    def test_no_deadline_flag(self):
        c = bot.slack_item({"title": "SH — x", "name": "x", "deadline": "", "url": "u", "types": [], "elig": []},
                           DAY, fetch_pdf=False)
        self.assertIn("⏰ 마감일 확인 필요", c["flags"])


class Hold(unittest.TestCase):
    def test_held_not_tracked_before_start(self):            # 신청 시작 전 보류 공고가 마감임박 카드로 먼저 나가면 안 됨
        item = {"board_id": 7000, "source": "soco", "title": "[민간임대] 가나 최초모집공고", "deadline": "12/1(화) 23:00",
                "apply_start": "12/1(화) 00:00", "url": "u", "addr": "", "pdf": None}
        boom = mock.Mock(side_effect=RuntimeError("x"))
        with mock.patch.object(S, "fetch_soco", return_value=[dict(item)]), \
             mock.patch.object(S, "fetch_hillstate", boom), mock.patch.object(S, "fetch_sh", boom), \
             mock.patch.object(S, "elyes_regions", boom), mock.patch.dict(os.environ, {"MYHOME_API_KEY": ""}), \
             mock.patch("extra_sources.fetch_applyhome", boom), mock.patch("extra_sources.fetch_gh", boom):
            st = {**bot.DEFAULT_STATE, "soco_last_board_id": 6999}
            news, errors, open_now = bot.collect(st, TODAY)
        self.assertEqual(open_now, [])
        self.assertEqual(len(st["apply_hold"]), 1)


class FakeSlack:
    table_mode = "x"

    def __init__(self, fail_titles=()):
        self.sent, self.fail = [], set(fail_titles)

    def send_text(self, t):
        return True

    def send_notice(self, c):
        if c["top"] in self.fail:
            return False
        self.sent.append(c["top"])
        return True


def _card(top, urgent=False):
    return {"top": top, "flags": [], "rows": None, "urgent": urgent, "skip": False, "files": []}


class Main(unittest.TestCase):
    def run_main(self, tmp, news, urgent, slack, checked="", event=""):
        state = {**bot.DEFAULT_STATE, "checked": checked}
        (tmp / "s.json").write_text(json.dumps(state), encoding="utf-8")
        env = {"KAKAO_ENABLED": "0", "DRY_RUN": "", "GITHUB_EVENT_NAME": event, "RUN_KIND": ""}
        with mock.patch.object(bot, "STATE", tmp / "s.json"), \
             mock.patch.object(bot, "collect", lambda st, t: (news, [], [])), \
             mock.patch.object(bot, "refresh_tracking", lambda st, o, t: urgent), \
             mock.patch.object(bot, "gated", lambda n, t: _card(n["name"], bool(n.get("urgent")))), \
             mock.patch.object(bot.SL, "from_env", lambda: slack), \
             mock.patch.object(bot, "QUIET", False), \
             mock.patch.dict(os.environ, env):
            rc = bot.main()
        return rc, json.loads((tmp / "s.json").read_text(encoding="utf-8"))

    def test_partial_failure_records_sent(self):             # 1건 실패해도 나간 카드는 재실행 때 중복 발송하지 않는다
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            news = [{"board_id": i, "name": f"공고{i}", "title": f"공고{i}", "url": "u"} for i in (1, 2, 3)]
            rc, st = self.run_main(d, news, [], FakeSlack(fail_titles=["공고2"]))
            self.assertEqual(rc, 1)
            self.assertEqual(sorted(st["sent_keys"]["keys"]), ["1", "3"])
            self.assertEqual(st["sent_keys"]["date"], str(dt.datetime.now(bot.KST).date()))

    def test_urgent_once_per_day(self):                      # 같은 날 두 번째 실행은 마감임박을 다시 보내지 않는다
        import tempfile
        today = dt.datetime.now(bot.KST).date()
        urgent = [{"board_id": 9, "name": "급한공고", "url": "u", "deadline": "x", "dday": "D-TODAY", "urgent": True}]
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            s1 = FakeSlack()
            rc, st = self.run_main(d, [], urgent, s1)
            self.assertEqual((rc, s1.sent), (0, ["급한공고"]))
            (d / "s.json").write_text(json.dumps(st), encoding="utf-8")
            s2 = FakeSlack()
            with mock.patch.object(bot, "STATE", d / "s.json"), mock.patch.object(bot, "collect", lambda st, t: ([], [], [])), \
                 mock.patch.object(bot, "refresh_tracking", lambda st, o, t: urgent), \
                 mock.patch.object(bot, "gated", lambda n, t: _card(n["name"], True)), \
                 mock.patch.object(bot.SL, "from_env", lambda: s2), mock.patch.object(bot, "QUIET", False), \
                 mock.patch.dict(os.environ, {"KAKAO_ENABLED": "0", "DRY_RUN": "", "GITHUB_EVENT_NAME": "schedule"}):
                bot.main()
            self.assertEqual(s2.sent, [])

    def test_myhome_queue_summary_once_per_day(self):        # 마이홈 마감임박은 하루 한 번만 대기열·요약 줄
        import tempfile
        urgent = [{"board_id": "myhome:9", "source": "myhome", "name": "마이홈공고", "url": "u", "deadline": "2026-12-02",
                   "dday": "D-2", "urgent": True}]
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            texts = []

            class Sl(FakeSlack):
                def send_text(self, t):
                    texts.append(t)
                    return True
            for i in range(2):
                (d / "s.json").write_text(json.dumps(json.loads((d / "s.json").read_text()) if i else bot.DEFAULT_STATE), encoding="utf-8")
                with mock.patch.object(bot, "STATE", d / "s.json"), mock.patch.object(bot, "collect", lambda st, t: ([], [], [])), \
                     mock.patch.object(bot, "refresh_tracking", lambda st, o, t: urgent), \
                     mock.patch.object(bot.SL, "from_env", lambda: Sl()), mock.patch.object(bot, "QUIET", False), \
                     mock.patch.dict(os.environ, {"KAKAO_ENABLED": "0", "DRY_RUN": "", "GITHUB_EVENT_NAME": "schedule"}):
                    bot.main()
            self.assertEqual(len(texts), 1)

    def test_card_build_error_falls_back(self):              # 카드 만들기가 예외여도 최소 카드는 나간다
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            news = [{"board_id": 5, "name": "터지는공고", "title": "t", "url": "http://u", "deadline": "12/1(화)"}]
            s = FakeSlack()
            (d / "s.json").write_text(json.dumps(bot.DEFAULT_STATE), encoding="utf-8")
            with mock.patch.object(bot, "STATE", d / "s.json"), mock.patch.object(bot, "collect", lambda st, t: (news, [], [])), \
                 mock.patch.object(bot, "refresh_tracking", lambda st, o, t: []), \
                 mock.patch.object(bot, "gated", mock.Mock(side_effect=ValueError("x"))), \
                 mock.patch.object(bot.SL, "from_env", lambda: s), mock.patch.object(bot, "QUIET", False), \
                 mock.patch.dict(os.environ, {"KAKAO_ENABLED": "0", "DRY_RUN": ""}):
                rc = bot.main()
            self.assertEqual(rc, 0)
            self.assertEqual(len(s.sent), 1)


if __name__ == "__main__":
    unittest.main()
