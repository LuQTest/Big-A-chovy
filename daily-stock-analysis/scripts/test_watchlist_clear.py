"""Isolated checks for clearing the funds watchlist."""

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import network_path

with patch.object(network_path, "warm_up", return_value=[]):
    import realtime_dashboard as dashboard

import fast_track
import fund_watchlist
import runtime_paths


class WatchlistClearTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = patch.object(runtime_paths, "STATE_DIR", Path(self.temp.name))
        self.state.start()
        self.addCleanup(self.state.stop)

    def post(self, payload):
        body = json.dumps(payload).encode()
        handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
        handler.path = "/api/funds-watchlist"
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler._reject_cross_origin = lambda: False
        handler._serve_json = Mock()
        handler.do_POST()
        return handler._serve_json.call_args

    def test_clear_is_one_operation_and_add_still_works(self):
        fund_watchlist.update("600000", True, 15)
        fund_watchlist.update("000001", True, 15)
        result = self.post({"clear": True})
        self.assertEqual(result.args[0], {"codes": []})
        self.assertEqual(fund_watchlist.codes(), [])
        self.assertEqual(self.post({"code": "600000", "selected": True}).args[0],
                         {"codes": ["600000"]})

    def test_bad_clear_requests_do_not_delete(self):
        fund_watchlist.update("600000", True, 15)
        for body in ({"clear": 1}, {"clear": False},
                     {"clear": True, "code": "600000", "selected": False}):
            with self.subTest(body=body):
                self.assertEqual(self.post(body).kwargs["status"], 400)
                self.assertEqual(fund_watchlist.codes(), ["600000"])

    def test_write_failure_retains_watchlist(self):
        fund_watchlist.update("600000", True, 15)
        with patch.object(fund_watchlist, "atomic_write_text", side_effect=OSError("failed")):
            self.assertEqual(self.post({"clear": True}).kwargs["status"], 503)
        self.assertEqual(fund_watchlist.codes(), ["600000"])

    def test_clearing_empty_list_does_not_write(self):
        with patch.object(fund_watchlist, "atomic_write_text") as write:
            self.assertEqual(self.post({"clear": True}).args[0], {"codes": []})
        write.assert_not_called()

    def test_next_fast_batch_keeps_focus_but_drops_cleared_watchlist(self):
        fund_watchlist.update("600000", True, 15)
        runner = fast_track.FastTrackRunner(
            get_formal_result=lambda: {}, get_holdings=lambda: [],
            get_manual_focus=lambda: [], get_fund_watchlist=fund_watchlist.codes,
            is_enabled=lambda: True, is_trading_hours_fn=lambda: True,
        )
        now = datetime(2026, 12, 15, 10, 0, tzinfo=fast_track.TZ)
        with patch.object(fast_track, "dynamic_focus_data", return_value=(["000001"], {})), \
             patch.object(fast_track, "fetch_fast_quotes", return_value=([], "offline")) as fetch:
            runner.run_once(now=now)
            self.assertEqual(fetch.call_args.args[0], ["000001", "600000"])
            self.post({"clear": True})
            runner.run_once(now=now + timedelta(seconds=15))
            self.assertEqual(fetch.call_args.args[0], ["000001"])


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for frontend checks")
class WatchlistClearFrontendTests(unittest.TestCase):
    def test_cancel_success_failure_and_empty_list(self):
        js = r'''
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("async function clearWatchlist()");
const end = source.indexOf('byId("watchlist-clear").addEventListener', start);
if (start < 0 || end < 0) throw new Error("clear handler not found");
async function check(confirmed, response, initial) {
  const calls = [], messages = [], control = {disabled: false};
  let confirmation = 0;
  const ctx = {
    calls, messages, control,
    window: {confirm: () => { confirmation++; return confirmed; }},
    byId: () => control,
    fetch: async (...args) => { calls.push(args); return response; },
    initial,
  };
  vm.runInNewContext(`
    let watchlistBusy = false;
    let watchlistCodes = new Set(initial);
    function setWatchlist(codes) { watchlistCodes = new Set(codes); }
    function watchlistMessage(message) { messages.push(message); }
    ${source.slice(start, end)}
    this.run = clearWatchlist;
    this.state = () => [...watchlistCodes];
  `, ctx);
  await ctx.run();
  return {calls, messages, control, confirmation, state: Array.from(ctx.state())};
}
(async () => {
  const ok = {ok: true, json: async () => ({codes: []})};
  const failed = {ok: false, json: async () => ({error: "保存失败"})};
  const initial = ["600000", "000001"];
  const cancelled = await check(false, ok, initial);
  assert.equal(cancelled.calls.length, 0);
  assert.deepEqual(cancelled.state, initial);
  const cleared = await check(true, ok, initial);
  assert.equal(cleared.calls.length, 1);
  assert.equal(cleared.calls[0][0], "/api/funds-watchlist");
  assert.deepEqual(JSON.parse(cleared.calls[0][1].body), {clear: true});
  assert.deepEqual(cleared.state, []);
  assert.equal(cleared.control.disabled, true);
  const error = await check(true, failed, initial);
  assert.deepEqual(error.state, initial);
  assert.equal(error.messages[0], "保存失败");
  assert.equal(error.control.disabled, false);
  const empty = await check(true, ok, []);
  assert.equal(empty.calls.length, 0);
  assert.equal(empty.confirmation, 0);
})().catch(error => { console.error(error); process.exit(1); });
'''
        app = Path(__file__).with_name("funds_static") / "app.js"
        subprocess.run([shutil.which("node"), "-e", js, str(app)], check=True)


if __name__ == "__main__":
    unittest.main()
