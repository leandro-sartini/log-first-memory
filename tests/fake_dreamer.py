"""Stand-in for the headless dreamer. Reads its prompt from stdin.

FAKE_DREAMER_SCRIPT: JSON file holding a list of argument lists; each runs as
`recall <args>`. FAKE_DREAMER_ENV_OUT: file that receives the guard variable.
FAKE_DREAMER_EXIT: exit code (default 0).
FAKE_DREAMER_ENVDUMP_OUT: file that receives the whole child environment as JSON.
FAKE_DREAMER_INPUT_OUT: file that receives {"argv": [...], "stdin": "..."} as JSON.
"""
import json
import os
import shutil
import subprocess
import sys


def main() -> int:
    prompt = sys.stdin.read()
    record = os.environ.get("FAKE_DREAMER_INPUT_OUT")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": sys.argv[1:], "stdin": prompt}, f)
    out = os.environ.get("FAKE_DREAMER_ENV_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(os.environ.get("LOG_FIRST_MEMORY_DREAMER", ""))
    dump = os.environ.get("FAKE_DREAMER_ENVDUMP_OUT")
    if dump:
        with open(dump, "w", encoding="utf-8") as f:
            json.dump(dict(os.environ), f)
    script = os.environ.get("FAKE_DREAMER_SCRIPT")
    if script:
        recall = shutil.which("recall")
        if recall is None:
            print("recall not on PATH", file=sys.stderr)
            return 3
        with open(script, encoding="utf-8") as f:
            commands = json.load(f)
        for args in commands:
            done = subprocess.run([recall, *args], capture_output=True, text=True)
            if done.returncode != 0:
                print(done.stderr, file=sys.stderr)
                return 4
    return int(os.environ.get("FAKE_DREAMER_EXIT", "0"))


if __name__ == "__main__":
    sys.exit(main())
