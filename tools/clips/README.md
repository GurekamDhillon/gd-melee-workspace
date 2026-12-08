# tools/clips: the card clip render worker

`card_clip_worker.py` renders the clips of moment cards for the site (bracket.gsd.sh staging first). It claims
jobs from the site's worker API, fetches each game's `.slp`, runs the pinned `melee.exe clip` (headless wgpu on the
NVIDIA GPU, `h264_nvenc`; the exe has no software fallback), checks the mp4 and uploads it. Python 3.11+, stdlib only.

## Rules it keeps

- **GPU + NVENC only.** No claim unless `nvidia-smi -L` lists a GPU and `ffmpeg -encoders` lists `h264_nvenc`;
  until then it advertises `caps = []`, `slots = 0` and logs why once.
- **Pinned engine.** `engine_exe` + `engine_sha256` in the config; the sha is checked at start and before every
  render. Lane builds (`worktrees/`, `_build/agents/`) are refused. The engine id sent to the site is
  `engine_sha256[:12]` (a `not_exact` clip is retried once per new engine).
- **Owner first.** While `scratch/.light-run.lock/owner` reads `owner-play` (or the lock dir exists and `owner` is
  unreadable) it claims nothing; a running render is killed (process tree) and the job handed back as `paused`.
  Everything runs at below-normal priority, with no console window, inside a Windows job object that kills
  any render (and its ffmpeg) when the worker exits; the exe's `.partial/*.part` leftovers are deleted.
- **Exe env.** `MELEE_VOLUME=3`, `MELEE_PAD_IGNORE_ADAPTER=1`, `MELEE_WINDOW_TITLE="clip-worker <build> moment <id>"`,
  `MELEE_OWNER_PLAY_LOCK`, `MELEE_FFMPEG` (the checked ffmpeg). The clip's sound is the engine's capture of the
  mix, which the master volume does not scale; every clip's loudest sample must be above -40 dB or it is not uploaded.
- **Clip check.** h264, 1280x720, 60/1, an audio stream, at most 8.05 s, audible. Command:
  `clip --iso ISO --replay R --from F --to T --size 1280x720 --fps 60 --codec h264 --music off --out O`.
- **Secrets.** The ISO path (from `.env` `GW_ISO_VANILLA`) goes only to the local exe; it is never sent and is
  scrubbed from `work_dir/last-render.log`. The worker key is read from `key_file` and never printed.
- **Leases.** Heartbeat every 30 s (lease 120 s). A job the server reports `lost` is killed with no `fail` sent; a
  409 on upload is the same. A duplicate upload (200 `duplicate: true`) counts as done. The local `.slp` and mp4
  are deleted after every outcome. Under 20 GB free on the work disk it claims nothing.

## Run it

1. Copy `worker.example.toml` to `scratch/clips/worker.toml`; put the key (`cw_…`, issued with the site's admin
   CLI) alone in the file `key_file` names.
2. Preflight, no network: `python tools/clips/card_clip_worker.py --config scratch/clips/worker.toml --check`
3. Start: `pythonw tools/clips/card_clip_worker.py --config scratch/clips/worker.toml` (as a logon scheduled task
   for unattended use). Log: `<work_dir>/worker.log`.
4. Tell the coordinator the desktop can render: `python3 coordinator.py machine set-caps desktop --caps <existing>,gpu,nvenc`.

One local clip, nothing sent anywhere (the same command, env and check as a job):

    python tools/clips/card_clip_worker.py --config scratch/clips/worker.toml --render-local GAME.slp --from 1880 --to 2060 --out scratch/clips/test/one.mp4

## Tests

`python -m pytest tools/clips -q` (fakes for HTTP, processes and ffmpeg). One test encodes a synthetic test
pattern (`fake_clip_exe.py`: ffmpeg `testsrc` + a sine, `h264_nvenc`) through the real check; it is skipped
without an NVIDIA GPU. No game footage is rendered by the tests.
