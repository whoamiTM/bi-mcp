# bi-mcp — Agent Operating Manual

This document is the canonical operating manual for an LLM working through
`bi-mcp`. Tool routing decisions, error handling, mutation safety, and
the gap between what the BI JSON API exposes and what it doesn't all live
here. Read this first when entering a fresh session.

---

## Server identity

- **Wraps:** Blue Iris NVR's HTTP/JSON API + the undocumented `camconfig`
  cmd, plus a `.reg` export parser for what the API can't reach.
- **Tested against:** Blue Iris **5.9.9.71** (x64) on Windows 10.
- **Mode:** stdio MCP server. Read-only by default; mutating tools register
  only when `BI_MCP_ALLOW_MUTATIONS=1`.
- **Surface:** 18 read tools (always) + 6 mutating tools (when enabled).

---

## Quick-start decision table

| If the user asks…                                                        | Call first…                                              |
| ------------------------------------------------------------------------ | -------------------------------------------------------- |
| "What's BI doing right now?" / current profile / disk / DIO              | `bi_get_status`                                          |
| "What cameras are online?" / spotter overview                            | `bi_list_cameras`                                        |
| "What recent alerts on camera X?"                                        | `bi_list_alerts(camera="...")`                           |
| "What recorded between A and B?"                                         | `bi_list_clips(camera="...", startdate=…, enddate=…)`    |
| "Why did this specific alert fire?"                                      | `bi_list_alerts` → `bi_get_clip_info`                    |
| "Show me trigger zones / AI threshold for camera X"                      | `bi_get_reg(camera="...")` — NOT `bi_get_camera_config`  |
| "Show me current motion sensitivity / contrast / breaktime"              | `bi_get_camera_motion_config(short="...")` — live, no stale .reg |
| "What's MQTT/archive/global-schedule state?"                             | `bi_get_sysconfig` (admin required)                      |
| "What's PTZ doing?" / available presets                                  | `bi_get_ptz_status(camera="...")`                        |
| "Recent errors in BI log"                                                | `bi_list_log(levels=[2], since="-1h")`                   |
| "Why did SecCam_3 trigger 10 min ago?"                                   | `bi_list_log(camera="SecCam_3", since="-15m", levels=[3])` |
| "Fire a test alert on camera X" (requires mutations)                     | `bi_trigger_camera(camera="...", memo="...")`            |
| "Move PTZ to preset N" (requires mutations)                              | `bi_get_ptz_status` first → `bi_set_ptz_preset(...)`     |
| "Change to night profile" (requires mutations)                           | `bi_get_status` first → `bi_set_profile(...)` → revert   |
| "Export an MP4 of this alert / clip" (requires mutations + `clipcreate`) | `bi_export_clip(mode="create", path=…, startms=…)` → poll w/ `mode="status"` |
| "Hide / enable / pause / reboot camera X" (requires mutations)  | `bi_set_camera(camera="…", <op>=…)`, e.g. `hide=true` — one op per call; read op list from tool docstring first |

For static facts (camera → IP, role, friendly name), do **not** call
`bi_list_cameras` — those are cached in user-level memory at
`project_camera_roster.md`. Same for spotter→PTZ-preset map
(`project_spotter_ptz_map.md`).

---

## Tool inventory

| Name                    | BI Cmd       | Admin? | Mutating? | Purpose                                                        |
| ----------------------- | ------------ | :----: | :-------: | -------------------------------------------------------------- |
| `bi_get_status`         | `status`     |        |           | System state snapshot                                          |
| `bi_get_session`        | `login`      |        |           | Version, capabilities, available profiles/schedules            |
| `bi_get_sysconfig`      | `sysconfig`  |   ✓    |           | Archive/schedule/manrecsec + any DIO/MQTT inline               |
| `bi_list_cameras`       | `camlist`    |        |           | All cameras + groups                                           |
| `bi_get_camera_config`  | `camconfig`/`camlist` | (deep needs admin) | | Per-camera config (deep w/ admin, shallow without)        |
| `bi_get_camera_motion_config` | `camconfig` |   ✓    |           | Live motion + post-trigger settings (`setmotion` + `setpost`); read-only, no `.reg` staleness — AI thresholds NOT included |
| `bi_get_camera_snapshot` | `GET /image/<short>` |        |           | Current JPEG frame from a camera, returned as an MCP image block (renders inline) + base64. For live coverage cross-reference + PTZ preset framing checks. |
| `bi_get_alert_image`    | `alertlist` + `GET /alerts/@<record>` |        |           | STORED alert image (the saved frame), resolved by `camera` + optional `at` time → most-recent alert at/before it. Returns an MCP image block (renders inline) + a text block with record/time/memo + base64. `markup=true` ⇒ v=2 overlay. Use a specific camera, not `Index`. |
| `bi_list_alerts`        | `alertlist`  |        |           | Recent AI/motion alerts                                        |
| `bi_get_clip_info`      | `clipstats`  |        |           | Forensic clip metadata                                         |
| `bi_list_clips`         | `cliplist`   |        |           | Recorded clip inventory                                        |
| `bi_get_timeline`       | `timeline`   |        |           | Activity timeline over a window (alert/clip spans); defaults to last 24h |
| `bi_get_ptz_status`     | `ptz` (query)|        |           | PTZ state: raw `presets[]` + `presetnum` passthrough, plus derived `preset_map` {N→desc} and `active_preset` {num,description} |
| `bi_list_log`           | `log`        |   ✓    |           | System log entries with filters (since/camera/obj/levels/match/regex). Returns {entries, scanned, matched, warning?} |
| `bi_get_reg`            | (file)       |        |           | .reg hive parse — for what the API can't reach                 |
| `bi_get_actionset`      | (file)       |        |           | Semantic view of Alerts\\OnTrigger / OnReset (decoded)         |
| `bi_audit_actions`      | (file)       |        |           | Cross-camera cohort-divergence report — buckets action rows by (type, description, type-specific key) and surfaces fields where one row's value deviates from the cohort majority as `outliers`; fields with no strict majority appear in `outliers` (in `disabled_outliers` for the `enabled` field) as entries with `no_majority: true` listing each value and its members. **Informational only** — outliers may be intentional per-camera customizations; present findings for user review, not as bugs to fix. Templates per-camera tokens (`ai/<CAM>/motion`) before comparison. Re-surfaces raw `trig_object`/`trig_skip` to catch case-sensitivity differences the shaper would otherwise normalize away. |
| `bi_trigger_camera`     | `trigger`    |   ✓    |     ✓     | Fire a synthetic motion trigger                                |
| `bi_set_ptz_preset`     | `ptz` (cmd)  |        |     ✓     | Recall a PTZ preset (1-20)                                     |
| `bi_set_profile`        | `status` set |   ✓    |     ✓     | Switch active profile                                          |
| `bi_export_clip`        | `export`     |   ✓    |     ✓     | Async MP4/AVI/WMV export from a clip range (modes: create / status / list). Requires BI user `clipcreate=true` |
| `bi_update_record`      | `update`     |        |     ✓     | Set memo (≤35 chars) and/or flag bits (flagged/protected/archive/export_flag) on one alert or clip @record. Read-before-write captures previous_memo + previous_flags |
| `bi_set_camera`         | `camconfig`  |   ✓    |     ✓     | 9 ops: hide, enable, audio, output, manrec, pause, profile+lock, reset (stream reload), reboot. All verify post-write; reset/reboot have extended verify windows. |

Every tool accepts `raw=true` — returns the underlying BI payload verbatim
instead of the shaped view. Use it when shaping might be hiding a field
you need, or when a future BI build's response shape doesn't match the
shaper. On `bi_list_alerts`/`bi_list_clips`/`bi_list_log` an explicit
`limit` still caps the raw list (entries stay verbatim; `bi_list_log`'s raw
path skips the filters). The session token is always removed from it. On
`bi_set_camera`, `bi_set_profile` and `bi_update_record`, `raw=true` raises
when the reply was lost or had no `success`, or the change couldn't be verified, with the previous
values in the message (a reboot whose stream dip wasn't seen is normal, and
doesn't raise).

---

## Read patterns

### The alert investigation chain

```
bi_list_alerts(camera="SecCam_3", limit=20)
    → returns alerts[] with `path` (alert id) and `clip` (clip id)
bi_get_clip_info(path=<alerts[i].clip>)
    → resolution, duration, AI/profile/schedule/zones active at trigger time
```

There is no per-frame bounding-box tool. `tracks` is listed among BI's JSON
cmds but returns `Access denied` even for admin on 5.9.9.71, and UI3 never
sends it: in UI3's source `tracks` is only a per-alert bitmask in the
`timeline` reply (which colour tracks the alert draws on). `bi_get_alert_tracks` was
removed for that reason; don't re-add it. For the AI box on an alert, use
`bi_get_alert_image(markup=true)`.

`alerts[].offset` is **milliseconds into the parent clip**, not a Unix
timestamp. Don't ISO-format it.

### Narrowing investigative queries with `view` + `search`

Both `bi_list_alerts` and `bi_list_clips` accept server-side filters.
Prefer them over fetching everything and filtering client-side — BI's
database can handle the predicate faster, and you stay under the default
limit of 50.

```
bi_list_alerts(camera="SecCam_3", view="cancelled", limit=10)
    → only the cancelled-by-AI alerts (false positives)
bi_list_alerts(camera="SecCam_3", view="people", search="UPS")
    → person alerts whose memo contains "UPS"
bi_list_clips(camera="SecCam_3", view="zoneb")
    → alerts that fired in Zone B (returned as alert items inside a clip
      response — see crossover note in the tool docstring)
```

Manual `view` values (per `§ alertlist` / `§ cliplist`): `all`, `new`,
`stored`, `alerts`, `aux1..aux7`, `flagged`, `export`, `archive`,
`people`, `vehicles`, `confirmed`, `canceled`. UI3 source adds:
`zonea..zoneh`, `dio`, `onvif`, `audio`, `external`, `cancelled` (note
the British spelling — BI accepts both).

Crossover quirk: passing an alert-side view to `bi_list_clips` returns
alert items (not clips); passing `flagged` to either returns mixed
results. UI3 fixed a v91 bug in handling these mixed payloads — `msec`
on a returned alert item is **alert length**, not clip length.

### The config inspection ladder

```
bi_get_camera_config(short="SecCam_3")
    → top-level: motion sense/contrast, AI zones bitmask, recording mode,
      stream paths, schedule/profile flags
        ↓ (motion/post drill-down, live, no .reg staleness)
bi_get_camera_motion_config(short="SecCam_3")
    → setmotion (sense, contrast, breaktime, maketime, ai_zones, etc.) +
      setpost (timed, timed_interval) read live from camconfig. Use this
      while tuning sensitivity in the UI — diffs against bi_get_reg
      ("Motion" subkey for profile 1; "Motion\\<n>" subject to off-by-one).
      Does NOT expose AI thresholds — those stay .reg-only.
        ↓ (when the question goes deeper)
bi_get_reg(camera="SecCam_3", key_path="AI\\3")
    → per-class confidence thresholds, smartlabels, smartzones bitmask,
      autotrack settings, etc.

bi_get_reg(camera="SecCam_3", key_path="Motion\\3")
    → trigger zone polygons (maskbits_*), object size limits, AI trigger flag

bi_get_reg(camera="SecCam_3", key_path="PTZ\\Presets")
    → per-preset noalerts (alert-skip), bconfirm (AI override), trigger zone

bi_get_reg(camera="SecCam_3", key_path="camevents")
    → ONVIF event handler rules (Dahua IVS → BI trigger bindings)

bi_get_reg(camera="SecCam_3", key_path="Alerts\\OnTrigger")
    → action set definitions (raw — integer-coded fields)

bi_get_actionset(camera="SecCam_3")          ← prefer this over the line above
    → same data, but with type/command/protocol decoded to readable strings,
      profiles/zones bitmasks expanded to lists, and the original dict kept
      under raw[] for fields the decoder doesn't yet cover
```

If a `.reg` file is older than 7 days, `bi_get_reg` (and `bi_get_actionset`)
return `meta.stale: true`. Prompt the user to re-export the camera before
quoting values from a stale file.

### Action-set decoder coverage

`bi_get_actionset` decoder tables were built empirically from this install
(Pass 1, 2026-05-17, 11 cameras, 28 action entries), then expanded against
jaydeel's authoritative PowerShell decoders on ipcamtalk thread 85627
(2026-05-21), and closed out 2026-05-24 by diffing a throwaway clone
fixture with one row of every action kind (`cam settings/clone_seccam_10_test.reg`
in the parent repo, commit `d43b63f`). All 13 action kinds in BI 5.9.9.71
now have per-type payload decoders. The `type` integer space is sparse
(0-11, 13 used; 12 is renamed do_command; 14+ unused). Coverage now:

| Field            | Mapped values                                                                   | Still missing                          |
| ---------------- | ------------------------------------------------------------------------------- | -------------------------------------- |
| `type`           | 0-13 full map (sound, push, run, web, email, sms, phone, dio, toast, ftp, shield, schedule, do_command, wait) with per-kind payload field decode | —                                      |
| `command`        | PTZ presets 2201-2456, action sets 33203-33210, brightness/contrast/gain ranges, PTZ speed/outputs, ~60 individual codes | any code not in jaydeel's table        |
| `web_proto1`     | 0=http, 1=https, 2=mqtt (full; no TCP option exists)                            | —                                      |
| `run_action`     | 0=run_program, 1=write_file_append, 2=write_file_replace, 3=delete_file         | —                                      |
| `trig_allzones`  | 0=exact, 1=all, 2=any                                                           | —                                      |
| `profiles`       | bits 0-6 → profiles 0-6 (profile 0 = "Inactive"); legacy sentinel 46 = no profiles | —                                  |
| `trig_zones`     | bits 0-7 → zones A-H (H = Hotspot)                                              | —                                      |
| `diobits`        | bits 0-31 → DIO 1-32, decoded into `filters.dio_trigger_gate` on **every** row as a per-row trigger gate (independent from `type=7`'s `dio_number` output channel) | —                  |
| `trig_source`    | bits 1,2,3,4,5,6,14 (motion, onvif, audio, external, dio, group, ai) decoded into a list; `trig_source_raw` preserved | bit 7 (=128) observed in our exports but unnamed by jaydeel |
| `source` (type=9)| 1=specific_file, 2=group_image, 3=current_camera_image, 4=alert_media (alert-image vs alert-MP4 disambiguated via `mp4sec`/`mp4audio`) | —                                      |
| `mode` (type=13) | 3-bit OR'd bitmask: bit 0=queues_empty, bit 1=no_longer_triggered, bit 2=retriggered (empty list = wait full `breaktime` unconditionally) | —                                      |

Unmapped values fall through as `type: "unknown"` / `command_raw: <int>` /
`protocol: "unknown"` — the original dict is always preserved under `raw`, so
the tool never loses data. When adding a new mapping, edit the tables at the
top of `shapers.shape_actionset` (`_ACTION_TYPE`, `_WEB_PROTO`,
`_RUN_ACTION`, `_DOCMD_INDIVIDUAL`, `_decode_command`, etc.).

### Future extension: Watchdog action sets

The `Cameras\<short>\Watchdog\OnLoss\<N>` and `\Watchdog\OnRestore\<N>`
registry trees use the **same structure** as `Alerts\OnTrigger\<N>` — same
action-entry shape, same `type`/`command`/filter fields. `bi_get_actionset`
currently only reads the `Alerts\` tree. Extending it (or adding a sibling
tool like `bi_get_watchdog_actionset`) would reuse `_shape_action_entry`
unchanged. Not implemented yet; deferred until there's a concrete need.

### Motion key off-by-one quirk

Per jaydeel on ipcamtalk ("legacy reasons"): the `Cameras\<short>\Motion`
registry subtree numbers profiles starting at the bare key, not at `\1`:

| Registry path                | Actual profile |
| ---------------------------- | -------------- |
| `Cameras\<short>\Motion`     | profile **1**  |
| `Cameras\<short>\Motion\1`   | profile **2**  |
| `Cameras\<short>\Motion\2`   | profile **3**  |
| ...                          | ...            |

This affects `bi_get_reg(key_path="Motion\\<n>")` callers — `Motion\\3` is
actually profile 4 in BI's UI, not profile 3. The `AI\` subtree appears to
use straightforward 1-based numbering (`AI\\3` = profile 3); the off-by-one
is specific to `Motion\`. If a future task involves cross-referencing motion
zones against AI rules, this offset must be applied.

### What the BI JSON API does NOT expose (even with admin)

- **Trigger zone polygons** — use `bi_get_reg` → `Motion\\<profile>\\maskbits_*`
- **Per-class AI confidence thresholds** — use `bi_get_reg` → `AI\\<profile>\\smartconf`
- **Alert action definitions** — use `bi_get_reg` → `Alerts\\OnTrigger`
- **Per-preset alert-skip / AI-confirmation flags** — use `bi_get_reg` → `PTZ\\Presets\\<n>`
- **ONVIF event handler rules** — use `bi_get_reg` → `camevents`
- **Per-camera Dahua Smart Plan / IVS rules** — needs Dahua-side API; out of scope for bi-mcp

---

## Mutation patterns

Mutating tools (`bi_trigger_camera`, `bi_set_ptz_preset`, `bi_set_profile`,
`bi_export_clip`, `bi_update_record`, `bi_set_camera`)
are registered only when `BI_MCP_ALLOW_MUTATIONS=1`. The rules below apply
whenever you reach for any of them.

### Rule 1 — Read before write

Always confirm state before mutating. PTZ presets, profiles, and triggers
are easy to fire on the wrong target.

```
✅  bi_get_ptz_status(camera="SecCam_11")  → confirm preset 5 exists
    bi_set_ptz_preset(camera="SecCam_11", preset=5)

❌  bi_set_ptz_preset(camera="SecCam_11", preset=5)  → "did the user mean preset 5?"
```

### Rule 2 — Verify after write

Re-read the state to confirm the action landed. Don't claim success
based on the cmd-envelope `ok: true` alone.

```
bi_set_ptz_preset(camera="SecCam_11", preset=5)  → {ok: true, ...}
bi_get_ptz_status(camera="SecCam_11")            → confirm position
```

For `bi_trigger_camera`:

```
bi_trigger_camera(camera="SecCam_3", memo="test-low-light")
bi_list_alerts(camera="SecCam_3", limit=1)  → memo should appear
```

**For `bi_set_camera`** the response also carries a `verified` field
(plus `verify_method` and, when verify couldn't complete, a
`verify_error_kind`):

| `ok`  | `verified` | Meaning | Action |
|-------|------------|---------|--------|
| true  | true       | `reset`/`reboot` only: BI accepted AND the stream dip was observed | Done |
| true  | false      | BI accepted but post-read couldn't confirm (verify-side blip, or stream-dip not seen for reboot/reset) | Re-read state manually; do NOT blindly retry — some ops are not idempotent (`pause` is additive, `reboot`/`reset` are disruptive) |
| true  | omitted    | All other ops: BI accepted AND the camconfig/camlist post-read confirmed the change | Done |
| false | present    | BI's reply was lost (timeout, HTTP error, garbled) or had no `success`, so the write may or may not have run. `verified: true` means the read-back shows the change | Read `reason` and the current state before retrying |
| (error raised) | — | BI rejected the write, or it was never sent. **With `raw=true` it can also mean the write ran but wasn't confirmed** (the message then lists the previous values) | Read the message. If it lists previous values, re-read the state before sending anything again |

`bi_set_camera`, `bi_set_profile` and `bi_update_record` refuse, with nothing
sent, when the current value can't be read first: without it the change
couldn't be undone. `bi_set_camera`, `bi_trigger_camera` and
`bi_set_ptz_preset` also refuse a name that isn't exactly one camera: missing,
shared by two cameras (case ignored), or a group.

`bi_trigger_camera`, `bi_set_ptz_preset` and `bi_export_clip` have no previous
value. If the reply is lost they raise "It may have run": check for the alert,
the PTZ position or the queued export before sending again.

Blue Iris has no "only if unchanged" write, so nothing here can rule out someone
else (the UI, another client) changing the same camera, record or profile list
between the check and the write. Don't run two writes to one target at once.

Every write tool refuses an argument it doesn't know or of the wrong type
(`profile=true`, a misspelled `protect=true`), with nothing sent, from the MCP
server and the command line alike.

When `verified=false`, look at `verify_error_kind`:

- `verify_auth_blip` — fresh admin login failed. **If this recurs across
  calls, investigate `BI_ADMIN_USER`/`BI_ADMIN_PASS`** (rotation,
  lockout) rather than treating as transient.
- `verify_unreachable` — network blip / BI restart. Almost always
  transient; one retry is usually fine, but still re-read first to avoid
  duplicating non-idempotent side effects.
- `verify_error` — the verify read failed some other way (HTTP 5xx,
  non-JSON, 404, or no usable value) after the write was accepted. `bi_set_camera`,
  `bi_set_profile` and `bi_update_record` return it. Re-read before retrying.
- `verify_mismatch` — the post-read shows a value other than the one sent.
  `bi_set_profile` returns it on a profile mismatch or an unchanged `lock`
  after `-1` (a second `-1` toggles again). `bi_set_camera` returns it for
  any post-read mismatch (profile, lock, op value) and for
  a `reset` with no stream dip (the reads may just have missed it: check the
  camera before resetting it again), with `previous` intact. For `lock=false`
  coerced to BI's sticky `lock=2` or `profile=-1` coerced to the global, the
  `verify_error` text names the way out: enable=false, then enable=true.

**bi-mcp does not rename cameras.** Blue Iris accepts duplicate names, and
renaming onto another camera's name, even briefly, wiped that camera's config
on a live install. A rename that times out can still land later, so no check
over the API can rule a duplicate out. Point the user at the Blue Iris UI.

### Rule 3 — Revert global state before turn end

`bi_set_profile` affects the **whole BI install**. If you flip the
profile to verify behavior, flip it back before the turn ends — unless
the user explicitly asked for a persistent change. The tool's response
includes `previous_profile` to make this easy.

```
status = bi_get_status()
prev_profile = status["profile"]
prev_lock    = status["lock"]
bi_set_profile(profile=2)
… do the verification …
bi_set_profile(profile=prev_profile)
# if you also toggled hold via profile=-1 mid-flow, revert that with another -1
```

**This does not restore a hold.** Switching profile from hold (`lock` 1)
leaves BI on temporary (`lock` 2), and the revert call does too. Only
re-sending the same profile engages hold, which the tool refuses. If
`previous_lock` was 1 (hold), say so and ask the user to re-engage hold in
UI3; don't report the revert as complete. Whether `-1` from temporary
re-engages hold is unverified, so don't rely on it. Prefer not flipping a
held profile at all.

`bi_set_profile` accepts:
- Profile number `0-7` — switch to that profile (requires it to differ from
  the current one; same-profile calls are rejected because BI interprets
  them as "engage schedule hold")
- Profile name — looked up in a new login, so a renamed or reordered profile
  can't send the wrong one. Case and padding are ignored, and text that could
  mean more than one profile (two names, or a number and a name) is refused
- `-1` — toggle schedule hold/run state (`status["lock"]`)

The tool does a mandatory `bi_get_status` pre-read to capture
`previous_profile` and `previous_lock`, and a mandatory post-read to verify
the requested change actually landed. The return value is
`{ok, verified, profile, lock, previous_profile, previous_lock}` (plus
`verify_error_kind`/`verify_error` when unverified) so the agent can revert
either axis. `ok` is write-acceptance only; a post-read mismatch comes back
as `verified:false, verify_error_kind:"verify_mismatch"` rather than a
raised error, and any verify-read failure after an accepted write (auth
blip, unreachable, HTTP 5xx, non-JSON, 404) comes back as `verified:false`
with `verify_error_kind` `verify_auth_blip`/`verify_unreachable`/
`verify_error` — never raised — so `previous_*` are returned either way
(`bi_set_camera` reports verify-read failures and mismatches the same way). `verified` is
always present (unlike `bi_set_camera`, which omits it on a clean verify). Always revert before turn end unless the user asked for a
persistent change.

### Rule 4 — Don't loop `bi_trigger_camera`

Each call creates a real alert in the user's database. Fire once,
observe the result, move on. A retry loop is a bug.

### Rule 5 — Default to refusing destructive requests

If the user asks for something destructive that's beyond mutation —
e.g. "delete all alerts from yesterday" — the answer is that bi-mcp
deliberately doesn't expose `delalert`/`delclip`/`moveclip`. Point them
at the BI UI.

### Rule 5.5 — Mutating tools execute operator decisions; they never pick target values

Every shipped mutating tool takes the target value from the caller:
`bi_set_profile(profile=…)`, `bi_set_ptz_preset(preset=…)`,
`bi_set_camera(camera=…, <op>=…)`, `bi_update_record(memo=…, flags=…)`,
`bi_export_clip(path=…, startms=…)`, `bi_trigger_camera(camera=…)`.
The operator decides what's correct; the tool applies it.

A mutating tool that *picks* the target value — "audit found an outlier,
auto-resolve by writing the cohort majority" — is out of scope. The
majority isn't necessarily correct (a single outlier camera may have
narrower profiles on purpose). Surface the deviation, ask the user to
confirm intent, and stop.

The matching read-side pattern: tools like `bi_audit_actions` and
`bi_get_actionset` report state without ranking values. They show
"SecCam_2 has profiles=[1,2,3], other 9 cameras have [1..6]" — not
"SecCam_2 is wrong."

When proposing a new tool, ask: does this require the agent to choose
what the right value is? If yes, redesign it so the caller passes
the choice — or stop at surfacing the question.

### Rule 6.5 — `bi_export_clip` lifecycle ends outside the export queue

Verified live 2026-05-18: a small (5s) export completes in <8s on this
install. Once BI marks the job `done`, the export record **graduates out
of the export-queue namespace** into the regular clip database. Symptoms:

  * `bi_export_clip mode="status" path=@<new_record>` starts returning
    `{'status': 'Clip not BVR'}` from BI (it's an MP4 now, not a queue
    entry).
  * `bi_export_clip mode="list"` no longer lists it.
  * `bi_get_clip_info path=@<new_record>` returns the produced MP4 with
    its real filesize, duration, and filetype like `mp4 H264 New.Clipboard`.

The right polling pattern:

```
create_resp = bi_export_clip(mode="create", ...)
new_record  = create_resp["item"]["path"]
loop:
    s = bi_export_clip(mode="status", path=new_record)
    if not s["ok"]:           # BI errored OR the record graduated
        break
    if s["item"]["status"] in ("done", "error"):
        break
    sleep / re-poll
# Whether the loop broke on error or done, verify by clip-info:
clip = bi_get_clip_info(path=new_record)
# clip.filesize tells you the export actually landed
```

Don't treat "status returned a BI error" as failure on its own — also
check `bi_get_clip_info`. The export probably succeeded.

**`raw=true` nuance**: passing `raw=true` on `mode="status"` returns the
verbatim BI payload, which means the graduation case **re-raises** the
underlying `BiError` instead of synthesizing the `{ok:false}` envelope.
The shaped path (default) is the ergonomic one; `raw=true` exists for
debugging the wire protocol and must show what BI actually returned —
which, post-graduation, is an error. If you want a clean ok/false signal,
don't pass `raw=true`.

### Rule 7 — `bi_update_record` auto-preserves `flagged` on memo writes

Verified live 2026-05-20 on BI 5.9.9.71: sending `update` with only
`memo` (no `flags`/`mask`) **clears the `flagged` bit** on the record as
a side effect of the BI cmd. Other named bits weren't observed to drift.

To protect curation state, `bi_update_record` **auto-preserves the
existing `flagged` bit** on every memo write that doesn't set it, by default. The tool
pre-reads `flags` via `clipstats`, then synthesizes a `(flags, mask)`
pair that pins the `flagged` bit to its current value before sending
`update`. The response includes `flagged_auto_preserved: true` when
this happens.

```
# Default — auto-preserve is on. flagged stays whatever it was.
bi_update_record(path=alert_path, memo="new memo")
# → response includes flagged_auto_preserved: true
```

Two opt-outs:

* Pass `preserve_flagged=false` for raw BI semantics (memo-only writes
  will clear flagged again).
* Set the bit yourself (`flagged=true/false`, or a raw `mask` that includes
  2) and the tool sends what you asked for. Other flag args (`protected`,
  `archive`, `export_flag`) don't switch auto-preserve off.

The verify step compares the whole record: the memo and all four named bits must
be the old values plus what you asked for. Anything else that changed comes back
as `verified: false` with the side effect named. Only `flagged` under
`preserve_flagged=false` is exempt, and only on a memo write. A change made by someone else (or by Blue
Iris's AI) between the two reads shows up the same way.

`verified` is always present. Once BI accepted the write, a failed verify read
or a mismatch is reported as `verified: false` + `verify_error_kind` (Rule 2),
not raised, so `previous_memo` / `previous_flags` are there to revert with.
Only `raw=true` raises, with the previous values in the message. A write whose
reply was lost is reported the same way, with `ok: false`.

### Rule 8 — `bi_set_camera` op-specific gotchas

- **enable**: either way, BI also resets the camera's own profile and lock, and turning it back on does not restore them. The response carries `previous_profile` and `previous_lock`; put an override back with `profile`+`lock`.
- **output**: the BI reply echoes the *pre-write* value, not the new one. The tool re-reads `bi_get_camera_config` to verify — do not interpret the raw reply value as the post-write state.
- **audio**: toggling audio restarts the camera's stream (~1-2s reconnect lag). Don't follow immediately with a state-sensitive read.
- **profile+lock**: setting `profile=-1` on an *enabled* camera is silently coerced to 0 (scheduled) by BI. Only works as "hold at -1" on a *disabled* camera. Verify the post-write value rather than assuming the requested profile landed.
- **pause**: verified against the seconds left before, plus the time added, minus the time passed (5 s slack). Adding time to an indefinite pause counts as landed only if the read-back is about the time added. If it still shows indefinite, it comes back `verified: false`. Pause codes are *additive* (bitmask). Probe with `bi_get_camera_config` to see the current `pause` value before setting, or you may clear a pause set by a different caller.
- **reset**: this is a *stream reload*, NOT a counter or alert reset. Use it only when a camera feed is stuck. Tool refuses upfront if camera is offline.
- **reboot**: end-to-end ~75s on this install (10s for BI to mark offline + ~65s for the camera to return). The verify window is only 10s, so `{ok: true, verified: false}` in the response is expected and normal — BI accepted the reboot cmd, the dip just happened outside the sampling window. **Do NOT re-fire the cmd on `verified: false`** (that would mean a second hardware power cycle). Poll `bi_list_cameras` until `isOnline` cycles false→true to confirm.
- **All ops require admin**: `bi_set_camera` always routes through the admin client. `BI_ADMIN_USER` and `BI_ADMIN_PASS` must be set.

### Rule 6 — `bi_export_clip` needs the `clipcreate` user permission

The BI `export` cmd is gated on the per-user **`clipcreate`** capability
(manual § *login* reply table: "may take snapshots, start manual recording,
export/convert clips"), **not on the admin flag**. A user can have
`admin=true` and still get BI's `Access denied` here. Check
`bi_get_session()["clipcreate"]` before calling; if false, point the user
at BI → Settings → Users → \<the user\> → enable **"Create clips"**
(manual § 6605: the Create clips privilege gates "snapshots, manual video
recordings, or to crop and export video"). This applies to whichever
account `bi_export_clip` routes through (it goes admin-side, so that's
`BI_ADMIN_USER` if explicit-admin is configured, otherwise `BI_USER`).

---

## Error taxonomy

Typed exceptions raised by tool dispatch surface as JSON via
`BiError.to_dict()`. Each carries a `kind` discriminator and a `hint`.
The mapping to `ErrorCode`:

| `BiError` kind       | `ErrorCode`           | When                                            | What to do                                            |
| -------------------- | --------------------- | ----------------------------------------------- | ----------------------------------------------------- |
| `unreachable`        | `BI_UNREACHABLE`      | BI host down / port wrong                       | Surface to user; check BI_HOST/BI_PORT                |
| `auth`               | `AUTH_FAILED`         | Read-user login rejected, or a cmd failed with an explicit auth-class reason even after re-login | Surface; check BI_USER/BI_PASS                        |
| `admin_auth`         | `ADMIN_AUTH_FAILED`   | Same, on the admin client                       | Surface; check BI_ADMIN_USER/BI_ADMIN_PASS            |
| `admin_required`     | `ADMIN_REQUIRED`      | Admin cmd called with no admin client           | Surface; tell user to set admin creds                 |
| `not_found`          | `CAMERA_NOT_FOUND` etc| Camera/alert/clip doesn't exist                 | Don't retry — fix the input                           |
| `bad_request`        | `VALIDATION_FAILED`   | Tool arg shape wrong                            | Don't retry — fix the call                            |
| `mutations_disabled` | `MUTATIONS_DISABLED`  | Mutation invoked w/ flag off (defensive)        | Surface; tell user to set the env flag                |
| `stale_reg`          | `STALE_REG`           | .reg file >7 days old                           | Surface as a warning; recommend re-export             |
| `bi_error`           | `BI_ERROR`            | Anything else from BI                           | Surface verbatim; log for diagnosis                   |

**Retry rules:** transient session-expiry is handled inside `BiClient.call`
(one auto re-login + retry, taken only when the fail reason is auth-class
or unclassifiable — except that an unclassifiable fail on a MUTATING cmd
(trigger, update; `ptz` with `button`; status/camconfig/export when carrying
write keys — a `ptz` read with only `camera` still retries)
raises `BiError` without a retry, since a re-POST could execute it twice;
non-auth failures like "Access denied" — per-cmd
capability gating on a valid session — raise immediately without a retry).
Beyond that, the agent should NOT retry — all the typed errors above are
durable failures that need a different input or a config fix.

---

## Naming convention

`bi_<verb>_<noun>`. Canonical verbs:

- `get_` — single object, by id (`bi_get_status`, `bi_get_camera_config`,
  `bi_get_clip_info`)
- `list_` — collection (`bi_list_cameras`, `bi_list_alerts`,
  `bi_list_clips`, `bi_list_log`)
- `set_` — mutate state (`bi_set_profile`, `bi_set_ptz_preset`)
- `trigger_` — fire-and-forget action (`bi_trigger_camera`)

When adding a new tool, pick one of these verbs. If none fit, update this
section in the same PR.

---

## Anti-patterns

### ❌ Re-fetching static facts

```
bi_list_cameras()  → walk for IP / role / friendly-name of SecCam_3
```

Those are in `project_camera_roster.md` and don't change without an
explicit user action. Use `bi_list_cameras` for state (online, FPS,
bitrate, alert counts), not identity.

### ❌ Calling `bi_get_camera_config` for trigger zones / AI thresholds

`camconfig` exposes about 15 top-level fields. Trigger zones, per-class
confidence thresholds, and per-preset flags all live in the `.reg`
hive. Use `bi_get_reg` with the appropriate `key_path`.

### ❌ Sending `button=-1` to query PTZ status

The `ptz` cmd treats *any* `button` value as a write. Omit `button`
entirely to query state — that's what `bi_get_ptz_status` does. Never
pass `button` from outside `bi_set_ptz_preset`.

### ❌ Converting `offset` to a datetime

In both `bi_list_alerts` and `bi_get_clip_info`, `offset` is
**milliseconds within the parent clip**, NOT a Unix timestamp. The
shaper deliberately doesn't ISO-format it.

### ❌ Looping `bi_trigger_camera` to "make sure" a config change works

One call. If it didn't land, fix the config — don't pile up alerts.

### ❌ Flipping profiles and forgetting to revert

`bi_set_profile` is global. If you're A/B testing, capture
`previous_profile` from the response and flip back before turn end.

### ❌ Calling `bi_list_log` without `since` for camera-scoped debugging

BI's log buffer holds thousands of entries (3.8k+ on a typical install).
`since="-15m"` — or an explicit timestamp from `bi_list_alerts` — returns a
fraction of that and avoids client-side scanning the full buffer for a
substring match. A `warning` is emitted in the response envelope when
filters run without a time bound. Clone cameras (e.g. `SecCam_11AI` cloned
from `SecCam_11`) log under their own short names; query each by its actual
name rather than expecting prefix-match magic.

---

## Adding a new tool

1. Decide what BI cmd it wraps (`BlueIris_Manual.md` § *JSON Interface*).
2. Pick a name in `bi_<verb>_<noun>` form. Update this file's
   tool-inventory table.
3. Create or extend `src/bi_mcp/tools/tools_<domain>.py`. Match the
   docstring + decorator + register style in `tools_status.py`.
4. Add a shaper in `shapers.py` if the response needs trimming.
5. If the cmd is admin-gated, route through `client.admin_call(...)`
   and raise `BiAdminRequired` when admin isn't configured.
6. If the cmd mutates state, put the tool in `tools_mutations.py`
   (auto-skipped without `BI_MCP_ALLOW_MUTATIONS=1`) and set
   `destructiveHint=true` in annotations.
7. `bi-mcp-server check` should pass; `bi-mcp-server <new_tool> --…`
   should return shaped data.

---

## Tests as a fixture-gap todo list

The pytest suite under `tests/unit/` runs via an advisory PostToolUse hook
(loud on fail, silent on pass, never blocks). When a test is intentionally
left red as a self-describing reminder of work to do, the failure message
should name exactly what's missing so future-you sees the todo every time
the suite runs.

Prefer **walk-the-production-hives** style assertions over synthetic
fixtures where possible (see `test_production_hives_cover_every_mapped_action_type`).
Real `.reg` exports renew themselves as the install evolves; a synthetic
fixture freezes the moment it's committed and drifts from reality.

This red-as-todo pattern only works while known-stuck failures stay rare.
**If the count of intentionally-failing tests grows past ~3, convert them
to `pytest.mark.xfail(strict=True)`** — that keeps the suite green for
real regressions while still flipping to `XPASS`-fail the moment the gap
is closed. Without that conversion, red-as-a-todo blurs into noise and
real regressions get missed.

### CI matrix (`.github/workflows/ci.yml`)

`server.py` supports both MCP SDK generations (1.x low-level decorators, 2.x
constructor kwargs), but a venv holds one SDK at a time, so locally half that
surface is always dark. CI runs the suite twice on Python 3.12, against mcp
`1.27.1` and `2.1.1`. Packaging pins `mcp>=2.1.1,<3`, so a local checkout is a
2.x box and the 13 tests gated behind `@_needs_1x_decorator` skip there; that
is expected, not a gap. The `.github/ci_sdk_gate.py` plugin fails the 1.x leg
if those 13 skip instead of execute, so the leg cannot pass vacuously.

| Environment | 1x-gated tests | Note |
| ----------- | -------------- | ---- |
| local / CI 2.x leg | skip (0 executed) | expected on `mcp>=2.1.1` |
| CI 1.x leg | 13 executed | gate fails the run otherwise |

Dev deps are a PEP 735 `[dependency-groups]`, **not** an extra: `pip install
-e ".[dev]"` installs nothing and exits 0. Use `pip install -e .` then `pip
install --group dev` (pip >= 25.1), or `uv sync`.

---

## Version handling

bi-mcp doesn't pin a BI version or refuse to connect to mismatched
builds. The connected version is logged at startup; the `raw=true`
escape hatch on every tool is the graceful-degradation path if a
response shape changes in a future build. If something breaks on a new
BI version, fix it forward — don't add compat shims.
