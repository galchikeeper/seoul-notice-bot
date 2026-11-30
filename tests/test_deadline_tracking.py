"""마감 추적: 마감 빠른 순 정렬, 엘리스 행은 상태 파일에 저장하지 않음.  실행: python -m unittest discover tests"""
import datetime as dt, json, pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import bot

TODAY = dt.date(2026, 11, 30)


class T(unittest.TestCase):
    def test_deadline_order(self):                   # 오늘 마감이 먼저, 같은 날은 시각 빠른 순, 시각 없으면 맨 뒤
        rows = [{"deadline": "12/1(화) 23:00"}, {"deadline": "11/30(월)"}, {"deadline": "11/30(월) 17:00"},
                {"deadline": "11/30(월) 10:00"}]
        got = [r["deadline"] for r in sorted(rows, key=lambda r: bot.deadline_key(r, TODAY))]
        self.assertEqual(got, ["11/30(월) 10:00", "11/30(월) 17:00", "11/30(월)", "12/1(화) 23:00"])

    def test_elyes_urgent_but_not_persisted(self):   # 엘리스 마감 당일 공고가 마감임박에 오르고, 상태 파일은 JSON 으로 저장 가능
        ely = {"source": "elyes", "board_id": "elyes:x", "name": "원효루미니", "deadline": "11/30(월)",
               "ely_sched": {"apply": (dt.datetime(2026, 11, 30, 9), dt.datetime(2026, 11, 30, 18))}}
        soco = {"board_id": 1, "name": "회기역", "deadline": "11/30(월) 17:00", "url": "u"}
        st = {"tracking": []}
        urgent = bot.refresh_tracking(st, [ely, soco], TODAY)
        self.assertEqual([r["name"] for r in urgent], ["회기역", "원효루미니"])
        self.assertEqual([r["name"] for r in st["tracking"]], ["회기역"])
        json.dumps(st)


if __name__ == "__main__":
    unittest.main()
