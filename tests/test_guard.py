import json
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GUARD = REPO / "hooks" / "guard-rules.sh"
DENY = {"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "deny",
    "permissionDecisionReason": "Rule changes need the user. Ask them to run "
                                "/log-first-memory:rules approve <id> (or reject, edit, retire)."}}


def run_guard(stdin: str):
    return subprocess.run(["sh", str(GUARD)], input=stdin, capture_output=True, text=True)


def bash_call(command: str) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                       "tool_input": {"command": command}})


class GuardRulesTest(unittest.TestCase):
    def test_denies_rule_changes(self):
        for command in ("recall rules approve 3",
                        'FOO=1 recall rules edit 2 "x"',
                        "/abs/path/bin/recall rules retire 1",
                        '"/abs/path/bin/recall" rules reject 4',
                        "cd /tmp && recall   rules  approve 3",
                        'sqlite3 ~/.log-first-memory/memory.db "UPDATE cache SET status=1"',
                        "python3 -c \"import sqlite3; c=sqlite3.connect('memory.db'); "
                        "c.execute('delete from cache')\"",
                        "echo INSERT | sqlite3 memory.db"):
            with self.subTest(command=command):
                p = run_guard(bash_call(command))
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(json.loads(p.stdout), DENY)

    def test_denies_agent_forged_user_events(self):
        reason = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "Only the user can add user messages to the memory log."}}
        for command in ('recall log --session s --role user "x"',
                        "CLAUDECODE=0 recall log --role=user x",
                        'env -u CLAUDECODE "$R" log --session s --role user x',
                        "recall ingest --format events-jsonl --path /tmp/x",
                        "recall ingest --format=events-jsonl",
                        "/abs/bin/recall   log --role  'user' x"):
            with self.subTest(command=command):
                p = run_guard(bash_call(command))
                self.assertEqual(json.loads(p.stdout), reason)

    def test_allows_other_log_and_ingest_use(self):
        for command in ('recall log --session s --role agent "the user said hi"',
                        "recall log --session s --role tool x",
                        "recall log --session s --role agent --agent user x",
                        "recall ingest", "recall ingest --format claude-code",
                        'recall search "role user"'):
            with self.subTest(command=command):
                p = run_guard(bash_call(command))
                self.assertEqual((p.returncode, p.stdout), (0, ""))

    def test_deny_line_is_exact(self):
        p = run_guard(bash_call("recall rules approve 3"))
        self.assertEqual(p.stdout.strip(), json.dumps(DENY, separators=(",", ":")))

    def test_allows_everything_else(self):
        for command in ("recall rules", "recall rules list --all", "recall search rules approve",
                        "ls", "recall sql 'SELECT * FROM cache'", "ls ~/.log-first-memory/memory.db"):
            with self.subTest(command=command):
                p = run_guard(bash_call(command))
                self.assertEqual((p.returncode, p.stdout), (0, ""))

    def test_never_fails(self):
        for stdin in ("", "not json at all", "\n\n"):
            with self.subTest(stdin=stdin):
                p = run_guard(stdin)
                self.assertEqual((p.returncode, p.stdout), (0, ""))

    def test_wired_in_hooks_json_and_executable_in_git(self):
        hooks = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        pre = hooks["PreToolUse"]
        self.assertEqual(len(pre), 1)
        self.assertEqual(pre[0]["matcher"], "Bash")
        cmd = pre[0]["hooks"][0]
        self.assertEqual(cmd["command"], '"${CLAUDE_PLUGIN_ROOT}"/hooks/guard-rules.sh')
        self.assertEqual((cmd["type"], cmd["timeout"]), ("command", 5))
        self.assertIn("SessionStart", hooks)
        self.assertIn("SessionEnd", hooks)
        staged = subprocess.run(["git", "ls-files", "-s", "hooks/guard-rules.sh"], cwd=REPO,
                                capture_output=True, text=True, check=True).stdout
        self.assertTrue(staged.startswith("100755"), staged)

    def test_rules_skill_is_user_only(self):
        text = (REPO / "skills" / "rules" / "SKILL.md").read_text(encoding="utf-8")
        head = text.split("---")[1]
        self.assertIn("name: rules", head)
        self.assertIn("disable-model-invocation: true", head)
        self.assertIn("allowed-tools: Bash(recall rules *)", head)
        self.assertIn('!`"${CLAUDE_SKILL_DIR}/../../bin/recall" rules $ARGUMENTS`', text)


if __name__ == "__main__":
    unittest.main()
