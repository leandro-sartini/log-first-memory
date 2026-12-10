---
name: rules
description: Review and decide memory rule proposals. Only the user can run this.
disable-model-invocation: true
argument-hint: "[list | approve ID | reject ID | retire ID | edit ID \"text\"]"
allowed-tools: Bash(recall rules *)
---

Output of `recall rules $ARGUMENTS`:

!`"${CLAUDE_SKILL_DIR}/../../bin/recall" rules $ARGUMENTS`

Show the output above to the user as it is. Do not run any other command.
