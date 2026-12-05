Task: review of a RISKY change: it touches netcode, simulation sync, rollback, snapshots or a wire protocol. A bug here is a desync between two players, which ends their match, so be adversarial and specific.

Target: {{TARGET}}
Base: {{BASE}}
{{NOTE}}
The change is saved as a diff in the file {{ARTIFACT}} (read it with your file tool). You may also use git show / git diff in {{CWD}} to see surrounding code.

Extra focus from the requester:
{{FOCUS}}

{{COMMON}}

Think about, in this order: (1) determinism: anything that can differ between two machines or between a run and its rollback re-simulation (uninitialised or stale state, hash/iteration order, floating point and NaN, time, RNG, threads, state outside the snapshot); (2) rollback: state that is written but not saved or restored, state restored but not recomputed, effects (sound, rendering, events) that fire again on re-simulation; (3) the wire protocol and Slippi compatibility: framing, versions, lengths, endianness, what an older or different client does with the new data, replay file compatibility; (4) timing and input delay, disconnect and teardown paths, and what happens when a peer sends something late, early, duplicated or malformed; (5) the merge gate (goldens, synctest, snapshot guard, lints) and whether it would catch this bug. Name the gap if it would not.
