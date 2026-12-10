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

if printf '%s' "$input" | grep -Eq 'recall[\\"'"'"']*[[:space:]]+rules[[:space:]]+(approve|edit|reject|retire)'; then
    deny
fi
if printf '%s' "$input" | grep -Fq 'memory.db' &&
    printf '%s' "$input" | grep -Eiq 'sqlite3|UPDATE|INSERT|DELETE'; then
    deny
fi
exit 0
