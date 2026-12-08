import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class EmailTaskExitTests(unittest.TestCase):
    def run_spider(self, failure):
        repo = Path(__file__).resolve().parents[1]
        output = repo / "output" / "email-exit-tests"
        output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output) as directory:
            root = Path(directory)
            (root / "scrapy.cfg").write_text("[settings]\ndefault = fixture_settings\n")
            (root / "fixture_settings.py").write_text("SPIDER_MODULES = ['fixture_spider']\nLOG_LEVEL = 'ERROR'\nTWISTED_REACTOR = 'twisted.internet.asyncioreactor.AsyncioSelectorReactor'\n")
            (root / "fixture_spider.py").write_text(
                "from pathlib import Path\nfrom news.spiders.email_report import EmailReportSpider\n"
                "class FixtureSpider(EmailReportSpider):\n"
                "    name = 'email_exit_fixture'\n"
                "    def _run_email_report(self):\n"
                "        with Path('executions').open('a') as log: log.write('run\\n')\n"
                + ("        raise RuntimeError('fixture report failed before SMTP')\n" if failure else ""))
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root), str(repo / "news"))))
            env.pop("SCRAPY_SETTINGS_MODULE", None)
            result = subprocess.run([sys.executable, "-m", "scrapy", "crawl", "email_exit_fixture"],
                                    cwd=root, env=env, capture_output=True, text=True, timeout=30)
            executions = (root / "executions").read_text().splitlines()
        return result, executions

    def test_failed_report_exits_nonzero_in_actual_scrapy_cli(self):
        result, executions = self.run_spider(True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("fixture report failed before SMTP", result.stderr)
        self.assertEqual(["run"], executions)

    def test_successful_report_runs_once_and_exits_zero(self):
        result, executions = self.run_spider(False)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["run"], executions)


if __name__ == "__main__":
    unittest.main()
