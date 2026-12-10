#!/bin/sh
# PreToolUse guard for the Bash tool: stops the agent from deciding rules or editing the
# database by hand. It is a guard against an agent being talked into it, not a sandbox.
# It must never fail, so every error path ends in a silent exit 0.
set +e

input=$(cat 2>/dev/null | tr '\n' ' ')

deny() {
    printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Rule changes need the user. Ask them to run /log-first-memory:rules approve <id> (or reject, edit, retire)."}}'
    exit 0
}

deny_user_events() {
    printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Only the user can add user messages to the memory log."}}'
    exit 0
}

# The command name may be a literal recall or a shell variable holding its path.
sep='(\\[tn]|[[:space:]]|["'"'"'\\])+'
if printf '%s' "$input" | grep -Eq "(recall|\\\$\\{?[A-Za-z_][A-Za-z0-9_]*\\}?)${sep}rules${sep}(approve|edit|reject|retire)"; then
    deny
fi
# Only the user adds user messages: no logging --role user, no ingesting neutral files.
name="(recall|\\\$\{?[A-Za-z_][A-Za-z0-9_]*\}?)"
eq='(\\[tn]|[[:space:]]|["'"'"'\\=])+'
if printf '%s' "$input" | grep -Eq "${name}${sep}log([^A-Za-z0-9_-].*)?--role${eq}user([^A-Za-z0-9_-]|$)"; then
    deny_user_events
fi
if printf '%s' "$input" | grep -Eq "${name}${sep}ingest([^A-Za-z0-9_-].*)?--format${eq}events-jsonl"; then
    deny_user_events
fi
if printf '%s' "$input" | grep -Fq 'memory.db' &&
    printf '%s' "$input" | grep -Eiq 'sqlite3|UPDATE|INSERT|DELETE'; then
    deny
fi
exit 0
