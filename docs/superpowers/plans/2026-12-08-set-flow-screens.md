# Set-flow screens Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the set flow's text panel lines with the melee.rs look: a strike board over the stage select, a set strip and lock-in stamps on the character select, intro and set-over cards, and a connection panel. Your own moves show at once and are confirmed or rolled back by the site.

**Architecture:** The pure model lives in `melee_modes` beside `slippi_proc.rs`. It covers flow → screens, optimistic moves, the set log and the view models, and it reads the `PROC` / `LADDER` / `ONLINE` host cells and returns plain structs. The drawing is a harness-owned native layer in `melee`, made like `settings_overlay.rs`. It draws through the gd-ui host renderer (`melee_modhost::ui::cmd::Batch` over `melee_gx::ui::Atlas`), into the UI mods' batch when there is one and into its own otherwise. Disc art (fighter icons and portraits, stage icons, previews and name plates) is decoded from the player's disc into host memory at boot. It is never written anywhere.

**Tech Stack:** Rust (workspace `rust/`), gd-ui host renderer (wgpu), the existing `fighter_art` disc decoder, the menu pipeline (`menu/pipeline/setflow/setflow.py`) as the look reference.

**Spec:** `docs/superpowers/specs/2026-12-08-set-flow-screens-design.md` (approved by the owner on Dec 8, including "Calls made after the builder check"). Mockups: `menu/out_setflow/`. Placeholder strings: `menu/out_setflow/strings.txt`.

## Preconditions

- **The g2lock lane is merged into rust-port first.** It brings the game-number-keyed procedure (`ready_stale`, `LOCK_ENV` `set:rev:game:won`), no local set-over projection, the re-dial after a drop (`select_drop` → `Rejoin`) and Z clearing the error (`mid_set_keys` `cleared`). The lane is `worktrees/g2lock`, branch `port/g2lock`. Check with `git merge-base --is-ancestor <g2lock head> pub/rust-port` before `lane_open`. Until then, do not start: every task builds on those paths.
- Lane: `gdws lane_open(name="setflow", branch="port/setflow")`, base `pub/rust-port`. All paths below are relative to `worktrees/setflow/` unless they start with `menu/` or `docs/` (workspace repo).

## Decisions made in this plan

- **No results screen between games (coordinator's call, Dec 8).** Today games 1 and 2 skip the results screen and only the set's last game shows it. That stays: the set intro card (Task 11) shows the score before the next game, so a results screen would repeat it. Nothing in this plan adds or removes a results screen.
- **Confirm step, no START lock and no unlock (owner, Dec 8).** This replaces both "START locks, START again unlocks" and the 333 ms grace. Nothing is held back, and nothing is sent before the player confirms.
  - **Character select:** picking a fighter puts a "LOCK IN? (A) confirm · (B) back" plate on your door. A sends the lock-in (ladder set) or the declaration (guided bracket set) at once, and the LOCKED IN stamp drops. B returns to choosing. START does nothing in the set flows.
  - **Strike board (strike, ban, pick):** A on a stage shows a faint preview slash and the same plate. A again sends the move at once (optimistic), and the slash slams on. B cancels.
  - **Double tap:** a second A within `DOUBLE_TAP_FRAMES` counts as the confirm, even on the CSS, where the first A's pick may land a frame or two later.
  - Plain Slippi Direct (no procedure) keeps today's START.

## UI audit defects → tasks

The audit is `scratch/uiaudit/REPORT.md` (Dec 8, rust-port `71012cf7e`), with its screenshots in that folder. **The g2lock lane closes #2, #6 and both flow problems** (the loser's "Error 0-1", and the set-over result), so those are preconditions here. The rest:

| defect | what | removed by |
|---|---|---|
| #1 | the score drawn over the select's header (`LADDER_SCORE_X`) | Task 10 (the set strip carries the score), Task 13 (`L_SCORE` blank for set flows) |
| #3 | struck/banned stages hoverable; the frame lands on an empty slot with the wrong name | Task 9 (`board_nav` skips tiles that are not open on my step; no name or frame for them) |
| #4 | the stage-select strip has no panel, runs over the frame, open tiles at vanilla slots | Task 9 (the board replaces the strip) |
| #5 | the stale 0-0 ticker on the stage select and the results | Task 7 (the settings ticker's set score is hidden while the layer's strip is up, and for the set's last results) |
| #7 | set-over layout: unlabelled floating name, indented lines | Task 11 (set-over card) |
| #8 | the Z prompt changes within one set | Task 13 (one prompt in every set state: `S::HoldZToLeave`) |
| #9 | a long name runs into the NEXT SCREEN frame in the sign-in panel | Task 3 (`fit_name`), applied in the strip and cards and in `slippi_online.rs:364-384` (Task 13) |
| #10 | mixed glyphs on status lines; the board's timeout note carried to the select | Task 13 (text lines retired for set flows; notes only on the screen they belong to) |
| #11 | the opponent named two ways (code vs tag) | Task 3 (`opp_name`, the one source), used by every piece and by Task 13 for the remaining text |
| #12 | the FPS/ping readout lingers ~0.5 s after a fight | Task 14 |
| #13 | the error text is small at 720p and worded unlike Unranked's | Task 13 (in set flows the error is drawn in the connection panel's look at readable size; wording from the table and the same as Unranked's) |
| #14 | uneven line steps / gaps on the stage-select strip | Task 9 (the board's fixed layout) |
| #15 | missed turns and "left N" never shown; the timer sits at 0:00 for 3 s or more on a timed-out turn | Task 3 (`missed` into `Proc`; `secs <= 0` → `Turn::TimeUp`), Task 9 (drawn) |
| #16 | the "User" box empty on the ladder select | Task 14 |
| #17 | the Ladder row's description wording | not here: it needs the owner's wording OK (outside the set screens) |

## Execution rules (every task)

- Build and run through gdws only: `build(lane="setflow")`, `run_game(lane="setflow", scenario=..., net="loopback")`. Never use raw `cargo build` or a bare `melee.exe`. Agent runs get no OS input (use `MELEE_PAD_SCRIPT`), volume 3, and a titled hidden window from `run_game`.
- Unit tests: `cargo test -p <crate> --lib <filter> -j 8` from `worktrees/setflow/rust` with `CARGO_TARGET_DIR=E:/Projects/Melee Workspace/_build/agents/setflow/target`. Run one cargo at a time (PC memory limits; gdws has no test tool).
- **Logic is TDD from the start**: flow → screens, optimistic pending and rollback, never acting on a projection, the confirm step, the set log. **The look is iterated live**: change → `build` → demo run → tell the owner "reload now" → he judges. Look tests (layout fits, 4:3 safety, shots) are written only after he says a screen looks right.
- **Every player-facing string comes from `setflow_strings.rs`.** Swapping in the owner's approved wording is a change to that one file.
- **Check every screen at 4 sizes:** 1280x720 and 1920x1080, each in widescreen and 4:3. Use before/after zoomed crops for visual fixes.
- Commit per task in the lane. Push the branch only, never with force. **One gated merge** at the end (Task 14): `merge(lane="setflow")`, no `dry_run`.
- Delete the lane's build output on hand-back (agent disk hygiene).

## Global Constraints

- You coral `#ff5a36` (face `#b33a1e`); opponent bone `#e9edf5` with dark text (one variable); neutral steel `#3a4250`; strike slash `#e0262f` at 32°; plates skewed -14° (Broadcast look). Surfaces as in `site.css`.
- Type: Barlow Condensed 700 for display, Hasklig for numbers and tags (both OFL, from `menu/Barlow/`, `menu/Hasklug/`).
- No Nintendo art in either repo. Icons, portraits, stage icons, previews and the name plate are decoded from the player's disc at runtime and never written to disk, logs or fixtures. Nothing comes from m-ex packs or Slippi. Where decoding fails, draw a flat frame with the two letters and the words DISC ART.
- Our pieces are generated or procedural, with no traced or sampled pixels.
- No change to gameplay, netplay, the procedure's rules, the Slippi protocol or the site. The site stays the referee.
- No frame over 16 ms from the UI. The layer draws nothing outside the online CSS/SSS scenes (never in a fight). Disc art decoding happens at boot or on screen entry (tens of ms allowed).
- Everything essential sits inside the 4:3 area of a 16:9 frame.
- Every motion is ≤ 250 ms, and input is never locked during one.
- **Never act on a projection.** A set ends and a game starts only on the site's word for that game number. The optimistic view is presentation only.
- Plain Slippi Direct with no procedure, and the ladder's queue select, are unchanged.

## Review Focus

1. **The select is entered mid-procedure** (a relaunch, a rejoin, a strike made before the screen opened). The set log has not seen the order. Expect existing strikes listed in pool order with "who" from the site, and no invented order. Test: `set_log_mid_entry_uses_pool_order` (Task 3).
2. **A 409 refusal or a newer rev arrives in the same tick as my move, or the answer never comes.** Expect a single rollback with one shake and no loop. After 300 frames the move rolls back. Tests: `refusal_rolls_back_once`, `overdue_rolls_back` (Task 2).
3. **The opponent drops while my strike is pending.** Expect the connection panel over the board. The pending move settles by the site's word, never by the drop. Test: `drop_keeps_pending_until_site` (Task 2) and `conn_over_board` (Task 4).
4. **A disc whose `MnSlMap` cannot be decoded** (m-ex, a modded or missing archive). Expect DISC ART frames for the stage tiles, no panic, and no file written. Test: `stage_art_bad_archive_falls_back` (Task 6).
5. **The site bumps the rev of the game just played, or the card is up when the game number moves.** Expect the set-over card to keep "waiting for the result" until the site's verdict, and the intro card never to show a score the site has not counted. Tests: `over_card_waits_for_verdict`, `intro_score_is_sites` (Task 4).

---

### Task 1: Strings table and flow → screens mapping

**Files:**
- Create: `rust/melee_modes/src/tu/setflow_strings.rs`
- Create: `rust/melee_modes/src/tu/setflow.rs`
- Modify: `rust/melee_modes/src/tu/mod.rs` (declare both)

**Interfaces:**
- Produces:
  - `pub enum S { YourStrike, Left, StrikingNow, Strikes, You, Opponent, Strike, Undo, IsStriking, WaitingFor, YourPick, Counterpick, Game, BanPick, Won, Banned, PickingNow, Ban, WonHere, Pick, LockedIn, Choosing, LockIn, LockInQ, Confirm, Back, NextLoserPicks, IfNeeded, SetOver, Wins, Continue, Connection, SetPaused, Disconnected, Reconnecting, HoldZToLeave, LeavingForfeits, WaitingForResult, DiscArt, ContinueOnSite, ForfeitSet, AForfeitBBack }`
  - `pub fn s(k: S) -> &'static str`
  - `pub enum Flow { Off, Guided, Ladder, Fallback, Pending }`
  - `pub struct Screens { pub board: bool, pub strip: bool, pub stamps: bool, pub cards: bool, pub panel: bool, pub plate: bool, pub text_panel: bool }`
  - `pub fn flow_of(o: &Online, lad: &Ladder, p: &Proc, prev: Flow) -> Flow`
  - `pub fn screens(f: Flow) -> Screens`

- [ ] **Step 1: Write the failing tests** (`setflow.rs` `#[cfg(test)]`)

```rust
#[test] fn every_string_is_set() { for k in S::ALL { assert!(!s(k).is_empty(), "{k:?}"); } }
#[test] fn flow_mapping() {
    let set = Ladder { on: true, mid_set: true, ..Default::default() };
    let direct = Online { mode: so::MODE_DIRECT, conn: CONN_SUCCESS, ..online() };
    let g = Proc { front: PF_GUIDED, ..Default::default() };
    assert_eq!(flow_of(&direct, &set, &g, Flow::Off), Flow::Guided);
    assert_eq!(flow_of(&direct, &Ladder { random_stage: true, ..set }, &Proc::default(), Flow::Off), Flow::Ladder);
    assert_eq!(flow_of(&direct, &set, &Proc { front: PF_FALLBACK, ..g }, Flow::Off), Flow::Fallback);
    assert_eq!(flow_of(&direct, &set, &Proc { front: PF_PENDING, ..g }, Flow::Off), Flow::Pending);
    assert_eq!(flow_of(&direct, &Ladder::default(), &Proc::default(), Flow::Off), Flow::Off, "plain Direct unchanged");
    let queue = Online { mode: so::MODE_RANKED, ..direct };
    assert_eq!(flow_of(&queue, &Ladder { on: true, ..Default::default() }, &Proc::default(), Flow::Off), Flow::Off, "queue select unchanged");
    // LP_OVER / LP_REJOIN keep the set's flow (mid_set may be false by then)
    let over = Ladder { on: true, phase: LP_OVER, ..Default::default() };
    assert_eq!(flow_of(&direct, &over, &Proc::default(), Flow::Guided), Flow::Guided);
}
#[test] fn screens_per_flow() {
    let g = screens(Flow::Guided);
    assert!(g.board && g.strip && g.stamps && g.cards && g.panel && !g.plate && !g.text_panel);
    let l = screens(Flow::Ladder);
    assert!(!l.board && l.strip && l.stamps && l.cards && l.panel && !l.text_panel);
    let f = screens(Flow::Fallback);
    assert!(!f.board && f.strip && f.plate && f.panel && !f.stamps && !f.text_panel);
    let p = screens(Flow::Pending);
    assert!(!p.board && p.strip && p.panel && !p.text_panel);
    assert_eq!(screens(Flow::Off), Screens { text_panel: true, ..Screens::default() });
}
```

- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_modes --lib setflow`. Expected: compile errors (the items are not defined).
- [ ] **Step 3: Implement.** `setflow_strings.rs` holds one `const TABLE: [(S, &str); N]` with the `strings.txt` placeholders verbatim, plus `S::ALL`. The confirm plate's strings (`LockInQ` "LOCK IN?", `Confirm` "confirm", `Back` "back") are the coordinator's Dec 8 words; the A and B button letters are drawn as key caps (`nodes::key_cap`), not as circled glyphs the fonts lack. The table has no UNLOCK: the confirm step replaced it. Any other line not in `strings.txt` (`WaitingForResult`, `DiscArt`, `ContinueOnSite`, `ForfeitSet`, `AForfeitBBack`) takes today's text from `css_lines` / `panel_lines_set` where one exists ("Continue on melee.rs", "Forfeit set?", "A Forfeit  B Back"); otherwise it takes the spec's words. A file-top comment says the table is the one place for player-facing wording, awaiting the owner's approval. `flow_of` order: `!lad.on || o.mode == MODE_RANKED` → Off. `lad.phase` in `{LP_OVER, LP_REJOIN}` with `prev != Off` → `prev`. `!lad.mid_set` → Off. `lad.random_stage` → Ladder. `p.front`: GUIDED → Guided, FALLBACK → Fallback, PENDING → Pending, OFF → Ladder (a bracket set without a procedure: the game owns the lock-in).
- [ ] **Step 4: Run the tests and confirm they pass.** Same command. Expected: 3 passed.
- [ ] **Step 5: Commit.** `git commit -m "setflow: strings table and flow-to-screens mapping"`

### Task 2: Confirm step, optimistic moves (pending, confirm, rollback) and the projection guard

**Files:**
- Create: `rust/melee_modes/src/tu/setflow_opt.rs`
- Create: `rust/melee_modes/src/tu/setflow_confirm.rs`
- Modify: `rust/melee_modes/src/tu/slippi_css.rs` (`inputs`: call `opt_note` where a `ProcReq` is written, which from Task 10 is the confirm), `rust/melee_modes/src/tu/slippi_proc.rs` (`sss_a`: the same, from Task 9 called only on the confirm)

**Interfaces:**
- Consumes: `Proc`, `ProcReq`, `StageTile`, `TL_*`, `PS_*` (slippi_proc.rs).
- Produces:
  - `pub const OPT_OVERDUE_FRAMES: u16 = 300;` (mirrors `ladder_ranked::SENT_FRAMES`) and `pub const SHAKE_FRAMES: u16 = 15;` (250 ms)
  - `pub struct Optimism { pub mv: Option<ProcReq>, pub base_rev: u32, pub game_no: u8, pub frames: u16, pub shake: u16, pub shake_id: u16 }` (Default, Copy)
  - `pub enum Settle { Idle, Pending, Confirmed, RolledBack }`
  - `pub fn opt_note(o: &mut Optimism, r: ProcReq, p: &Proc)`: records the move with `p.rev` and `p.game_no`.
  - `pub fn opt_tick(o: &mut Optimism, p: &Proc) -> Settle`
  - `pub struct Shown(Proc)`. It has no public field and no accessor that returns `&Proc`: only the view-model functions in `setflow_view.rs` (same parent module, `pub(super)` access) read it.
  - `pub fn project(p: &Proc, o: &Optimism) -> Shown`
  - `pub static OPT: HostCell<Optimism>` (a new `melee_hoststate::SELECT_OPT` slot, the same as `SELECT_PROC`)
  - In `setflow_confirm.rs`:
    - `pub const DOUBLE_TAP_FRAMES: u16 = 8;`
    - `pub struct Confirm<T: Copy + PartialEq> { pub ask: Option<T>, pub a_window: u16, pub a_extra: bool }` (Default)
    - `pub enum ConfirmAct<T> { None, Ask(T), Send(T), Cancel }`
    - `pub fn confirm_step<T: Copy + PartialEq>(c: &mut Confirm<T>, offer: Option<T>, auto_ask: bool, a: bool, b: bool) -> ConfirmAct<T>`
  - Inputs and result:
    - `offer` is what this frame could confirm. On the CSS it is the door's fighter while my lock-in or declaration is not out yet. On the board it is the hovered open tile on my step with nothing pending.
    - `auto_ask` is true on the CSS (the pick itself asks) and false on the board (A asks).
    - `Send` is the only result that may write a lock-in, a `ProcReq` or `opt_note`.

- [ ] **Step 1: Write the failing tests.** The confirm tests go in `setflow_confirm.rs`. `run` feeds `(offer, a, b)` per frame and returns every `ConfirmAct` that is not `None`:

```rust
fn sends<T: Copy + PartialEq>(v: &[ConfirmAct<T>]) -> usize { v.iter().filter(|x| matches!(x, ConfirmAct::Send(_))).count() }
#[test] fn first_a_sends_nothing() {
    let v = run(false, &[(Some(31), true, false), (Some(31), false, false), (Some(31), false, false)]);
    assert_eq!(v, [ConfirmAct::Ask(31)]); assert_eq!(sends(&v), 0);
    let css = run(true, &[(None, true, false), (Some(20u8), false, false)]); // the pick's A, then the fighter lands
    assert_eq!(css, [ConfirmAct::Ask(20)]);
}
#[test] fn a_then_a_sends_exactly_one() {
    let v = run(false, &[(Some(31), true, false), (Some(31), false, false), (Some(31), true, false), (None, true, false), (None, true, false)]);
    assert_eq!(sends(&v), 1); assert!(v.contains(&ConfirmAct::Send(31)));
}
#[test] fn a_then_b_sends_nothing() {
    let v = run(false, &[(Some(31), true, false), (Some(31), false, true), (Some(31), false, false), (Some(31), false, false)]);
    assert_eq!(v, [ConfirmAct::Ask(31), ConfirmAct::Cancel]); assert_eq!(sends(&v), 0);
    let css = run(true, &[(Some(20u8), false, false), (Some(20), false, true), (None, false, false)]);
    assert_eq!(sends(&css), 0, "B returns to choosing");
}
#[test] fn double_tap_sends_one() {
    // board: A, A two frames apart
    let v = run(false, &[(Some(31), true, false), (Some(31), false, false), (Some(31), true, false), (None, false, false)]);
    assert_eq!(sends(&v), 1);
    // CSS: both A's land before the picked fighter shows (the pick lands late): the second counts as the confirm
    let css = run(true, &[(None, true, false), (None, false, false), (None, true, false), (Some(20u8), false, false), (None, false, false)]);
    assert_eq!(sends(&css), 1);
    // a second A after DOUBLE_TAP_FRAMES is a fresh press, not a confirm
    let mut late = vec![(None, true, false)]; late.extend(std::iter::repeat((None, false, false)).take(DOUBLE_TAP_FRAMES as usize));
    late.push((None, true, false)); late.push((Some(20u8), false, false));
    assert_eq!(sends(&run(true, &late)), 0);
}
#[test] fn moving_off_the_offer_cancels() {
    let v = run(false, &[(Some(31), true, false), (Some(32), false, false), (Some(32), true, false)]);
    assert_eq!(v, [ConfirmAct::Ask(31), ConfirmAct::Cancel, ConfirmAct::Ask(32)]);
}
```

Then the optimism tests (`setflow_opt.rs`):

```rust
fn strike_proc() -> Proc { /* PF_GUIDED, PH_PROCEDURE, PS_STRIKE, mine, rev 10, game 1, tiles all TL_OPEN with ONLINE_STAGES ids */ }
#[test] fn pending_shows_at_once() {
    let p = strike_proc(); let mut o = Optimism::default();
    opt_note(&mut o, ProcReq::Stage { id: 31 }, &p);
    assert_eq!(opt_tick(&mut o, &p), Settle::Pending);
    let sh = project(&p, &o);
    assert_eq!(view_tile(&sh, 31).look, TL_STRUCK); assert!(view_tile(&sh, 31).by_me && view_tile(&sh, 31).pending);
}
#[test] fn confirmed_when_site_shows_it() {
    let p = strike_proc(); let mut o = Optimism::default(); opt_note(&mut o, ProcReq::Stage { id: 31 }, &p);
    let mut q = p; q.rev = 11; q.stages[4] = StageTile { id: 31, look: TL_STRUCK, by_me: true, by_org: false };
    assert_eq!(opt_tick(&mut o, &q), Settle::Confirmed); assert!(o.mv.is_none() && o.shake == 0);
}
#[test] fn refusal_rolls_back_once() {
    let p = strike_proc(); let mut o = Optimism::default(); opt_note(&mut o, ProcReq::Stage { id: 31 }, &p);
    let q = Proc { rev: 11, ..p }; // the site moved on without my strike (a 409's state)
    assert_eq!(opt_tick(&mut o, &q), Settle::RolledBack); assert_eq!(o.shake, SHAKE_FRAMES); assert_eq!(o.shake_id, 31);
    assert_eq!(opt_tick(&mut o, &q), Settle::Idle, "no second rollback");
    assert_eq!(view_tile(&project(&q, &o), 31).look, TL_OPEN);
}
#[test] fn overdue_rolls_back() {
    let p = strike_proc(); let mut o = Optimism::default(); opt_note(&mut o, ProcReq::Stage { id: 31 }, &p);
    for _ in 0..OPT_OVERDUE_FRAMES - 1 { assert_eq!(opt_tick(&mut o, &p), Settle::Pending); }
    assert_eq!(opt_tick(&mut o, &p), Settle::RolledBack);
}
#[test] fn drop_keeps_pending_until_site() {
    let p = strike_proc(); let mut o = Optimism::default(); opt_note(&mut o, ProcReq::Stage { id: 31 }, &p);
    let rj = Proc { phase: PH_REJOIN, ..p }; // same rev: the set waits, nothing settled
    assert_eq!(opt_tick(&mut o, &rj), Settle::Pending);
}
#[test] fn game_change_or_front_change_drops_silently() {
    let p = strike_proc(); let mut o = Optimism::default(); opt_note(&mut o, ProcReq::Stage { id: 31 }, &p);
    assert_eq!(opt_tick(&mut o, &Proc { front: PF_FALLBACK, ..p }), Settle::Idle); assert_eq!(o.shake, 0);
}
#[test] fn declare_pending_then_confirmed() {
    let p = Proc { step: PS_CHAR, ..strike_proc() }; let mut o = Optimism::default();
    opt_note(&mut o, ProcReq::Declare { ck: 20, color: 1 }, &p);
    assert!(stamp_mine(&project(&p, &o)).pending);
    let q = Proc { rev: 11, my_char: Some(20), ..p };
    assert_eq!(opt_tick(&mut o, &q), Settle::Confirmed);
}
/// Never act on a projection: the decisions read the site's Proc only.
#[test] fn decisions_ignore_the_projection() {
    let p = Proc { step: PS_CHAR, ..strike_proc() }; let mut o = Optimism::default();
    opt_note(&mut o, ProcReq::Declare { ck: 20, color: 1 }, &p);
    let _shown = project(&p, &o);
    assert_eq!(guided_css(&p, 0, true, 20, 1, true, false), CssAct::None, "no lock-in on an optimistic declaration");
    let last = Proc { step: PS_STRIKE, left: 1, ..strike_proc() }; let mut o2 = Optimism::default();
    opt_note(&mut o2, ProcReq::Stage { id: 31 }, &last);
    assert!(!sss_leave(&last, FLASH_FRAMES), "the board stays until the site ends the step");
}
```

(`view_tile` and `stamp_mine` are `pub(super)` helpers of `setflow_view.rs`. Until Task 3 exists, declare them in `setflow_opt.rs` under `#[cfg(test)]` and move them in Task 3.)

- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_modes --lib setflow_opt` and `... setflow_confirm`. Expected: compile errors.
- [ ] **Step 3: Implement.** `opt_tick` order: no move → `Idle`, after decrementing `shake`. `p.front != PF_GUIDED || p.game_no != o.game_no` → clear the move, `Idle`. `p.rev != o.base_rev`: the site shows the move (stage tile `by_me` with look in `{TL_STRUCK, TL_BANNED, TL_CHOSEN}` for a stage move; `my_char == Some(ck)` for a declaration) → `Confirmed`; otherwise → `RolledBack` with `shake = SHAKE_FRAMES` and `shake_id` = the stage id (0 for a declaration). Same rev → `frames += 1`; `frames >= OPT_OVERDUE_FRAMES` → `RolledBack`. `project` copies the Proc and overlays the pending move: a strike or ban becomes `TL_STRUCK`/`TL_BANNED`, `by_me`, with a pending flag that `Shown` carries beside the Proc; a pick becomes `TL_CHOSEN`; a declaration sets `my_char`. In `slippi_css::inputs` (the `CssAct::Req` arm) and in `slippi_proc::sss_a`, call `OPT.with(|o| opt_note(o, r, &pr))` next to the existing `PROC.with(... req = r ...)`. Do not change any existing decision function. `confirm_step`:
  - A `b` or an `offer` that differs from `ask` → `Cancel`. An `a` while asking → `Send`.
  - With no ask: `offer` appearing with `auto_ask`, or an `a` with `offer` and not `auto_ask` → `Ask`.
  - An `a` with no ask opens `a_window = DOUBLE_TAP_FRAMES`. A further `a` inside the window sets `a_extra`. An `Ask` entered while `a_extra` is set is a `Send` at once (the double tap).
- [ ] **Step 4: Run the tests, then the whole `slippi_proc` / `slippi_css` suites.** `cargo test -p melee_modes --lib slippi_`, `... setflow_opt` and `... setflow_confirm`. Expected: all pass, and the existing tests are unchanged.
- [ ] **Step 5: Commit.** `git commit -m "setflow: confirm step (A/A, A/B, double tap); optimistic moves with site confirm/rollback; decisions never read the projection"`

### Task 3: Set log and view models

**Files:**
- Create: `rust/melee_modes/src/tu/setflow_view.rs`
- Modify: `rust/melee_modes/src/tu/slippi_proc.rs` (add `pub set: i64` to `Proc`), `rust/melee/src/ladder_proc.rs` (`to_cell` writes `set: st.set_id`), `rust/melee_modes/src/tu/slippi_css.rs` (add `pub verdict: bool` to `Ladder`), `rust/melee/src/ladder_ranked.rs` (set `verdict` where `LP_OVER`'s `line2` is written from the site's counted answer; false otherwise)

**Interfaces:**
- Consumes: Task 1 `Flow`, `S`; Task 2 `Shown`, `Optimism`.
- Produces:
  - `pub struct SetLog { pub set: i64, pub order: [(u16, u8 /*0 me 1 opp 2 org*/, u8 /*PS_STRIKE|PS_BAN*/); 12], pub n: u8, pub order_known: bool, pub games: [Option<u16>; 5], pub last_rev: u32 }`
  - `pub fn log_observe(l: &mut SetLog, p: &Proc)`
  - `pub struct Strip { pub head_event: Text<32>, pub best_of: u8, pub game_no: u8, pub me: Text<32>, pub opp: Text<32>, pub score: [u8; 2] }`
  - `pub fn strip(lad: &Ladder, sh: &Shown, me: &str) -> Strip`. The score comes from `Proc.score` in a guided set and from `lad.wins` otherwise.
  - `pub struct TileView { pub id: u16, pub look: u8, pub by: u8, pub pending: bool, pub hover_me: bool, pub shake: u16 }`
  - `pub struct BoardView { pub mine: bool, pub turn: S, pub left: u8, pub secs: i16, pub tiles: [TileView; 6], pub n: usize, pub log: [(u16, u8, u8); 12], pub log_n: u8, pub hovered: u16, pub game_no: u8 }`
  - `pub fn board(sh: &Shown, o: &Optimism, log: &SetLog, hover: usize) -> BoardView`
  - `pub enum Stamp { None, Choosing, Locked { pending: bool } }`
  - `pub fn css(flow: Flow, on: &Online, sh: &Shown) -> [Stamp; 2]` (`[me, opponent]`)
  - `pub enum Card { None, Intro { game_no: u8, score: [u8; 2], games: [Option<u16>; 5] }, Over { won: Option<bool>, score: [u8; 2], games: [Option<u16>; 5] } }`
  - `pub fn card(flow: Flow, lad: &Ladder, sh: &Shown, log: &SetLog, intro_frames: u16) -> Card`
  - `pub struct ConnView { pub me_dropped: bool, pub secs: i16, pub total: i16, pub forfeit_line: bool, pub hold: u16 }`
  - `pub fn conn(flow: Flow, on: &Online, lad: &Ladder, sh: &Shown) -> Option<ConnView>`
  - `pub const INTRO_FRAMES: u16 = 90;` (1.5 s)
  - `pub fn opp_name(lad: &Ladder, on: &Online) -> Text<32>`: the site's display name, else the connect code, else `S::Opponent`. This is the one source for every set-flow piece (audit #11).
  - `pub fn fit_name(s: &str, max_chars: usize) -> Text<32>`: cuts at a character boundary and ends with `…` when cut (audit #9).
  - `Proc` gains `pub missed: [u8; 2]` (written by `ladder_proc::to_cell` from `ProcState.missed`). `BoardView` gains `pub missed: [u8; 2]` and `pub time_up: bool`, which is `secs <= 0` on a timed step (audit #15).

- [ ] **Step 1: Write the failing tests**

```rust
#[test] fn set_log_orders_as_seen() { /* rev 10 all open; rev 11 FD struck by me; rev 12 PS struck by opp -> order [(32,0,PS_STRIKE),(3,1,PS_STRIKE)], order_known */ }
#[test] fn set_log_mid_entry_uses_pool_order() { /* first observe already has 28 (me) and 2 (opp) struck -> order in ONLINE_STAGES order [2,28], order_known == false */ }
#[test] fn set_log_resets_on_new_set() { /* p.set changes -> n == 0, games all None */ }
#[test] fn set_log_records_game_stage() { /* PH_READY with chosen Some(8), game_no 2 -> games[1] == Some(8) */ }
#[test] fn board_turn_and_timer() {
    let b = board(&shown(strike_proc_left(1, 24)), &Optimism::default(), &SetLog::default(), 0);
    assert!(b.mine); assert_eq!((b.turn, b.left, b.secs), (S::YourStrike, 1, 24));
    let t = board(&shown(Proc { mine: false, ..strike_proc_left(2, 17) }), &Optimism::default(), &SetLog::default(), 0);
    assert_eq!(t.turn, S::IsStriking);
    let g2 = board(&shown(Proc { game_no: 2, step: PS_PICK, ..strike_proc_left(1, 28) }), &Optimism::default(), &SetLog::default(), 0);
    assert_eq!(g2.turn, S::YourPick);
}
#[test] fn board_missed_and_time_up() {
    let b = board(&shown(Proc { missed: [1, 0], secs: 0, ..strike_proc_left(1, 0) }), &Optimism::default(), &SetLog::default(), 0);
    assert_eq!(b.missed, [1, 0]); assert!(b.time_up, "0:00 is shown as time up, never a frozen timer");
}
#[test] fn one_name_and_fit() {
    let lad = Ladder { on: true, name: "Kestrel".into(), code: "KEST#123".into(), ..Default::default() };
    assert_eq!(opp_name(&lad, &online()).as_str(), "Kestrel");
    assert_eq!(opp_name(&Ladder { name: "".into(), ..lad }, &online()).as_str(), "KEST#123");
    assert_eq!(fit_name("Averyveryverylongtagname", 12).as_str(), "Averyveryve…");
    assert_eq!(fit_name("Zest", 12).as_str(), "Zest");
}
#[test] fn board_lays_out_n_tiles() { /* 6 legal stages -> n == 6; TL_OUT tiles are not laid out */ }
#[test] fn stamps() {
    // guided: confirmed my_char -> Locked{pending:false}; optimistic -> Locked{pending:true}; opponent: Choosing until opp declaration is in (Proc opp_char or Char::Hidden known by step), then Locked
    // ladder: o.local_ready -> Locked{pending: !o.accepted && lock not yet sent}; o.remote_ready / theirs_in -> opponent Locked
}
#[test] fn over_card_waits_for_verdict() {
    let over = Ladder { on: true, phase: LP_OVER, wins: [2, 1], verdict: false, ..Default::default() };
    assert!(matches!(card(Flow::Guided, &over, &shown(Proc::default()), &SetLog::default(), 0), Card::Over { won: None, .. }));
    let counted = Ladder { verdict: true, ..over };
    assert!(matches!(card(Flow::Guided, &counted, &shown(Proc::default()), &SetLog::default(), 0), Card::Over { won: Some(true), .. }));
}
#[test] fn intro_score_is_sites() {
    // game_no 2, Proc.score [1,0] -> Intro{score:[1,0]}; game_no 1 -> Card::None; intro_frames >= INTRO_FRAMES -> Card::None
    // a Proc that is PF_PENDING (stale ready of the game just played) -> Card::None (never a projected score)
}
#[test] fn conn_panel() {
    // PH_REJOIN, rejoin_me false, rejoin_secs 12 -> Some{me_dropped:false, secs:12}; rejoin_me true -> me_dropped
    // ladder LP_REJOIN with lad.secs -> secs from lad.secs; forfeit_line only for Flow::Ladder (hold Z asks "Forfeit set?" there today)
    // Flow::Off -> None
}
```

Write each commented test in full with the values stated, in the style of the first tests.

- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_modes --lib setflow_view`. Expected: compile errors.
- [ ] **Step 3: Implement** the functions above. `log_observe` compares `p.stages` against the tiles it has already logged. On the first observe of a set with tiles already struck, it adds them in `ONLINE_STAGES` order and sets `order_known = false`. The opponent's `Choosing → Locked` in a guided set follows the site only: `opp_char.is_some()`, or the character step no longer waiting on them. The conn panel's `total` is the first `rejoin_secs` seen for this wait (kept in the view caller; pass it in through `ConnView` from Task 7's layer state).
- [ ] **Step 4: Run** `setflow_view`, `setflow_opt`, `slippi_` and `cargo test -p melee --lib ladder_`. Expected: all pass.
- [ ] **Step 5: Commit.** `git commit -m "setflow: set log and view models (board, stamps, cards, connection)"`

### Task 4: Cross-screen precedence

**Files:**
- Modify: `rust/melee_modes/src/tu/setflow_view.rs`

**Interfaces:**
- Produces: `pub enum Top { None, Board, Css, Intro, Over, Conn, Plate }` and `pub fn top(flow: Flow, on_sss: bool, sh: &Shown, card: &Card, conn: &Option<ConnView>) -> [Top; 3]` (the layers to draw, back to front).

- [ ] **Step 1: Write the failing tests:** `conn_over_board` (PH_REJOIN on the SSS → `[Board, Conn, None]`), `intro_over_css` (game 2 on the CSS → `[Css, Intro, None]`), `over_alone` (LP_OVER → `[Over, None, None]`), `fallback_plate` (Fallback on the CSS → `[Plate, None, None]`), `off_draws_nothing`.
- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_modes --lib setflow_view::tests::conn_over_board` etc. Expected: compile errors.
- [ ] **Step 3: Implement `top`.**
- [ ] **Step 4: Run them to see them pass.**
- [ ] **Step 5: Commit.** `git commit -m "setflow: layer precedence"`

### Task 5: Broadcast faces in the UI host (Barlow Condensed 700, Hasklig)

**Files:**
- Add: `rust/melee_gx/assets/fonts/BarlowCondensed-Bold.ttf`, `Hasklig-Bold.otf` (subset), and their OFL texts
- Modify: `rust/melee_gx/src/ui_font.rs` (`FACE_BROADCAST = 6`, `FACE_TAG = 7`, `N_FACES = 8`), `rust/melee_modhost/src/ui/cmd.rs` (`TEXT_BROADCAST = 1 << 13`, `TEXT_TAG = 1 << 14`, handled in `style()` like `TEXT_DISPLAY`), `tools/rust-port/fonts/subset_fonts.py` (the two new faces)

**Interfaces:**
- Produces: the style bits `TEXT_BROADCAST`, `TEXT_TAG` for `Batch::text(role)`.

- [ ] **Step 1: Write the failing test** in the `melee_modhost` ui tests: `broadcast_faces()` asserts `style(TEXT_BROADCAST).face == FACE_BROADCAST && !style(TEXT_BROADCAST).upper` and `style(TEXT_TAG).face == FACE_TAG`, and that `Atlas::measure("YOUR STRIKE", style(TEXT_BROADCAST)) > 0.0`.
- [ ] **Step 2: Run it to see it fail.** `cargo test -p melee_modhost --lib broadcast_faces`. Expected: compile error.
- [ ] **Step 3: Subset the fonts and add them.** Copy the fonts from the workspace's `menu/Barlow/BarlowCondensed-Bold.ttf` and the Hasklig Bold (use upstream Hasklig, not the Nerd Font patch, if `menu/Hasklug/` only has Nerd builds; it is OFL either way). Subset them with `subset_fonts.py` to the fixed glyph set. Extend `FONT_FILES` and `style()`.
- [ ] **Step 4: Run** `cargo test -p melee_modhost --lib` and `cargo test -p melee_gx --lib ui_font`. Expected: pass. Check the atlas build time on boot in the `build` log (`ui atlas built in N ms`, or add that line): it must stay under 50 ms more than before.
- [ ] **Step 5: Commit.** `git commit -m "ui fonts: Barlow Condensed Bold and Hasklig faces (OFL) for the broadcast look"`

### Task 6: Stage disc art (icons, previews, name plates)

**Files:**
- Create: `rust/melee_engine/src/stage_art.rs` (modelled on `fighter_art.rs`)
- Create: `rust/melee_modhost/src/ui/stage_art.rs` (modelled on `ui/fighter_art.rs`: `Pic`, `set`, `get`)
- Modify: `rust/melee_engine/src/lib.rs`, and the boot call next to `fighter_art::build` (grep `fighter_art::build`)

**Interfaces:**
- Produces:
  - `pub struct StageArt { pub id: u16, pub icon: Option<Pic>, pub preview: Option<Pic>, pub name: Option<Pic> }`
  - `melee_modhost::ui::stage_art::{set(Vec<StageArt>), get(id: u16, which: i32 /*0 icon 1 preview 2 name*/) -> Option<Pic>}`
  - `melee_engine::stage_art::build(ids: &[u16]) -> Vec<StageArt>`, called once at boot with `ONLINE_STAGES`

- [ ] **Step 1: Write the failing tests:** `stage_art_bad_archive_falls_back` (an invented, non-HSD byte buffer → every entry is `None`, with no panic), and `stage_art_writes_nothing`. The second test runs `build` with `MELEE_SHOT_DIR`/the cwd set to a temp dir and asserts the dir stays empty. **No disc bytes in any fixture.**
- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_engine --lib stage_art`.
- [ ] **Step 3: Implement.** Read `MnSlMap` from the mounted disc (a mod's copy when one overrides it), decode it with the engine's archive decoder into host memory, and walk the descriptors with the same rules as `mnStageSel_PcArtIcon` / `mnStageSel_PcArtName` (`melee_modes/src/tu/mnstagesel.rs:5116-5275`). Previews come from the preview model's texture animation, by stage. No game object or game heap is touched. Log the counts only, never any pixels or names from the disc.
- [ ] **Step 4: Run the tests, then a boot.** `build(lane="setflow")`, then `run_game(lane="setflow", scenario="stage art boot", env={"MELEE_LOG_STAGE_ART":"1"})`. Expected: the log line `stage art: 6 icons, 6 previews, 6 names in N ms` with N < 50.
- [ ] **Step 5: Commit.** `git commit -m "stage art: disc icons, previews and name plates decoded at boot (memory only)"`

### Task 7: The native set-flow layer, its demo and its shots

**Files:**
- Create: `rust/melee/src/setflow/mod.rs` (`SetFlowLayer`), `rust/melee/src/setflow/look.rs` (colours, shear, slash angle, the 4:3 band helper), `rust/melee/src/setflow/demo.rs`
- Modify: `rust/melee/src/main.rs` (mod), `rust/melee/src/retail_flow.rs` (the `match (self.ui, self.settings)` at ~1266 and the own-frame branch at ~2135)

**Interfaces:**
- Consumes: Tasks 1-4 (`flow_of`, `screens`, `top`, view models, `OPT`), Task 5 style bits, Task 6 and `fighter_art` pictures.
- Produces:
  - `pub struct SetFlowLayer { flow: Flow, log: SetLog, hover: usize, intro_frames: u16, conn_total: i16, art: ArtCache, own: Option<(Batch, Atlas)> }`
  - `pub fn tick(&mut self, scene: u8)`: once per logic tick, on the game thread. It reads the host cells, runs `opt_tick` and `log_observe`, and does nothing outside the online CSS/SSS.
  - `pub fn draw(&mut self, b: &mut Batch, a: &Atlas)`
  - `pub fn own_frame(&mut self) -> Option<(&UiFrame, &mut Atlas)>`
  - `pub fn active(&self) -> bool`
  - `pub fn raster(frame: &UiFrame, a: &Atlas, w: u32, h: u32) -> Vec<u8>` (generalise `settings_overlay::raster` to take the size, and keep its callers)
  - Demo: `MELEE_SETFLOW_DEMO=01..08`. It is compiled out with `real-net`, the same as `MELEE_NP_TEST_FEATURES`. The fixture writes `PROC`/`LADDER`/`ONLINE` to the mockup's state every tick. Shots: `MELEE_SETFLOW_SHOT=<path>` with `MELEE_SETFLOW_SHOT_SIZE=1280x720|1920x1080` and `MELEE_SETFLOW_SHOT_ASPECT=wide|4:3`.

- [ ] **Step 1: Write the failing tests** (`melee/src/setflow/mod.rs`):
  - `inactive_outside_online_select`: scene ids of a fight, the main menu and the queue select → `active() == false`, and `draw` emits 0 quads.
  - `layers_share_one_batch`: the settings overlay and the set-flow layer drawn into one `Batch` give one frame, with the settings quads after ours.
  - `demo_off_in_real_net` (`#[cfg(feature = "real-net")]`): the env var is ignored.
  - `ticker_score_hidden_under_strip` (audit #5): with the layer's strip up, or on the set's last results, the settings overlay's ladder ticker (`settings_overlay.rs:700-711`, fed by `retail_flow.rs:1506-1511`) draws no set score. Add `Overlay::set_ticker_score_hidden(bool)`, called from `SetFlowLayer::tick`.
- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee --lib setflow`.
- [ ] **Step 3: Implement the layer skeleton.** It draws only the 4:3 band outline and the strip placeholder. Wire it into `retail_flow`: with UI mods, `present_with(|b, a| { setflow.draw(b, a); settings.draw(b, a) })`; without them, one own batch that both draw into. Give the layer the `SlowSpan` frameprof guard the UI present already has.
- [ ] **Step 4: Run the tests, then the demo.** Run the tests. Then `build`, and for each demo `run_game(lane="setflow", scenario="setflow demo 01 shot", env={"MELEE_SETFLOW_DEMO":"01","MELEE_SETFLOW_SHOT":"<run dir>/01.png","MELEE_SETFLOW_SHOT_SIZE":"1280x720","MELEE_SETFLOW_SHOT_ASPECT":"wide"})`. Expected: the PNG exists and the band outline sits on the 4:3 area.
- [ ] **Step 5: Commit.** `git commit -m "setflow: native layer in the UI present, demo fixtures, shots"`

### Task 8: Motion vocabulary

**Files:**
- Create: `rust/melee/src/setflow/motion.rs`

**Interfaces:**
- Produces: `pub enum Motion { Slash, BannerSweep, StampDrop, ScoreTick, Shake }`, `pub const fn frames(m: Motion) -> u16` (each ≤ 15), `pub fn ease(m: Motion, t: u16) -> f32` (0..=1, monotone except `Shake`), `pub fn shake_dx(t: u16) -> f32`.

- [ ] **Step 1: Write the failing tests:** `all_motions_at_most_250ms` (`frames(m) <= 15` for every `m`); `ease_ends_at_one`; `shake_returns_to_zero` (`shake_dx(SHAKE_FRAMES) == 0.0`). Also `input_never_gated`: grep-style, assert that no function in `setflow/` returns or writes an input mask. It reads `include_str!` of each `setflow/*.rs` file and asserts that none of them contains `trigger &` or `held &`.
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement** the curves. The curve shapes are the builder's call; take them from `menu/out_kit/kit_motion.json` where it has a matching one.
- [ ] **Step 4: Run them to see them pass.**
- [ ] **Step 5: Commit.** `git commit -m "setflow: motion vocabulary (each <= 250 ms, never gates input)"`

### Task 9: Strike board (stage select takeover)

**Files:**
- Create: `rust/melee/src/setflow/board.rs`
- Modify: `rust/melee_modes/src/tu/slippi_proc.rs` (board navigation), `rust/melee_modes/src/tu/mnstagesel.rs:3762-3768` (A uses the board's hover), `:4826-4828` (navigation feed while `sss_active`)

**Interfaces:**
- Consumes: `board()` (Task 3), `Motion` (Task 8), stage art (Task 6), `confirm_step` (Task 2, `auto_ask = false`).
- Produces: `pub static BOARD_CONFIRM: HostCell<Confirm<u16>>` (in `slippi_proc.rs`), and `BoardView` gains `pub asking: Option<u16>` (the faint preview slash and the plate). Also: `pub fn board_nav(hover: usize, open: &[bool], my_step: bool, trigger: u32, stick_x: i8) -> usize` (pure; wraps; d-pad or stick flick; on my step it skips tiles that are not open, and stays put if none is open), and `pub static BOARD_HOVER: AtomicU8`. `sss_a(Some(id))` is now called only on `ConfirmAct::Send(id)`, so A on a stage never sends by itself.

- [ ] **Step 1: Write the failing tests** (`slippi_proc.rs`):
  - `board_nav_moves_and_wraps`: right from 5 → 0 with 6 open tiles; left from 0 → 5; no input → the same tile.
  - `board_nav_skips_struck` (audit #3): open `[T, F, T, F, T, T]`; right from 0 → 2 and from 2 → 4. With nothing open, the hover stays. When it is not my step, nothing is skipped (I can look), and A is still refused there by `sss_input`.
  - `board_a_strikes_hovered_tile`: `sss_input(&p, Some(tile id at hover))` is unchanged; A on an open tile at my step → `Stage{id}`.
  - In the drawing, a struck, banned or won-here tile never gets the hover frame or the large preview's name plate on my step.
  - `board_first_a_writes_no_req`: one A on an open tile at my step leaves `PROC.req == ProcReq::None` and `OPT.mv == None`, and `BOARD_CONFIRM.ask == Some(id)`.
  - `board_a_a_one_strike`: A then A → exactly one `ProcReq::Stage{id}` written and one `opt_note`.
  - `board_a_b_nothing`: A then B → no request, the ask is cleared, and that B does not leave the screen (it is masked from the stage select's own B).
  - `board_double_tap_one_strike`: A at frame 0 and frame 2 → one request.
- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_modes --lib slippi_proc`.
- [ ] **Step 3: Implement the input.** While `sss_active()`, the board takes the retail cursor's movement and A (the A path at 3762 already returns early; feed `board_nav` from the same frame's pads there). Each frame runs `confirm_step(BOARD_CONFIRM, offer, false, a, b)`, where `offer` is the hovered open tile on my step with nothing pending. `Ask` plays the move sound. `Send(id)` calls `sss_a(Some(id))`, which writes the request and `opt_note` at once. `Cancel` plays the back sound. A move of the hover cancels the ask. While asking, B is masked from the stage select; otherwise the retail Random and B-back rules are unchanged (`block_back`). The ask is cleared on screen entry and exit and whenever the step stops being mine.
- [ ] **Step 4: Implement the drawing.** The board is an opaque framed screen over the retail SSS. It has the score strip, the turn banner (coral for mine, bone for theirs, strikes left, timer), the large preview with the disc name plate, the strike log (1-2-1 pips; order from `SetLog`; pool order when `!order_known`), and one row of N tiles: slash and who-plate on struck tiles, coral ring on my hover, BAN/PICK steps and dimmed WON HERE in game 2+, a faint preview slash and the "LOCK IN? (A) confirm · (B) back" plate on the asked tile (the strings `LockInQ`, `Confirm`, `Back`), the slash slamming on at the confirm (`Motion::Slash`), a pending mark on optimistic tiles, and a shake on rollback. The opponent's live hover ring is **not built** (see the end of this plan). Match the mockups 01-03 in proportion.
- [ ] **Step 5: Iterate the look with the owner.** Build, then run demos 01, 02 and 03 at the 4 sizes, send him the shots and "reload now", and change until he says it looks right. Then add `board_fits_4_3` (every essential quad of demos 01-03 lies inside the 4:3 band at all 4 sizes, using `raster`'s quad list) and `board_text_fits` (no `text` call clipped by `max_w`).
- [ ] **Step 6: Run the tests,** then a loopback strike run. `run_game(lane="setflow", net="loopback", scenario="setflow strikes loopback", ...)` uses the testfixes lane's two-instance bracket strike run and its pad scripts (commit `43a4c0363`). Expected: strikes land, the log matches the site, and `frameprof` UiNs max is < 2 ms on the SSS. The pad scripts press A twice per strike (one script with a 2-frame double tap). Each strike logs one `procedure: ... strike stage N` line.
- [ ] **Step 7: Commit.** `git commit -m "setflow: strike board replaces the stage select in guided sets"`

### Task 10: Character select (set strip, stamps, the lock-in confirm)

**Files:**
- Create: `rust/melee/src/setflow/css.rs`
- Modify: `rust/melee_modes/src/tu/slippi_css.rs` (`inputs`: the guided `PS_CHAR` declaration and the ladder `advance` path go through the confirm), `rust/melee_modes/src/tu/slippi_proc.rs` (`guided_css`: the `PS_CHAR` START arm becomes the confirm's `Send`)

**Interfaces:**
- Consumes: `confirm_step` (Task 2, `auto_ask = true`), `Flow` (Task 1), `Stamp` (Task 3).
- Produces:
  - `pub static CSS_CONFIRM: HostCell<Confirm<(u8, u8)>>` (fighter and colour), in `slippi_css.rs`.
  - `CssView` / `css()` gains `pub asking: bool` (the plate on my door).
  - `guided_css(p, trigger, ready, ck, color, chooser, locked, confirmed: Option<(u8, u8)>)`: its START check at `PS_CHAR` is replaced by the new last parameter (`Send`'s fighter and colour). The existing `declare_step` test is updated to pass `confirmed` where it pressed START, and a START with `confirmed == None` now returns `CssAct::None`.
  - In `Flow::Guided` and `Flow::Ladder`, the set flows, START no longer locks in or declares. In `Flow::Off` (plain Direct) it keeps today's behaviour.

- [ ] **Step 1: Write the failing tests** (`slippi_css.rs`, driving `inputs`' pure parts the way `a_dropped_lock_in_clears_with_z_then_hold_z_leaves` does):

```rust
#[test] fn css_pick_asks_and_sends_nothing() { /* ladder set, connected: the fighter becomes chosen -> CSS_CONFIRM.ask == Some((ck, color)), o.lock == None; guided PS_CHAR: PROC.req == None, OPT.mv == None */ }
#[test] fn css_a_confirms_at_once() { /* ladder: pick, then A -> o.lock == Some((ck, color)) that same frame (no held-back window); guided: A -> PROC.req == Declare{ck, color}, opt_note made, stamp Locked{pending:true} */ }
#[test] fn css_a_then_b_returns_to_choosing() { /* pick, B -> no lock, no req, ask cleared; the B reaches the vanilla select (the token goes back to the hand) */ }
#[test] fn css_double_tap_locks_once() { /* A (the pick) and A two frames later, the fighter lands on frame 3 -> exactly one o.lock / one Declare */ }
#[test] fn start_does_nothing_in_set_flows() { /* ladder set and guided: START with a fighter chosen -> no lock, no req, no ask change; plain Direct (Flow::Off): START locks in as today */ }
#[test] fn hold_z_still_leaves() { /* the existing a_dropped_lock_in_clears_with_z_then_hold_z_leaves passes unchanged */ }
```

Write each test in full with the values in its comment.

- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_modes --lib slippi_css` and `... slippi_proc`.
- [ ] **Step 3: Implement.** Each frame in a set flow runs `confirm_step(CSS_CONFIRM, offer, true, a, b)`. `offer` is `Some((ck, color))` when the door's fighter is chosen and my lock-in or declaration is not out (ladder: `o.lock.is_none() && !local`; guided: `PS_CHAR`, `mine`, not `pending`, no `my_char`).
  - `Send` writes `o.lock` (ladder) or `ProcReq::Declare` plus `opt_note` (guided) that frame and plays sound 1.
  - While asking, A is masked from the vanilla select, so the confirm never re-picks.
  - B passes to the vanilla select (the unselect) and cancels the ask.
  - Once sent, unselect and colour change stay blocked (`block_unselect`), and the vanilla controls that break a session stay blocked as now.
  - The guided flow's own `Lock` on `PH_READY` is unchanged: it locks in by itself on the site's word for that game number.
- [ ] **Step 4: Implement the drawing.** The score strip sits in the rules-box area. On my door, the "LOCK IN? (A) confirm · (B) back" plate shows while asking, then the LOCKED IN stamp drops (`Motion::StampDrop`): coral for me, bone for them, pending-tinted until the site confirms a declaration. "CHOOSING" has fading dots. The vanilla grid, cursors and doors stay untouched (mockups 04-05; the plate is new, so its look is the owner's to judge).
- [ ] **Step 5: Iterate the look with the owner** (demos 04 and 05 at the 4 sizes, plus a demo `10` for the plate), then add `css_fits_4_3` and `css_text_fits`.
- [ ] **Step 6: Run the tests,** then the loopback ladder-set run and the bracket run, with pad scripts that pick, then A (one script with a 2-frame double tap). Expected: both lock in and play game 1. The log shows one `locked in` (ladder) or one `declares fighter` (bracket) per game, and no START lock-in line.
- [ ] **Step 7: Commit.** `git commit -m "setflow: set strip, lock-in stamps, A-to-confirm lock-in"`

### Task 11: Set intro card and set-over card

**Files:**
- Create: `rust/melee/src/setflow/cards.rs`
- Modify: `rust/melee/src/setflow/mod.rs` (`intro_frames`: reset on CSS entry for game ≥ 2, counted per tick, ended by the first pad press read in `tick`. The input itself is not consumed.)

**Interfaces:**
- Consumes: `card()` (Task 3), `fighter_art::get` (portraits, by the current fighter of each side), `stage_art::get` (the game list).

- [ ] **Step 1: Write the failing tests:** `intro_ends_on_first_input` (a press at frame 10 → `Card::None` from frame 11; the press still reaches the CSS, because `tick` never masks); `continue_goes_where_the_flow_goes`. The second test asserts that A on Over writes `LREQ_DONE` exactly as today's set-over panel does, with no new route.
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement the drawing** (mockups 06-07). It shows both portraits, the big score with the tick motion, the game number, and the game list (stage per game from `SetLog.games`, "if needed" for unplayed games). Over shows the winner once `won.is_some()`; before that it shows the spinner on the score and the `WaitingForResult` string.
- [ ] **Step 4: Iterate the look with the owner** (demos 06 and 07), then add `cards_fit_4_3`.
- [ ] **Step 5: Run the tests,** then the loopback 2-game bracket run. Expected: the intro card shows before game 2; the over card shows `WaitingForResult` until the site's verdict, then the winner.
- [ ] **Step 6: Commit.** `git commit -m "setflow: set intro and set-over cards (never project a result)"`

### Task 12: Connection panel

**Files:**
- Create: `rust/melee/src/setflow/conn.rs`

**Interfaces:**
- Consumes: `conn()` (Task 3), `Ladder.confirm` / `FORFEIT_HOLD` / `DISCONNECT_HOLD_DELAY`, and `o.z_hold` for the hold-Z ring.

- [ ] **Step 1: Write the failing tests:** `hold_ring_follows_today` (the ring's fill is `z_hold / FORFEIT_HOLD` in a ladder set and `z_hold / DISCONNECT_HOLD_DELAY` in a bracket set; there is no new input path); `forfeit_line_only_where_true` (the line shows for Flow::Ladder only); `menus_only` (the panel is never active in a fight scene).
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement the drawing** (mockup 08). It reads "DISCONNECTED" for the opponent and "RECONNECTING" when I am the one who dropped. The bar and timer use the site's `rejoin_secs` when there is one, otherwise the game's own re-dial (`lad.secs`). In a ladder set the "Forfeit set?" question replaces the ring row.
- [ ] **Step 4: Iterate the look with the owner** (demo 08), then add `conn_fits_4_3`.
- [ ] **Step 5: Run the tests,** then a loopback drop run: kill the peer instance between games, using the testfixes drop scenario. Expected: the panel shows with the timer, the re-dial reconnects, and the panel leaves.
- [ ] **Step 6: Commit.** `git commit -m "setflow: connection panel (menus only, today's hold-Z rules)"`

### Task 13: Fallback status plate; retire the set flows' text lines; one prompt, one name, readable errors

**Files:**
- Create: `rust/melee/src/setflow/plate.rs`
- Modify: `rust/melee_modes/src/tu/slippi_css.rs` (`text_think` / `panel_lines_proc` / `panel_lines_set`), `rust/melee_modes/src/tu/slippi_proc.rs` (`css_lines`, `sss_lines` are kept only while a test uses them), `rust/melee_modes/src/tu/slippi_online.rs:364-384` (the sign-in panel's name through `fit_name`), `rust/melee/src/slippi_css_host.rs:522` (set-flow error wording from the table, the same as Unranked's at `:256`)

**Interfaces:**
- Produces: `pub fn plate_line(p: &Proc) -> (S, Option<Text<48>>)`. The B8 line, "Continue on melee.rs" plus the link, notes, and the organiser pause come from the strings table.

- [ ] **Step 1: Write the failing tests:**
  - `plate_lines`: the same cases as the existing `fallback_rules` / `select_lines` asserts, now as `S` keys.
  - `text_panel_only_when_off`: with `screens(flow).text_panel == false`, the set's status, prompt and score lines from `panel_lines_proc` are empty (audit #1, #10). Plain Direct and the queue select keep every line, so the existing `panel`, `ladder_panel` and `ladder_set_panels` tests still pass.
  - `one_z_prompt_in_a_set` (audit #8): in every set state (connecting, connected, rejoin, error), the prompt is `s(S::HoldZToLeave)`, never "Press Z to cancel". Mid-set a Z press is already stripped (`mid_set_keys`), so the press prompt was a wrong label. Outside a set, today's prompts stay.
  - `note_not_carried_to_css` (audit #10): a board note (`N_AUTO_STRIKE`) is drawn on the board only; the CSS plate shows no note after the SSS leaves.
  - `opp_named_once` (audit #11): every remaining set-flow text line that names the opponent uses `opp_name`.
  - `set_error_readable` (audit #13): in a set flow, the error is drawn by the layer in the connection panel's look at a scale ≥ the 1080p status line's (720p check in Step 4), and its wording is the table's, the same as Unranked's.
  - `signin_name_fits` (audit #9): a 24-character name in the sign-in panel is cut by `fit_name` to the frame's width in characters.
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement.** The fallback shows the set strip and one plate in the same look (B8's "A Play it anyway" included). `text_think` blanks the set's lines when the flow draws them. Error text and the user box stay as they are (the error panel is Slippi's). Delete `css_lines`/`sss_lines` once no test or caller needs them.
- [ ] **Step 4: Iterate the look with the owner** (a fallback demo; add `MELEE_SETFLOW_DEMO=09` for the plate), then add `plate_fits_4_3`.
- [ ] **Step 5: Run every suite:** `cargo test -p melee_modes --lib` and `cargo test -p melee --lib`. Expected: all pass.
- [ ] **Step 6: Commit.** `git commit -m "setflow: fallback status plate; set flows no longer draw panel text lines"`

### Task 14: Audit leftovers: the FPS readout after a fight (#12), the ladder select's User box (#16)

**Files:**
- Modify: `rust/melee_platform/src/main_loop.rs:946-956` (the FPS/ping readout), `rust/melee_modes/src/tu/slippi_css.rs:1220-1221` (`panel_lines_set` clears the user box)

**Interfaces:**
- Produces: `pub fn readout_visible(scene_is_match: bool, frames_since_match_end: u32) -> bool` (pure) in `melee_platform/src/main_loop.rs`.

- [ ] **Step 1: Write the failing tests:** `readout_gone_on_scene_change` (`readout_visible(false, 0) == false`: the readout goes on the first non-match frame, not about 0.5 s later); `ladder_select_shows_user` (the ladder select's `L_USER` and `L_USER + 1` hold "User" and the signed-in name; the connect-code lines stay cleared, as today).
- [ ] **Step 2: Run them to see them fail.** `cargo test -p melee_platform --lib readout` and `cargo test -p melee_modes --lib ladder_select_shows_user`.
- [ ] **Step 3: Implement.** The readout follows the scene on the tick the match ends. For the user box, stop clearing the name lines in `panel_lines_set` for the ladder select.
- [ ] **Step 4: Run them to see them pass,** then take a demo shot of the ladder select at 720p and 1080p (wide and 4:3).
- [ ] **Step 5: Commit.** `git commit -m "audit #12 #16: FPS readout leaves with the fight; ladder select shows the user"`

### Task 15: Look sign-off, frame budget, merge

**Files:**
- Modify: none, unless the checks fail.

- [ ] **Step 1: Shots.** Take all demos (01-09) at 1280x720 and 1920x1080, wide and 4:3, side by side with the mockups. The owner has already approved each screen live (Tasks 9-13). This is the record, not a new review.
- [ ] **Step 2: Frame budget.** Run the loopback bracket set end to end with `frameprof` on. Expected: no tick over 16 ms on the CSS or SSS caused by UI (UiNs max < 2 ms), and zero UI work in the fight (UiNs 0 while `scene` is a match).
- [ ] **Step 3: Provenance audit.** `git diff pub/rust-port --stat` shows no image files except the two fonts. `git grep -n "MnSlMap" rust/` turns up decoder code only. No `.png` or `.dat` is added and no pixel dumps are written by tests.
- [ ] **Step 4: Owner build.** `build(lane="setflow", kind="owner")` (real-net). Confirm the demo env is compiled out: `grep -a "MELEE_SETFLOW_DEMO"` on the exe finds nothing.
- [ ] **Step 5: Merge once.** Merge `pub/rust-port` into the lane, then `merge(lane="setflow")` (no dry run). Then delete `_build/agents/setflow/` and close the lane.

---

## Not built, and why

- **The opponent's live hover ring.** Only the reserved bit `FEAT_HOVER_MIRROR` exists (`melee_net/src/slippi.rs:384`); there is no message to carry a hover. Sending one is a protocol addition, so it is dropped per the spec's "drop the feature if it costs a protocol change". The opponent's turn shows the turn banner and the "is striking" line only.
- **The round label** ("WINNERS R2"): the site's procedure state has no round field, and the spec forbids site changes. The strip shows the event name (`Ladder.event`) with `BO3 · GAME n`.

## Code that contradicts the design (for the owner, checked against `port/g2lock` `71012cf7e`)

1. **Rendering path.** The spec names `fe_panel_*` and the `gw_Kit` texture helpers. In the Rust build those are C functions of the legacy build (`src/melee/gm/gmfrontend.c`, `pc/platform/gw_kit.c`). Rust reaches them only as oracle `ext` stubs (`gmfrontend.rs:381-384`), which panic "not ported" outside the oracle. The Rust build's UI path is the gd-ui host renderer (`melee_modhost::ui::cmd::Batch` + `melee_gx::ui::Atlas`), the one `settings_overlay.rs` uses. This plan draws there (Task 7).
2. **Fonts.** The Rust UI host ships Inter, JetBrains Mono, Bricolage Grotesque and Source Sans 3. It has no Barlow Condensed and no Hasklig, so Task 5 adds them.
3. **Stage disc art.** Fighter icons and portraits already come from the disc in Rust (`melee_engine/src/fighter_art.rs`). Stage icons, previews and name plates do not: the only stage-art code is `mnStageSel_PcArt*`, on live objects for the legacy Atlas screen. Task 6 adds a descriptor decoder.
4. **START again unlocks. Resolved (owner, Dec 8).** The code ruled it out: the lock-in leaves at once with no retraction (`slippi_css_host.rs:534-553`, `block_unselect`), and a declaration is POSTed the same tick with no withdraw on the site (`ladder_ranked.rs:920-925`). The owner replaced START lock/unlock, and the grace window considered for it, with an A-to-confirm step on both screens (see Decisions). Nothing is sent before the confirm, so no withdraw is ever needed and nothing is held back. Tasks 2, 9 and 10.
5. **Opponent live hover.** Only the reserved bit `FEAT_HOVER_MIRROR` exists, with no message to carry it. A message would be a protocol addition, so the feature is not built (the spec's own fallback).
6. **Strike log order, round name and the game list are not in the site's state.** `ladder_proc::ProcState` has per-stage `cell`/`by` but no move order, no round ("WINNERS R2") and no per-game stage history, and no site change is allowed. The plan records the order and the game stages as this client sees them (`SetLog`). On a mid-procedure entry it falls back to pool order. The strip shows the event name in place of the round.
7. **No explicit refusal signal.** A 409 only replaces the state (`ladder_client.rs:1351-1356`), and `pending` clears when the rev moves or after 300 frames. Rollback is therefore detected as "the rev moved and my move is not in it" (Task 2), not from a refusal flag.
8. **"The `panel_lines_*` text path is retired."** The same path also draws plain Slippi Direct, Unranked and the ladder's queue select, which the spec keeps unchanged. Only the set flows' lines are retired; the path stays for the rest (Task 13).
9. **The set-over verdict has no flag.** `Ladder` carries the site's word only as display text (`line2`). Task 3 adds `Ladder.verdict`, so the card never reads a string to decide.
