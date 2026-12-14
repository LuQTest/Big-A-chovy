"""Check the funds dashboard's Eastmoney stock links without network requests."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest


NODE = shutil.which("node")
APP = Path(__file__).with_name("funds_static") / "app.js"


@unittest.skipUnless(NODE, "Node.js is needed to test the frontend link helper")
class FundsEastmoneyLinksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = """
const fs = require("fs"), vm = require("vm");
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("const escapeHTML =");
const end = source.indexOf("const quoteFor =", start);
if (start < 0 || end < 0) throw new Error("link helper not found");
const context = {};
vm.runInNewContext(source.slice(start, end) + `
  this.urls = ["600000", "601899", "688001", "689009", "000001", "002001",
               "300750", "301001", "920001", "60000", "600000<bad"]
    .map(eastmoneyStockUrl);
  this.link = renderEastmoneyLink("600000", "<img>");
  this.invalid = renderEastmoneyLink("600000<bad");
`, context);
console.log(JSON.stringify(context));
"""
        output = subprocess.run(
            [NODE, "-e", script, str(APP)], capture_output=True, text=True, check=True,
        )
        cls.result = json.loads(output.stdout)

    def test_supported_boards_use_the_correct_eastmoney_pages(self):
        self.assertEqual(self.result["urls"], [
            "https://quote.eastmoney.com/sh600000.html",
            "https://quote.eastmoney.com/sh601899.html",
            "https://quote.eastmoney.com/kcb/688001.html",
            "https://quote.eastmoney.com/kcb/689009.html",
            "https://quote.eastmoney.com/sz000001.html",
            "https://quote.eastmoney.com/sz002001.html",
            "https://quote.eastmoney.com/sz300750.html",
            "https://quote.eastmoney.com/sz301001.html",
            "", "", "",
        ])

    def test_links_open_safely_and_escape_invalid_input(self):
        link = self.result["link"]
        self.assertIn('target="_blank"', link)
        self.assertIn('rel="noopener noreferrer"', link)
        self.assertIn("&lt;img&gt;", link)
        self.assertNotIn("<img>", link)
        self.assertNotIn("<a ", self.result["invalid"])


if __name__ == "__main__":
    unittest.main()
