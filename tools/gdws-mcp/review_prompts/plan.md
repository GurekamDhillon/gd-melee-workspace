Task: review of a PLAN or design document before it is built. Judge whether it will work against the real code, not whether it reads well.

Document: {{TARGET}}
The document is saved as the file {{ARTIFACT}} (read it with your file tool).
{{NOTE}}

Extra focus from the requester:
{{FOCUS}}

{{COMMON}}

Check the plan against the code it names: read those files. Look for steps that cannot work as written, missing prerequisites and ordering errors, assumptions the code or notes contradict, races and failure modes, privacy or safety rule violations, work that is already done or already rejected in the notes, scope that is too big for one step, missing tests and missing ways to know the step worked. For a finding, `file:line` may be a section of the plan plus the code location that contradicts it. End with a short ranked list of what to change in the plan, most important first.
