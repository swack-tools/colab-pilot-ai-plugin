import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SiteTests(unittest.TestCase):
    def test_static_site_builds_and_passes_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            build_res = subprocess.run(
                [sys.executable, "-B", str(ROOT / "site" / "build.py"), str(out)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(build_res.returncode, 0, build_res.stderr or build_res.stdout)
            self.assertTrue((out / "dashboard.html").is_file())
            check_res = subprocess.run(
                [sys.executable, "-B", str(ROOT / "site" / "check.py"), str(out)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(check_res.returncode, 0, check_res.stderr or check_res.stdout)

    def test_pages_workflow_uses_modern_main_branch_deploy(self):
        wf = (ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
        self.assertNotIn("gh-pages", wf)
        self.assertIn("branches: [main]", wf)
        self.assertIn("pull_request:", wf)
        self.assertIn("refs/heads/main", wf)
        self.assertIn("github.event_name != 'pull_request'", wf)
        self.assertIn("python3 -B site/build.py", wf)
        self.assertIn("python3 -B site/check.py", wf)
        for action in ("actions/configure-pages@", "actions/upload-pages-artifact@", "actions/deploy-pages@"):
            self.assertIn(action, wf)
        uses_lines = [ln.strip() for ln in wf.splitlines() if "uses:" in ln]
        self.assertTrue(uses_lines)
        for ln in uses_lines:
            self.assertRegex(ln, r"@[0-9a-f]{40}\b", f"Expected pinned 40-char SHA in {ln!r}")

    def test_site_js_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        res = subprocess.run(
            [node, "--check", str(ROOT / "site" / "assets" / "site.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)


if __name__ == "__main__":
    unittest.main()
