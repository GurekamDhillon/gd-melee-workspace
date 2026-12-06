# gdws: the workspace MCP server

The workspace rules, built into tools so agents don't have to remember them. Each rule used to live in a memory note
and in every agent brief, and agents forgot them: owner builds without `real-net`, lanes sharing a cargo target and
swapping each other's exes, firewall prompts from new exe paths, warm-pass helpers holding the GameCube adapter,
disks filling with build output nobody deleted. Nothing reacted when the owner closed the game either.

The server uses Python and the official `mcp` SDK (FastMCP) over stdio. It has no dependencies beyond `mcp` and `psutil`,
both already installed for Python 3.11 on the desktop (`python -m pip install "mcp>=1.2,<2" psutil` elsewhere).

```
tools/gdws-mcp/
  server.py     the MCP server (stdio)
  cli.py        the same tools from a shell:  python tools/gdws-mcp/cli.py disk
  watcher.py    appends events (game exited, disk low, upstream news, lane processes ending)
  gdws/         rules.py (pure rule logic), core.py (the tools), procs.py, store.py, discord.py, config.py,
                buildlock.py (the portable slot lock), coord.py (the coordinator client)
  coordinator/  the shared coordinator for several machines (coordinator.py, its unit, DEPLOY.md)
  deploy/linux/ the laptop's systemd --user watcher units, its config, INSTALL-laptop.md
  tests/        pytest against a fake root: python -m pytest tools/gdws-mcp/tests -q
```

## Machines

gdws runs on each machine with its own config. The desktop (Windows) needs none: the defaults are its layout. The
laptop (Linux) reads `~/.config/gdws/config.toml` (`deploy/linux/config.laptop.toml`; install steps in
`deploy/linux/INSTALL-laptop.md`). `gdws/config.py` lists every key and its `GDWS_*` env override.

| | desktop (Windows) | laptop (Linux) |
|---|---|---|
| game checkout | `<root>/melee` | `~/melee_rust` (`game_repo`) |
| lane build output | `<root>/_build/agents/<lane>` | `~/gdws-build/agents/<lane>` (`agents_dir`) |
| exe | `bin/melee.exe` | `bin/melee` |
| build lock | `scratch/buildlock.sh` | gdws's own slot lock (`gdws/buildlock.py`, `lock = "native"`) |
| below-normal priority | `BELOW_NORMAL_PRIORITY_CLASS` | `nice 10` |
| `disk()` | drives `C: D: E:` | mount points `/home /` |
| owner play | on | off (`owner_play = true` opts a machine in) |
| merge remote | `pub` | `origin` (the same GitHub repo) |
| watcher schedule | Task Scheduler | `systemd --user` timer, every 5 minutes |

The native lock has the same layout and semantics as `buildlock.sh`: `.cargo-build.lock[.N]` heavy slots (N =
`build_slots`, slots 2+ only with 8 GB free), `.cargo-build.lock.L1..` light slots (4 GB free), one heavy slot
per lane (`genoboss` and `genoboss-b` share), and release by the owner only. It also recovers stale slots: a holder
pid that is gone, a holder older than 12 hours, or a slot dir left without an owner file. The tests inject the
platform (`Config(platform="linux")`), so the Linux paths are tested on Windows too.

The state lives in `scratch/gdws/`, which git ignores: `lanes.json` (the registry), `events.jsonl` (append-only),
`owner-play.json`, `watch-state.json`, `gdws.log`. Each lane's build output goes in `_build/agents/<lane>/`: `target/`
(its private cargo target), `bin/melee.exe` (its fixed exe path), `runs/`, `logs/` and `jobs/`.

Memory notes are referenced by name. They are in `~/.claude/projects/E--Projects/memory/<name>.md`.

## Tools

A refusal comes back as `{"refused": "<rule and what to do>"}`. Don't work around it. If a permission gate blocks a
step, note the command and move on to the next thing (`skip-blocked-steps`).

### `build(lane, kind="agent"|"owner", features=[], wait=true, profile=null)`
Builds `melee` for an open lane.
- Uses a private `CARGO_TARGET_DIR=_build/agents/<lane>/target` (with `ALLOW_SHARED_TARGET=1`, so the game's
  `cargo_fast.sh` keeps it). Rule: `candidate-exe-own-target`.
- Runs inside `scratch/buildlock.sh run <lane>` with `-j 8`, at below-normal priority. Rules: `pc-memory-limits`,
  `owner-play-quiet-machine`.
- `kind="owner"` always uses release with `--features real-net`, whatever was asked for. Afterwards the exe is checked
  for the string `wss: needs a build with`; if it's found, the build fails and nothing is copied. Rule:
  `owner-builds-real-net`.
- `kind="agent"` defaults to `--profile fast`, which gives the same hashes as release.
- Sets `RUSTC_WRAPPER=sccache`, `SCCACHE_DIR` (`GDWS_SCCACHE_DIR`, default `C:/sccache`, never on E:) and
  `SCCACHE_CACHE_SIZE=60G`. Agent builds also link with `rust-lld` (`GDWS_AGENT_LINKER`; Windows only). Owner builds keep
  the default linker and use their own `_build/agents/<lane>/target-owner`, because changing the linker makes cargo
  rebuild every build script and everything above it.
- Refuses while the owner plays and when the workspace drive has under 20 GB free (after trimming old lane targets if it is under 60). Rule: `agent-disk-hygiene`.
- The exe is copied over the lane's fixed path `bin/melee.exe`. Returns the exe path, its size, the HEAD hash, and
  `head_in_exe`, a hint for the banner-id check.
- `wait=false` runs it as a detached job, which posts a `lane finished` event.

### `run_game(lane, scenario, args=[], net="none"|"loopback", env={}, timeout_s=900, wait=true)`
Runs the lane's `bin/melee.exe` in a fresh run dir, at below-normal priority.
- Always sets these:
  - `MELEE_INPUT=n` and `MELEE_PAD_IGNORE_ADAPTER=1` (`agent-runs-ignore-adapter`);
  - `MELEE_WINDOW_HIDDEN=1` and `MELEE_WINDOW_UNFOCUSED=1` (`no-os-input-in-tests`);
  - `MELEE_VOLUME=3` (`test-volume-3pct`);
  - `MELEE_WINDOW_TITLE="<lane> agent: <scenario>"` (`name-test-windows`).
- A caller can't override those. Extra `env` takes `MELEE_*` keys only.
- `net="none"` refuses any address in args or env. `net="loopback"` allows only 127.0.0.1, localhost and ::1, and
  refuses `--mm-real`. Rules: `firewall-prompt-loopback`, `slippi-real-network`.
- The exe path is fixed per lane, so Windows Firewall asks only once.
- Refuses in these cases:
  - while the owner plays: `owner-play.json` is active and its exe is running, or a build lock is held by `owner-play`;
  - when the machine already runs `GDWS_MAX_GAMES` (default 3) `melee*` processes;
  - when the lane has no exe yet.
- Input goes through `MELEE_PAD_SCRIPT` and similar, never OS keystrokes.

### `owner_play(action="start"|"status", launcher)`
Wraps `scratch/owner-play.sh`, which starts the game at once, then holds the build locks and idles agents' processes
until the game exits.
- Records the start in `owner-play.json` and starts the watcher. When the exe is gone, the watcher (or `status`)
  records the exit and posts a `game exited` event and a Discord line.
- Start a game only when the owner asks for one. Rule: `owner-play-quiet-machine`.

### `lanes()`, `lane_open(name, branch, base="pub/rust-port")`, `lane_close(name)`
`lanes.json` holds each lane's worktree, branch, target dir, fixed exe path, processes (with liveness) and last report.

`lane_open` creates `worktrees/<name>` from the game repo `melee/`. A new branch starts from `base`. If a worktree of
that name already exists, it is adopted. Refuses under 20 GB free.

`lane_close` handles the hand-back cleanup:
- Deletes `_build/agents/<lane>/` except its `target/` (kept while the workspace drive has at least `GDWS_DISK_KEEP_GB`,
  default 60, free; below that the target goes too), plus `build/` and `rust/target/` in the worktree, and reports the
  bytes freed.
- Removes the worktree (`git worktree remove`, never `--force`) only when `git status --porcelain` is empty and
  `git rev-list HEAD --not --remotes` is 0. Otherwise it keeps the worktree and says why.
- Refuses while the lane has live processes.
- Rules: `agent-disk-hygiene`, `merge-to-rust-port-often`.

### `disk()` and `janitor(dry_run=true, older_than_days=7)`
`disk` reports free space on C:, D: and E: (`GDWS_DRIVES`) and lists the drives under 25 GB.

`janitor` only proposes deletions, by rule:
1. the dirs of closed lanes: `_build/agents/<lane>` and `<worktree>/build` (the lane's `target/` only while the drive is
   under `GDWS_DISK_KEEP_GB` free);
1b. under `GDWS_DISK_KEEP_GB` (60) free: the oldest lane `target/` dirs first, until the drive is back over it. Lanes
   with a live process or a build lock, and targets touched in the last 30 minutes, are skipped. `build` does this by
   itself (`trim_targets`) before it checks the 20 GB stop line;
2. `_build/agents/*` dirs older than N days with no live lane. A lane counts as live when it is open in the registry,
   has a `worktrees/<name>` dir, or holds a build lock;
3. `Temp\claude\<project>\<session>` dirs older than a day. Sessions listed in `GDWS_LIVE_SESSIONS` or
   `CLAUDE_SESSION_ID` are skipped, and so is any session dir that holds a git worktree (a `.git` entry).

With `dry_run=false` it deletes only what those rules matched, and it never follows a symlink or junction. These are
never touched, and a candidate that contains any of them is kept whole:
- replays (`*.slp`, `*.slpz`, any name with "replay"), `_build/replays`, `scratch/replayset`, `scratch/replays-ext`;
- `_build/dolphin-oracle`, `_build/dolphin-peer`, sccache;
- disc images (`.iso .gcm .ciso .gcz .rvz .wbfs .wia .nkit .dol .tgc`);
- `scratch/slippiplay`, `scratch/slippi-upstream`, `scratch/gdws`, `.env*`, `melee/`, `.git`;
- worktree roots;
- anything outside the workspace other than Claude's temp session dirs.

### `merge(lane, dry_run=false, wait=true)`
Runs these steps in order and stops at the first failure:
1. `git fetch pub rust-port`. `pub/rust-port` must already be in the lane; if it isn't, run `git merge pub/rust-port`
   in the lane (a merge, never a rebase) first.
2. `cargo check -p melee --features real-net -j 8`, under the light lock.
3. `RELEASE=1 tools/rust-port/gate.sh`, under the heavy lock, with the lane's private target.
4. The WIP-commit check, using the same pattern as gate.sh.
5. The `^+.*0x` diff review, which is reported but doesn't block.
6. `git push pub HEAD:refs/heads/rust-port`.

Only fast-forward pushes: no `--force`, no `+` refspec. Rules: `owner-builds-real-net`, `merge-to-rust-port-often`,
`combined-builds`. Agents push branches; the coordinator merges.

### `events(since=null, limit=200)` and `notify(text, level="info"|"ok"|"warn"|"error")`
`events` reads `events.jsonl`. `since` takes the `next` seq from the previous call, or an ISO time. With no `since`,
it returns the last 50. Event kinds:
- `game exited`, `owner game started`;
- `lane opened`, `lane finished`, `lane merged`, `lane closed`;
- `disk low` (a drive under 25 GB);
- `upstream news` (new lines in `scratch/slippi-upstream/NEW-GAMEPLAY.txt` from `daily.sh`);
- `janitor`.

`notify` posts one line to the owner's Discord channel. File paths, player codes (`ABC#123`), user names and
`@everyone`/`@here` are removed, the line is capped at 180 characters, and `allowed_mentions` is empty. Until
`scratch/.env-discord` exists, it does nothing and logs `discord not configured` to `scratch/gdws/gdws.log`.

### With a coordinator: `queue_add`, `queue_claim`, `queue_update`, `queue_status`, `machines`
When `coordinator_url` and a key are configured, the machines share one queue, one merge lock, one lane registry
and one event stream (`coordinator/`). Then:
- `lane_open` and `lane_close` also update the shared registry. A lane name that's open on another machine is
  refused there.
- `merge` takes the coordinator's merge lock first (TTL 1 h) and releases it afterwards. **It fails closed**: no
  lock, no merge, whether the coordinator can't be reached or another machine holds the lock.
- Every event also goes to the coordinator, as text with paths and tags stripped. Local `data` stays local, except
  the lane name and a failed build's error digest (the first errors with their locations, then the log tail).
- `notify` goes through the coordinator, which holds the Discord settings. The machines need no Discord secret.
- If the coordinator can't be reached, local work goes on. Mirror updates wait in `scratch/gdws/coord-outbox.jsonl`
  and are sent in order on the next contact (the watcher's heartbeat on every pass).
- `queue_add(kind, spec, needs, weight)` enqueues a job.
- `queue_claim()` takes the oldest job this machine can run. That depends on the capabilities the admin gave the
  machine (`windows`, `iso`, `linux`) and its free heavy/light capacity. It never takes one while the owner plays.
- `queue_update(job_id, progress|finish|fail)` reports on a claimed job. If its machine sends no heartbeat for 15
  minutes, the job goes back on the queue. After 3 tries it fails.
- `machines()` lists each machine's last heartbeat, load, free disk, running jobs and capacity, and who holds the
  merge lock.

Nothing sent to the coordinator may carry player data, replays, disc data or paths with user names. The client
scrubs everything before it sends, and the server scrubs again.

### `review(target, kind, focus="")`, `review_status(id)`, `review_result(id)`: agy, the outside reviewer
Ask agy (Google Antigravity CLI; installed on the desktop only) for a code review, a risky-change review (netcode, sync,
rollback, protocol), a plan review, or to write a plan. From the desktop or, through the coordinator, from the laptop.
Models per kind are configurable (`review_models`; defaults and the Argon ban in `gdws/review.py`). At most 2 agy runs at
once. Results are in `_build/agy-reviews/<id>/`, a `review_done` event is posted, and only a risky review with a
high-severity finding pings Discord. Design, privacy rules, limits and agy's own review of the design:
`docs/review.md`. Prompts: `review_prompts/`. Coordinator update steps: `coordinator/DEPLOY.md` section 10.

## The watcher

`watcher.py` does one pass at a time. Each pass checks for:
- the owner's game exiting;
- a drive dropping under 25 GB (once per drop);
- new upstream lines;
- lane processes (background builds, merges, game runs) ending.

It runs in one of three ways:
- **Started automatically.** `owner_play(start)` and every `wait=false` tool start `watcher.py --until-idle`. It loops
  every 30 seconds and exits once no owner game or lane process is running. A pid file keeps it to one copy.
- **As a scheduled task**, for disk and upstream events with nothing running. The owner or the coordinator creates
  it; the server never creates it itself:
  ```
  schtasks /Create /TN "GD Melee - gdws watcher" /SC MINUTE /MO 5 /F /TR "\"C:\Users\<you>\AppData\Local\Programs\Python\Python311\pythonw.exe\" \"E:\Projects\Melee Workspace\tools\gdws-mcp\watcher.py\" --once"
  ```
- **By hand**: `python tools/gdws-mcp/watcher.py --once`.
- **On the laptop**: `deploy/linux/gdws-watcher.timer` runs a `--once` pass every 5 minutes as a `systemd --user`
  unit (INSTALL-laptop.md).

### How a Claude session wakes up on events
While lanes run, poll every 20 to 30 minutes and keep the last `next`:
- In a session with `/loop`:
  `/loop 25m Call the gdws events tool with since=<the last next you saw, or omit it the first time>. Act on 'game exited' (heavy work may resume), 'lane finished' (read the lane's last_report via lanes()), 'disk low' (janitor dry run, then close finished lanes), and 'upstream news' (read scratch/slippi-upstream/NEW-GAMEPLAY.txt). Stop the loop when lanes() shows no open lane with live processes.`
- Without `/loop`: after each check, schedule the next wake-up 25 minutes out (ScheduleWakeup), with the same prompt.

## Register it in Claude Code

Don't edit settings files by hand. Use one of these:

```
claude mcp add gdws --scope user -- python "E:/Projects/Melee Workspace/tools/gdws-mcp/server.py"
```

Or add this to a project `.mcp.json` in the workspace root:

```json
{
  "mcpServers": {
    "gdws": {
      "command": "python",
      "args": ["E:/Projects/Melee Workspace/tools/gdws-mcp/server.py"]
    }
  }
}
```

Environment overrides: `GDWS_ROOT`, `GDWS_TEMP_CLAUDE`, `GDWS_BASH` (Git Bash, never WSL's `System32\bash`),
`GDWS_MAX_GAMES`, `GDWS_DRIVES`, `GDWS_LIVE_SESSIONS`, and the rest listed in `gdws/config.py` (each also has a
`config.toml` key). Check that it's up with `claude mcp list`, or from a shell with
`python tools/gdws-mcp/cli.py disk`.

## Discord setup (owner, once)

1. At <https://discord.com/developers/applications>: **New Application**, named for example "GD Melee status".
2. On the **Bot** tab: **Reset Token** and copy the token. Turn **Public Bot** off. No privileged intents are needed,
   because the server only POSTs messages and never connects to the gateway.
3. On **OAuth2 → URL Generator**: pick the scope `bot` and the permissions **View Channel** and **Send Messages**.
   Open the URL and add the bot to your own server.
4. Make a private channel (for example `#melee-status`) that only you and the bot can see.
5. In Discord settings → Advanced, turn on **Developer Mode**. Right-click the channel and choose **Copy Channel ID**.
6. Create `E:\Projects\Melee Workspace\scratch\.env-discord`. It's git-ignored, because all of `/scratch/` is.
   ```
   DISCORD_BOT_TOKEN=<the token>
   DISCORD_CHANNEL_ID=<the channel id>
   ```
7. Test it: `python tools/gdws-mcp/cli.py notify "{\"text\": \"hello from gdws\"}"`. The result should say
   `"sent": true`.

To rotate the token, reset it in the portal and replace the line. Never commit this file or paste the token into a brief.

## Tests

```
python -m pytest tools/gdws-mcp/tests -q
```

The tests run against a fake root, a fake process layer and throwaway git repos: no game, no cargo, no network. They
check that:
- the janitor never matches or deletes a protected path, including through a junction;
- `kind=owner` always adds `real-net` and release, and fails when the exe carries the no-real-net string;
- `run_game` refuses during owner play, refuses above the game cap, and refuses env overrides and non-loopback
  addresses;
- `lane_close` keeps dirty or unpushed worktrees;
- `merge` refuses non-fast-forward and WIP branches and stops when a check fails;
- the push command never forces;
- the watcher posts each event once;
- `notify` does nothing when unconfigured and sanitizes when configured;
- on a simulated Linux machine (`test_linux.py`):
  - the config file and env layering, and `melee` without `.exe`;
  - the native lock: its slots, lane sharing, memory gate and stale recovery;
  - mount points in `disk()`, nice instead of a priority class, and owner play off unless opted in;
  - the janitor on the laptop's layout;
- the coordinator, in-process on 127.0.0.1 with throwaway keys (`test_coordinator.py`):
  - auth refusal (missing, wrong, revoked and rotated keys), keys stored hashed, the rate limits and the body cap;
  - claim races (two clients, exactly one wins), and capability and capacity matching;
  - requeue on heartbeat timeout, and the merge lock's TTL expiry and races;
  - the stripping of tags (`ABCD#123`), user paths and replay/disc names;
- gdws against it (`test_client.py`): the mirroring, the outbox while it's down and the in-order flush, the merge
  lock failing closed, and the queue tools across two machines.
