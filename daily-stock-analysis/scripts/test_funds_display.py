"""Check daily change and palette migration in the funds dashboard."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest


NODE = shutil.which("node")
APP = Path(__file__).with_name("funds_static") / "app.js"


@unittest.skipUnless(NODE, "Node.js is needed to test frontend display helpers")
class FundsDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = """
const fs = require("fs"), vm = require("vm");
const source = fs.readFileSync(process.argv[1], "utf8");
const section = (first, last) => {
  const start = source.indexOf(first), end = source.indexOf(last, start);
  if (start < 0 || end < 0) throw new Error("display helper not found");
  return source.slice(start, end);
};
function inspect(seed) {
  const entries = new Map(Object.entries(seed)), styles = {};
  const context = {
    localStorage: {
      getItem: key => entries.get(key) ?? null,
      setItem: (key, value) => entries.set(key, value),
    },
    palette: {querySelector: () => ({})},
    document: {documentElement: {style: {setProperty: (key, value) => styles[key] = value}}},
    number: new Intl.NumberFormat("zh-CN"),
  };
  const extra = `
    this.values = [2.35, -1.2, 0, null].map(change => {
      const value = stockChange({change});
      return {text: changeText(value), color: priceLineColor(value)};
    });
  `;
  vm.runInNewContext(
    section("const paletteKey =", "function saveColors") +
    section("const signed =", "const currentFrame =") + extra, context,
  );
  return {styles, values: context.values, entries: Object.fromEntries(entries)};
}
const legacy = {accent: "#146448", in: "#cc1234", out: "#176c50"};
console.log(JSON.stringify({
  defaults: inspect({}),
  migrated: inspect({"funds.palette.v1": JSON.stringify(legacy)}),
  custom: inspect({"funds.palette.v2": JSON.stringify(legacy)}),
}));
"""
        output = subprocess.run(
            [NODE, "-e", script, str(APP)], capture_output=True, text=True, check=True,
        )
        cls.result = json.loads(output.stdout)

    def test_up_down_flat_and_missing(self):
        self.assertEqual(self.result["defaults"]["values"], [
            {"text": "+2.35%", "color": "#a72c46"},
            {"text": "-1.20%", "color": "#176c50"},
            {"text": "0.00%", "color": "#315fa7"},
            {"text": "—", "color": "#315fa7"},
        ])

    def test_migration_preserves_custom_colors(self):
        migrated = self.result["migrated"]
        self.assertEqual(migrated["styles"]["--accent"], "#315fa7")
        self.assertEqual(migrated["styles"]["--in"], "#cc1234")
        self.assertEqual(json.loads(migrated["entries"]["funds.palette.v2"])["in"], "#cc1234")
        self.assertEqual(self.result["custom"]["styles"]["--accent"], "#146448")


if __name__ == "__main__":
    unittest.main()
