import os
import shutil
import tempfile
import unittest


class TempHome(unittest.TestCase):
    """Points the data dir and the Claude config dir at temp dirs."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="lm-test-")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self.home = os.path.join(self._tmp, "home")
        self.claude_dir = os.path.join(self._tmp, "claude")
        os.makedirs(self.claude_dir)
        saved = {k: os.environ.get(k) for k in (
            "LOG_FIRST_MEMORY_HOME", "CLAUDE_CONFIG_DIR",
            "CLAUDE_CODE_SESSION_ID", "LOG_FIRST_MEMORY_DREAMER",
            "LOG_FIRST_MEMORY_TRANSCRIPTS", "CLAUDECODE")}
        self.addCleanup(self._restore, saved)
        os.environ["LOG_FIRST_MEMORY_HOME"] = self.home
        os.environ["CLAUDE_CONFIG_DIR"] = self.claude_dir
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("LOG_FIRST_MEMORY_DREAMER", None)
        os.environ.pop("LOG_FIRST_MEMORY_TRANSCRIPTS", None)
        os.environ.pop("CLAUDECODE", None)

    @staticmethod
    def _restore(saved):
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
