# gdws on the laptop (Linux)

These steps install the workspace MCP server for the laptop's Claude Code session. They need no sudo, no open port
and no Discord secret. Every command runs as the laptop's own user. None of them waits on a prompt.

The package arrives by tailcat in `~/melee_out/inbox/gdws-laptop/`. It holds `gdws-mcp/` (the code, the units and
this file) and `SHA256SUMS`.

## 1. Check it and put it in place

```sh
cd ~/melee_out/inbox/gdws-laptop && sha256sum -c --quiet SHA256SUMS && echo SUMS-OK
mkdir -p ~/gdws && cp -r gdws-mcp/. ~/gdws/
```

## 2. Python dependencies, in a venv (Arch's system Python refuses `pip install --user`)

```sh
python3 -m venv ~/gdws/.venv
~/gdws/.venv/bin/pip install --quiet "mcp>=1.2,<2" psutil pytest
```

## 3. The machine config

```sh
mkdir -p ~/.config/gdws ~/gdws-work/scratch ~/gdws-work/worktrees ~/gdws-build/agents
cp -n ~/gdws/deploy/linux/config.laptop.toml ~/.config/gdws/config.toml
```

The config sets:
- the game checkout `~/melee_rust`, lane worktrees in `~/gdws-work/worktrees`, and gdws state in
  `~/gdws-work/scratch/gdws`;
- private cargo targets and fixed exes in `~/gdws-build/agents/<lane>`, all on /home;
- replays in `~/melee_replays`, which the janitor never deletes;
- `disk()` on the mount points `/home` and `/`;
- the native build lock with 3 heavy and 2 light slots, and `-j 12`;
- owner play off;
- `origin/rust-port` as the base and merge remote.

The coordinator lines stay commented out until the VPS deploy is approved and done.

## 4. Check it

```sh
cd ~/gdws && .venv/bin/python -m pytest tests -q          # expect all passed
.venv/bin/python ~/gdws/cli.py disk                        # /home and / with free GB
.venv/bin/python ~/gdws/gdws/buildlock.py --dir ~/gdws-work/scratch status     # FREE
```

## 5. Register the MCP server with Claude Code (user scope)

```sh
claude mcp add gdws --scope user -- ~/gdws/.venv/bin/python ~/gdws/server.py
claude mcp list                                            # gdws: ... Connected
```

gdws reads `~/.config/gdws/config.toml` by default. Adopt an existing worktree as a lane with
`lane_open(name)` when `~/gdws-work/worktrees/<name>` already exists. A new lane is
`lane_open(name, branch)`, which branches from `origin/rust-port`.

## 6. The watcher: a systemd user timer, every 5 minutes

```sh
mkdir -p ~/.config/systemd/user
cp ~/gdws/deploy/linux/gdws-watcher.service ~/gdws/deploy/linux/gdws-watcher.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now gdws-watcher.timer
systemctl --user list-timers gdws-watcher.timer --no-pager
systemctl --user start gdws-watcher.service && journalctl --user -u gdws-watcher.service -n 5 --no-pager
```

The timer runs while the user is logged in, which is how the laptop normally runs. Keeping it running after logout
would take `loginctl enable-linger`, an owner decision; it isn't needed here.

## Updating, and removing it

- **Update:** copy the new `gdws-mcp/.` over `~/gdws/`. Keep `.venv` and `~/.config/gdws/config.toml`. No restart
  is needed for the timer. Claude Code picks up the new server in its next session.
- **Remove:**
  ```sh
  systemctl --user disable --now gdws-watcher.timer
  rm ~/.config/systemd/user/gdws-watcher.service ~/.config/systemd/user/gdws-watcher.timer
  systemctl --user daemon-reload
  claude mcp remove gdws --scope user
  rm -rf ~/gdws
  ```
  `~/gdws-work` holds the lane registry and events; delete it only once no lane is open.

## Later: joining the coordinator

After the owner approves the VPS deploy (`coordinator/DEPLOY.md`), the coordinator admin creates the laptop's key.
Put it in `~/.config/gdws/coordinator.key` and run `chmod 600 ~/.config/gdws/coordinator.key`. Then uncomment
`coordinator_url` and `coordinator_key_file` in `~/.config/gdws/config.toml`. Check it with
`~/gdws/.venv/bin/python ~/gdws/cli.py machines`.
