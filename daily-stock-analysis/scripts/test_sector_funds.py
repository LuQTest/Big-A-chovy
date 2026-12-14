import unittest
from datetime import datetime
from unittest.mock import patch

import a_share_daily_screen as screen
from fund_flow_windows import BEIJING
from sector_funds import compact, enrich, normalize


class SectorFundsTest(unittest.TestCase):
    def test_same_page_budget_and_total_drift(self):
        self.assertTrue({"f62","f66"}.issubset(screen._sector_board_params(1)["fields"].split(",")))
        rows = [{"f12": f"BK{i}", "f14":"A", "f62":0, "f66":"-"} for i in range(101)]
        with patch.object(screen, "SECTOR_BOARDS_STATUS", {}):
            for total in (101, 102):
                with patch.object(screen, "_fetch_sector_page",
                                  side_effect=[(rows[:100],101),(rows[100:],total)]) as get:
                    values = normalize(screen.fetch_sector_indices(),screen.SECTOR_BOARDS_STATUS)
                    self.assertEqual(get.call_count,2)
                    if total == 101:
                        self.assertEqual(values[0]["main"],0)
                        self.assertIsNone(values[0]["large"])
                    else:
                        self.assertEqual(values,[])

    def run_history(self, points):
        history=[]
        for t,v in points:
            stamp=datetime.fromisoformat("2026-12-14 "+t).replace(tzinfo=BEIJING).timestamp()
            stock=dict(key="1.600000",at=stamp,main=v,windows={})
            history.append(compact(dict(received_at=stamp,boards=["main"],quotes=[stock],
                sectors=[dict(code="BK1",name="A",main=v,at=stamp)])))
        data=dict(asOf=stamp,rows=[stock])
        enrich(data,history)
        return data

    def test_amounts_and_actual_span(self):
        data=self.run_history([("09:30",1),("10:00",2),("10:25:30",3),("10:27",4),("10:30",8)])
        w=data["sectors"][0]["windows"]
        self.assertEqual([w[k]["net"] for k in (180,300,1800,3600)],[4,5,6,7])
        self.assertEqual(w[300]["span_seconds"],270)
        self.assertEqual(data["rows"][0]["windows"][3600]["net"],7)

    def test_break_missing_repeat_and_reverse(self):
        data=self.run_history([("11:30",4),("13:00",None),("13:03",8)])
        self.assertEqual(len(data["sectors"][0]["points"]),2)
        self.assertIsNone(data["sectors"][0]["windows"][180])
        for t in ("10:30","10:29"):
            self.assertEqual(self.run_history([("10:30",2),(t,3)])["sectors"],[])
