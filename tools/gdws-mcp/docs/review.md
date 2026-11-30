# agy review: a shared review and plan-writing service in gdws

Status: design, v1 (reviewed by agy before coding; see "Design review" at the end).

agy (the Google Antigravity CLI, installed on the desktop only) is our outside reviewer and plan writer. Any session
(a desktop agent or a laptop lane) can ask for a review or a plan; the desktop runs agy; the answer comes back to
whoever asked. The laptop never runs agy.

## Tools

`review(target, kind, focus="")` returns a request id at once. `review_status(id)` and `review_result(id)` follow it.
The same three exist in the CLI (`cli.py review '{...}'`) and as MCP tools in `server.py`.

`kind`:

| kind | what agy does | models (config `review_models`) |
|---|---|---|
| `code` | reviews a diff | gemini-4-hydrogen-xhigh |
| `risky` | reviews a diff for netcode, sync, rollback, protocol; two runs | gemini-4-hydrogen-xhigh and gemini-4-carbon-high |
| `plan` | reviews a plan or doc file | gemini-4-neon-xhigh |
| `write-plan` | writes a plan from a brief (`focus` is the brief) | gemini-4-carbon-high |

Gemini 4 Argon is removed on 2026-11-30. Any model id containing `argon` is refused at config load and again before a
run, so a config typo cannot bring it back. `carbon-high` is the strongest carbon tier that exists (`agy models`).

`target`:

- a branch name: reviewed as the diff `merge-base(base, branch)..branch`, `base` = config `review_base` (default
  `default_base`, i.e. `pub/rust-port`). If that diff is empty because the branch is already merged (its tip is in
  base), the worker reviews the tip commit and says so in the result. Pass a range for more.
- a commit range `A..B` (or `A...B`).
- a file path, for `plan` / `write-plan` / `code`: a path on the worker (workspace-relative or absolute).
- `branch:path`, a file as committed on a branch. This is the form a laptop must use: the desktop cannot see the
  laptop's disk, so a laptop's plan doc has to be pushed first. A bare path from a machine that is not the worker
  (coordinator mode, no `review` capability) is refused with that advice.
- `write-plan` takes no target needed: pass `target="-"` (or any short label); the brief is `focus`.

## Where it runs

**Without a coordinator**: the request is a directory `_build/agy-reviews/<id>/` on this machine
(`request.json`, `status.json`). `review()` spawns a detached `cli.py review_run <id>` at once. It refuses when agy
is not installed here.

**With a coordinator**: `review()` enqueues a job `kind=review`, `needs=["review"]`, `weight=light`, spec
`{target, kind, focus_lines, requester}`. The id is `rv<job id>`. Only a machine whose `capabilities` include `review`
claims it, through `review_work()`, called from the watcher pass (every 5 minutes, or every 30 s while the watcher
loops) and straight after `review()` on a capable machine. `review_work` spawns one detached `cli.py review_run` per
claimed job. If the coordinator is down, a capable machine runs the request locally; a laptop is refused.

The coordinator needs these changes (this branch carries them; deploy steps are in `coordinator/DEPLOY.md`):

1. `POST /v1/jobs/claim` takes an optional `kind`, filtered in SQL (so 200 queued builds cannot starve a review).
   **Without it a desktop worker would claim builds and merges that are not its to run.** The other direction is
   closed too: a claim that does not ask for `kind=review` never receives a review job. The worker also reads
   `GET /v1/health`, which lists `features` (`claim-kind`, `review-result`), and does not claim at all against a
   coordinator that lacks `claim-kind`; `review()` refuses up front against one that lacks `review-result`.
2. A job of kind `review` may carry a bigger spec (8 KB, brief as lines) and a bigger result (12 KB, `digest` as lines).
   Everything else keeps its caps. The coordinator scrubs every string to 300 characters and one line, so long
   text travels as a list of lines (at most 28 lines of 280 characters).
3. `machine set-caps <name> --caps ...` so the desktop can be given `review` without editing the database.

The full text is always on the worker's disk; through the coordinator a laptop gets the digest only (the top ~5 KB:
findings are ordered highest severity first). That is enough for a review. A `write-plan` is longer than that, so the
laptop's lane should ask the desktop session to relay the plan, or read it from the desktop's disk over the file route.
File targets travel workspace-relative (the coordinator scrubs absolute paths to `<path>`).

## Limits

At most 2 agy runs at once, machine-wide, across all requests and all processes: two slot files in
`<state>/agy-slots/` created with exclusive-create, holding pid and start time. A slot whose pid is dead, or that is
older than the run timeout plus 10 minutes, is taken over. A `risky` request needs two slots (its two runs go in
parallel when both are free). Runs wait for a slot (poll every 5 s). `agy` runs at below-normal priority.

## A run

The runner (`review_run <id>`), per request:

1. Resolve the target. Branch/range: look in the game repo (`melee/`), then the workspace repo; try the ref as given,
   `pub/<ref>`, `origin/<ref>`. Find the worktree that has the branch checked out (`git worktree list --porcelain`) and
   use it as cwd, else the repo. A file target uses the workspace root as cwd.
2. Write the artefact into the run dir: `diff.patch` (branch/range; `git diff --binary` is not used; text only) or
   `target/<name>` (file). The prompt names that path. The diff excludes secret and protected paths (below).
3. Build the prompt from `review_prompts/<kind>.md` + `_common.md`.
4. Run, per model, from the cwd:

   ```
   agy -p "<prompt>" --model <id> --settings '<json>' --output-format stream-json --print-timeout 1800s
       > <run dir>/<model>.jsonl 2> <run dir>/<model>.err
   ```

   with the settings JSON exactly:
   `{"permissions":{"allow":["command(git diff)","command(git log)","command(git show)","command(git status)","command(git grep)","command(rg)","command(grep)","command(regex:git (diff|log|show|status|grep)( .*)?)"]}}`.
   Never `--mode plan`, never `--dangerously-skip-permissions`; a test asserts both are absent. The argument list is
   passed without a shell, so no quoting is involved.
5. Extract the text: the stream's `result` event (`result.response`, `status` SUCCESS), else the `text_delta`s of the
   final `agent_response` step, concatenated. (Earlier `agent_response` steps are the model narrating its tool use,
   which is why only the last step's text is used.) Write `result.md` (one section per model) and `result.json`
   (state, models, counts, digest, timings).
6. Count severities from the line `SEVERITY-SUMMARY: high=N medium=N low=N` that every code/risky/plan prompt demands;
   if it is missing, count `Severity: <level>` lines.
7. State: `done`, `incomplete` or `failed`.
   - `incomplete`: stderr or the output carries agy's soft-denial message ("a tool required the ... permission that
     headless mode cannot prompt for, so it was auto-denied"), or a tool step in the stream has a permission error,
     or the stream has no final text. The text is kept but is marked as not trustworthy.
   - `failed`: agy missing, non-zero exit with no text, timeout, target unresolvable, nothing extractable.
8. Post the event `review_done` (level ok / warn / error) with one short line, e.g.
   `review rv12 (risky, port/waitbox): done, high=0 medium=2 low=1`. With a coordinator, finish or fail the job with
   `{state, models, high, medium, low, digest}`.
9. Discord: only a `risky` review whose result has high > 0 and state `done` or `incomplete`, as
   `notify(..., "action")`: one line with the id and count, no paths, no text from the review. Nothing else alerts.

`review_status(id)`: state, kind, target, models, per-run state, started/ended, where the result is.
`review_result(id)`: the full text on the machine that ran it; elsewhere the `digest` (the top of the findings,
highest severity first, 28 lines) and the name of the machine that holds the rest.

## Privacy

- The prompt never carries user.json contents, secrets, player tags or disc data. `focus` is passed through a
  filter: player codes (`ABC#123`) become `<code>`, and a brief that contains a secret-looking token (`gdws_...`
  keys, `DISCORD_*=`, bearer tokens, private-key headers) is refused. (The words `user.json` or `.env` are allowed in a
  brief: they are file names, not contents; refusing them would block briefs about the privacy rules.)
- The diff goes into a file, not the prompt, and is filtered: `git diff` is run with pathspec excludes for
  `user.json`, `.env*`, `scratch/.env*`, replays (`*.slp *.slpz`) and disc images (`.iso .gcm .ciso .gcz .rvz .wbfs
  .wia .nkit .dol .tgc`). The remaining text is scanned for the same secret patterns; a hit refuses the review
  (it names the pattern, never the value).
- Every prompt tells agy not to open those files either. agy can read the repo (it must, to review), so this is a
  stated rule, not a sandbox.
- The coordinator only ever sees: target string, kind, brief, counts and the digest, scrubbed by the client and the
  server (paths, tags, replay/disc names removed).

## Config (`config.py`, each also `GDWS_*`)

`agy` (path; default `%LOCALAPPDATA%/agy/bin/agy` on Windows, `which agy` elsewhere), `review_models` (table by kind;
env `GDWS_REVIEW_MODELS` as JSON), `review_base`, `review_dir` (default `<root>/_build/agy-reviews`), `review_max_runs`
(2), `review_timeout_s` (1800), `capabilities` (add `review` on the desktop; also on the coordinator).

## Files

`gdws/review.py` (pure parts: target parsing, model selection, prompt building, stream extraction, severity,
soft-denial detection, secret filter, slot pool; and the `Reviewer`), `review_prompts/*.md`, Workspace methods and MCP
tools, `cli.py`/`watcher.py` hooks, coordinator changes, `tests/test_review.py`.

## Design review

Run by hand before coding, as the spec asks: `gemini-4-neon-xhigh`, kind `plan`, on the first version of this note
(result: `_build/agy-reviews/design-review/result.md`; it was written while the code was half done, so it also
reviewed my edits in progress). 10 high, 7 medium, 2 low. What was real and what changed:

| agy finding | verdict | change |
|---|---|---|
| 1 coordinator scrub destroys absolute file targets; lists cut at 32; non-ASCII grows 6x in JSON | real | file targets travel workspace-relative (absolute outside the workspace is refused); brief max 24 lines of 280 ASCII characters; digest is ASCII-folded and capped at 5500 characters |
| 2 a generic `queue_claim()` could steal review jobs; `LIMIT 200` starves by-kind claims; an old coordinator hangs a laptop's request | real | review jobs are only handed to a claim that asks for `kind=review`; the kind filter is in the SQL; `review()` checks the `review-result` feature first |
| 3 requeue after a 15 min silence runs a second runner in the same dir; a failed claim stays claimed | partly | the runner posts progress every 2 minutes (that refreshes `last_seen`); `_adopt` skips a job whose first runner is alive; any worker error after a claim fails the job |
| 4 no `GET /v1/jobs/<id>` | accepted limit | status scans the newest 500 jobs; older ids answer "unknown". Not worth a new route |
| 5 risky deadlock, slot TOCTOU | no deadlock (a run takes a slot only to run, never holds one while waiting); TOCTOU real | pool operations are under a cross-process file lock; release checks the owner token |
| 6 file targets bypass the filters; nested/upper-case `.env`; digest not scanned; agy inherits secrets | partly real | (file targets were already filtered; the note did not say so.) `icase` pathspec excludes; digest lines that look like secrets are removed; agy's environment drops `GDWS_COORDINATOR*`, `DISCORD_*`, `YOUGAME*` |
| 7 Windows: git decodes as cp1252; console window; prompt length | real | own git helper with utf-8 and replacement; `NO_WINDOW`; a prompt over 20000 characters is refused |
| 8 stale local branch wins over the laptop's push; workspace repo has no `pub/rust-port` | real | a request from another machine fetches and prefers `pub/`; base candidates include `origin-ws/master` and `master` |
| 9 allow list is not strictly read-only; reading outside cwd may soft-deny | accepted | the allow list is the owner's proven one and is kept exactly; read_file works outside cwd in every recorded run. Soft denials are detected and mark the review incomplete |
| 10 Argon not enforced at config load; max runs unbounded; no `review` cap by default | real / accepted | `review_models` rejects argon and bad ids at load, `review_max_runs` is clamped to 1..2; the desktop needs `capabilities` to include `review` (deploy step) |
| 11 `write_json` temp name | not real here | status writes are under a lock |
| 12 denial phrase quoted in a review's text | real | the text is checked only when it is short (the whole message), stderr and tool-error steps always |
| 13 refusing the words `user.json` / `.env` | real | allowed in briefs |
| 14 write-plan unusable through a digest | accepted | documented; full text stays on the desktop |
| 15 local fallback ids | already handled | ids are validated by regex and carry a random suffix |
| 16 owner play / disk guard in local mode | real | `review()` runs the disk guard; `work()` waits while the owner plays |
| 17 `set-caps` default | real | `--caps` is required for `set-caps` |
| 18, 19 outbox race; ordering | not changed | existing behaviour |

Not done, noted: no retention policy for `_build/agy-reviews/` (the janitor does not touch `_build/`, delete old run
dirs by hand); `pid_alive` treats AccessDenied as dead (existing behaviour in `procs.py`).
