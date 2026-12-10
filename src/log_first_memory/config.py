"""Defaults overlaid by config.json in the data directory."""
import copy
import json

from . import paths

DEFAULTS = {
    "bulk_chars": 4000,
    "promote_reads": 3,
    "promote_sessions": 2,
    "promote_window_days": 30,
    "evict_active_days": 45,
    "retire_rule_active_days": 90,
    "budget_lines": 150,
    "budget_rules": 40,
    "render_max_chars": 9000,
    "line_max_chars": 200,
    "sql_max_rows": 200,
    "sql_max_chars": 20000,
    "sql_timeout_seconds": 5,
    "read_max_events": 60,
    "dream_min_sessions": 3,
    "dream_min_hours": 24,
    "dream_max_sessions": 20,
    "dreamer_enabled": True,
    "archive_transcripts": True,
    "sources": [{"format": "claude-code"}],
    "dreamer_cmd": ["claude", "-p", "--model", "haiku", "--no-session-persistence",
                    "--tools", "Bash", "--allowedTools", "Bash(recall *)",
                    "--disallowedTools", "Agent", "mcp__*", "--permission-mode", "dontAsk",
                    "--max-turns", "120"],
}


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    try:
        with open(paths.config_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return cfg
    if isinstance(data, dict):
        cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    if not isinstance(cfg["sources"], list):
        cfg["sources"] = copy.deepcopy(DEFAULTS["sources"])
    return cfg
