# Hy-MT3 model LaunchAgent

Keeps the local `llama-server` on `127.0.0.1:51337` alive across crashes and reboots. `th.shem.translator-bot` (mac_supervisor) already restarts the worker and tunnel once the model answers `/health`, so no ordering is needed between the two agents.

Files: `th.shem.hy-mt3-model.plist` (template, paths only, no key value) and `hy_mt3_launchagent.sh`.

Flags are the ones that served traffic on 2026-12-22 and were read back: `-c 2048 -np 1 --sleep-idle-seconds 60 --no-ui`, loopback only, bearer key from `--api-key-file`. Log: `~/Library/Logs/shem-translator/hy-mt3-model.log` (launchd does not rotate it; trim if it grows). Restart pace: `ThrottleInterval` 30 s.

## Before activation (release gate)
Quinn independent review and Poteto review must pass on this branch first. Nothing here is installed by merging.

## Activate
1. `ops/hy_mt3_launchagent.sh check`
2. At a quiet time: `ops/hy_mt3_launchagent.sh install --confirm`
   It refuses if the port is held by anything but `llama-server`, stops the hand-started model, installs the plist into `~/Library/LaunchAgents`, bootstraps it and waits up to 90 s for `/health` 200. If it never turns healthy it rolls back by itself.
   Expect the bot, tunnel and model to be down for roughly 20 to 60 s while the model reloads.
3. Read back: `launchctl print gui/$(id -u)/th.shem.hy-mt3-model` shows running; `51337/health` and `5051/health` return 200; signed `/callback` with `{"destination":"x","events":[]}` returns 200 and a wrong signature returns 400.
4. Auto-revive proof: `launchctl kill SIGTERM gui/$(id -u)/th.shem.hy-mt3-model`, then a new PID listens on 51337 and `/health` returns 200 again (about 30 to 60 s).

## Roll back
`ops/hy_mt3_launchagent.sh rollback` boots the agent out, deletes the installed plist and starts the same model by hand with identical flags. Model and key files are never touched.

## Notes
- Measured on 2026-12-03 (`ram-measured.json`): default RSS about 10 GB, `--no-repack` about 5.5 GB with similar translation time. Not applied: it has not been run through the real bot flow. Candidate follow-up.
- The monitor should probe `/callback` with `{"destination":"x","events":[]}` and a valid signature. A completely empty signed body returns 500 because the SDK cannot parse it, which does not mean the entrance is broken. Tracked separately, not part of this change.
