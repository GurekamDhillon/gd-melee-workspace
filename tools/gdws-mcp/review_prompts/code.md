Task: code review of a change.

Target: {{TARGET}}
Base: {{BASE}}
{{NOTE}}
The change is saved as a diff in the file {{ARTIFACT}} (read it with your file tool; do not ask for it in a command). You may also use git show / git diff in {{CWD}} to see surrounding code.

Extra focus from the requester:
{{FOCUS}}

{{COMMON}}

Look for: logic errors, off-by-one and ordering mistakes, unchecked failure paths, wrong assumptions about callers, behaviour that differs from the retail game where the port must match it, panics and overflows, resource and thread problems, tests that do not test what they claim, and rules in the CLAUDE.md files that the change breaks.
