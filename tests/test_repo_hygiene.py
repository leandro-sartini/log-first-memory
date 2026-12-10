"""Release check: the public repo must hold no private paths, addresses or data files."""
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME_PATH = re.compile(r"(?:/Users|/home)/([A-Za-z0-9._-]+)/")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
ALLOWED_HOME_NAMES = {"ana"}
ALLOWED_EMAIL_DOMAINS = {"noreply.github.com", "users.noreply.github.com", "anthropic.com"}
MAX_FIXTURE_BYTES = 200 * 1024


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True,
                         check=True).stdout.decode()
    return [ROOT / name for name in out.split("\0") if name and (ROOT / name).is_file()]


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def email_allowed(address: str) -> bool:
    local, _, domain = address.lower().rpartition("@")
    if domain == "anthropic.com":
        return local == "noreply"
    return domain in ALLOWED_EMAIL_DOMAINS


class RepoHygiene(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tracked_files()

    def rel(self, path: Path) -> str:
        return str(path.relative_to(ROOT))

    def test_no_real_home_paths(self):
        bad = [f"{self.rel(p)}: {m.group(0)}" for p in self.files
               for m in HOME_PATH.finditer(read_text(p))
               if m.group(1) not in ALLOWED_HOME_NAMES]
        self.assertEqual(bad, [])

    def test_no_email_addresses(self):
        bad = [f"{self.rel(p)}: {m.group(0)}" for p in self.files
               for m in EMAIL.finditer(read_text(p)) if not email_allowed(m.group(0))]
        self.assertEqual(bad, [])

    def test_no_forbidden_terms(self):
        raw = os.environ.get("LOG_FIRST_MEMORY_FORBIDDEN", "")
        terms = [t.strip().lower() for t in raw.split(",") if t.strip()]
        if not terms:
            self.skipTest("LOG_FIRST_MEMORY_FORBIDDEN is not set; private-term check skipped")
        bad = [f"{self.rel(p)}: contains a forbidden term" for p in self.files
               if any(t in read_text(p).lower() or t in self.rel(p).lower() for t in terms)]
        self.assertEqual(bad, [])

    def test_no_data_files_tracked(self):
        bad = [self.rel(p) for p in self.files if p.suffix in {".jsonl", ".db", ".gz"}]
        self.assertEqual(bad, [])

    def test_fixtures_and_tests_are_small(self):
        bad = [self.rel(p) for p in self.files
               if self.rel(p).startswith(("fixtures/", "tests/"))
               and p.stat().st_size > MAX_FIXTURE_BYTES]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
