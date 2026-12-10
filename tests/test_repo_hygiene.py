"""Release check: the public repo must hold no private paths, addresses or data files.

The checks are plain functions over (relative path, text) pairs or (relative path, size)
pairs, so they can be tested with deliberately bad input as well as run on the repo.
"""
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME_PATH = re.compile(r"(?:/Users|/home)/([A-Za-z0-9._-]+)/")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
ALLOWED_HOME_NAMES = {"ana"}
ALLOWED_EMAIL_DOMAINS = {"noreply.github.com", "users.noreply.github.com"}
DATA_SUFFIXES = {".jsonl", ".db", ".gz"}
MAX_FIXTURE_BYTES = 200 * 1024


def email_allowed(address: str) -> bool:
    local, _, domain = address.lower().rpartition("@")
    if domain == "anthropic.com":
        return local == "noreply"
    return domain in ALLOWED_EMAIL_DOMAINS


def find_home_paths(files):
    return [f"{rel}: {m.group(0)}" for rel, text in files
            for m in HOME_PATH.finditer(text) if m.group(1) not in ALLOWED_HOME_NAMES]


def find_emails(files):
    return [f"{rel}: {m.group(0)}" for rel, text in files
            for m in EMAIL.finditer(text) if not email_allowed(m.group(0))]


def forbidden_terms() -> list[str]:
    raw = os.environ.get("LOG_FIRST_MEMORY_FORBIDDEN", "")
    return [t.strip().lower() for t in raw.split(",") if t.strip()]


def find_forbidden(files, terms):
    return [f"{rel}: contains a forbidden term" for rel, text in files
            if any(t in text.lower() or t in rel.lower() for t in terms)]


def find_data_files(names):
    return [n for n in names if Path(n).suffix in DATA_SUFFIXES]


def find_oversize(sizes):
    return [n for n, size in sizes
            if n.startswith(("fixtures/", "tests/")) and size > MAX_FIXTURE_BYTES]


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True,
                         check=True).stdout.decode()
    return [ROOT / name for name in out.split("\0") if name and (ROOT / name).is_file()]


class RepoHygiene(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.paths = tracked_files()
        cls.files = [(str(p.relative_to(ROOT)), p.read_bytes().decode("utf-8", errors="replace"))
                     for p in cls.paths]

    def test_no_real_home_paths(self):
        self.assertEqual(find_home_paths(self.files), [])

    def test_no_email_addresses(self):
        self.assertEqual(find_emails(self.files), [])

    def test_no_forbidden_terms(self):
        terms = forbidden_terms()
        if not terms:
            self.skipTest("LOG_FIRST_MEMORY_FORBIDDEN is not set; private-term check skipped")
        self.assertEqual(find_forbidden(self.files, terms), [])

    def test_no_data_files_tracked(self):
        self.assertEqual(find_data_files([r for r, _ in self.files]), [])

    def test_fixtures_and_tests_are_small(self):
        sizes = [(str(p.relative_to(ROOT)), p.stat().st_size) for p in self.paths]
        self.assertEqual(find_oversize(sizes), [])


# Bad samples are assembled at run time so this file does not trip its own checks.
USERS = "/Users" + "/"
HOME = "/home" + "/"
AT = "@"


class ChecksCatchBadInput(unittest.TestCase):
    def test_catches_users_path(self):
        self.assertEqual(len(find_home_paths([("a.md", "see " + USERS + "bob/work/x")])), 1)

    def test_catches_home_path(self):
        self.assertEqual(len(find_home_paths([("a.md", "see " + HOME + "bob/work/x")])), 1)

    def test_allows_placeholder_path(self):
        self.assertEqual(find_home_paths([("a.md", "/Users/ana/x and /home/ana/y")]), [])

    def test_catches_real_email(self):
        self.assertEqual(len(find_emails([("a.md", "mail bob" + AT + "example.com")])), 1)

    def test_catches_wrong_anthropic_address(self):
        self.assertEqual(len(find_emails([("a.md", "bob" + AT + "anthropic.com")])), 1)

    def test_allows_noreply_addresses(self):
        text = "1+ana@users.noreply.github.com x@noreply.github.com noreply@anthropic.com"
        self.assertEqual(find_emails([("a.md", text)]), [])

    def test_allows_github_handle_repo_reference(self):
        text = "/plugin marketplace add leandro-sartini/log-first-memory"
        self.assertEqual(find_emails([("a.md", text)]), [])
        self.assertEqual(find_home_paths([("a.md", text)]), [])

    def test_catches_data_file_names(self):
        names = ["x/a.jsonl", "b.db", "c.jsonl.gz", "ok.py"]
        self.assertEqual(find_data_files(names), ["x/a.jsonl", "b.db", "c.jsonl.gz"])

    def test_catches_oversize_fixture_and_test(self):
        big = MAX_FIXTURE_BYTES + 1
        sizes = [("fixtures/a.json", big), ("tests/b.txt", big), ("docs/c.md", big),
                 ("tests/d.txt", MAX_FIXTURE_BYTES)]
        self.assertEqual(find_oversize(sizes), ["fixtures/a.json", "tests/b.txt"])

    def test_catches_forbidden_term_from_environment(self):
        saved = os.environ.get("LOG_FIRST_MEMORY_FORBIDDEN")
        os.environ["LOG_FIRST_MEMORY_FORBIDDEN"] = "Acme, secretword"
        self.addCleanup(lambda: os.environ.pop("LOG_FIRST_MEMORY_FORBIDDEN", None)
                        if saved is None else os.environ.update(
                            LOG_FIRST_MEMORY_FORBIDDEN=saved))
        terms = forbidden_terms()
        self.assertEqual(terms, ["acme", "secretword"])
        files = [("a.md", "we work with ACME Corp"), ("b.md", "clean"),
                 ("secretword.txt", "clean")]
        self.assertEqual(len(find_forbidden(files, terms)), 2)


if __name__ == "__main__":
    unittest.main()
