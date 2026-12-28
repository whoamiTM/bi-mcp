# bi-mcp — reference

Lookup tables and contributor notes split out of [AGENTS.md](AGENTS.md), which holds the
operating rules. Read the section you need.

---

### Action-set decoder coverage

`bi_get_actionset` decoder tables were built empirically from this install
(Pass 1, 2026-05-17, 11 cameras, 28 action entries), then expanded against
jaydeel's authoritative PowerShell decoders on ipcamtalk thread 85627
(2026-05-21), and closed out 2026-05-24 by diffing a throwaway clone
fixture with one row of every action kind (`cam settings/clone_seccam_10_test.reg`
in the parent repo, commit `d43b63f`). All 13 action kinds in BI 5.9.9.71
now have per-type payload decoders. The `type` integers in use are
0-13 (12 = do_command); 14+ unused. Coverage now:

| Field            | Mapped values                                                                   | Still missing                          |
| ---------------- | ------------------------------------------------------------------------------- | -------------------------------------- |
| `type`           | 0-13 full map (sound, push, run, web, email, sms, phone, dio, toast, ftp, shield, schedule, do_command, wait) with per-kind payload field decode | —                                      |
| `command`        | PTZ presets 2201-2456, action sets 33203-33210, brightness/contrast/gain ranges, PTZ speed/outputs, ~60 individual codes | any code not in jaydeel's table        |
| `web_proto1`     | 0=http, 1=https, 2=mqtt (full; no TCP option exists)                            | —                                      |
| `run_action`     | 0=run_program, 1=write_file_append, 2=write_file_replace, 3=delete_file         | —                                      |
| `trig_allzones`  | 0=exact, 1=all, 2=any                                                           | —                                      |
| `profiles`       | bits 0-7 → profiles 0-7 (profile 0 = "Inactive"); legacy sentinel 46 = no profiles | —                                  |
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
- `update_` — edit fields on one record (`bi_update_record`)
- `export_` — submit and poll an export job (`bi_export_clip`)
- `audit_` / `explain_` — read-only analysis (`bi_audit_actions`,
  `bi_explain_alert_chain`)

When adding a new tool, pick one of these verbs. If none fit, update this
section in the same PR.

---

## Adding a new tool

1. Decide what BI cmd it wraps (`BlueIris_Manual.md` § *JSON Interface*).
2. Pick a name in `bi_<verb>_<noun>` form. Update the
   tool-inventory table in AGENTS.md.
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
(on failure it exits 2 so Claude sees the output; silent on pass; the edit itself is kept).
It fires only on Edit/Write in a session started in this repo: after a shell edit, or from another
folder, run the tests yourself. When a test is intentionally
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
