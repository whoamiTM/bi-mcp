"""Regression tests for the profile-sync passthrough annotation in shape_reg.

BI's UI exposes a "Sync this profile with profile 1" checkbox on the
Alerts/Motion/AI/Clips/Watchdog pages for profiles 2-7. When checked, BI
either omits the `<Page>\\<N>` subkey entirely or writes it with
`sync: 1, camsync: ""` — in both cases the live config for profile N is
whatever `<Page>\\1` contains.

shape_reg annotates the materialized passthroughs with
`_synced_with: "profile_1"` so LLM callers don't misread the (stale)
fields under those subkeys as the active config. This was discovered on
2026-05-25 when SecCam_11's `AI\\2` and `AI\\3` were reported to the user
as "standalone profiles with `camsync` blank" instead of being recognized
as sync-with-1 passthroughs.

Fixtures: clone_seccam_10 (sync UNCHECKED via UI) and clone_seccam_10_test
(sync CHECKED — the default state). Diff revealed the encoding empirically.
"""

from __future__ import annotations

import os
import shutil
import time

import pytest

from bi_mcp import reg
from bi_mcp.reg import parse_reg
from bi_mcp.tools import tools_actionset, tools_reg
from tests.conftest import available_reg_shorts, reg_dir, requires_fixture, requires_reg_hives

from bi_mcp.shapers import (
    _PROFILE_SYNC_PAGES,
    _annotate_profile_sync_passthroughs,
    _is_profile_sync_passthrough,
    shape_reg,
)


def _shaped(camera_short: str) -> dict:
    """Shape a real hive, skipping the caller if that hive isn't available.

    The hives are local-only (gitignored — they carry `ippw` credentials),
    so on an external clone these tests skip rather than fail. The
    table-driven tests above still run everywhere: they use synthetic dicts
    and are the ones that actually pin the classifier contract.
    """
    requires_fixture(camera_short)
    parsed, age_days = parse_reg(camera_short)
    return shape_reg(parsed, camera_short=camera_short, mtime_age_days=age_days)


# ---------------------------------------------------------------------------
# Table-driven unit tests exercise the classifier and annotator directly
# with synthetic dicts; fixture-based tests below walk the real .reg hives.
# ---------------------------------------------------------------------------


# (key, val, expected) — val is the inner subdict.
_CLASSIFIER_CASES: list[tuple[str, dict, bool]] = [
    # --- positives: sync=1, camsync='', profile-N for N >= 2 ---
    ("Alerts\\2",   {"sync": 1, "camsync": ""},                   True),
    ("Alerts\\7",   {"sync": 1, "camsync": ""},                   True),
    ("AI\\2",       {"sync": 1, "camsync": "",  "smart": 32763},  True),
    ("Clips\\3",    {"sync": 1, "camsync": ""},                   True),
    ("Watchdog\\2", {"sync": 1, "camsync": ""},                   True),

    # --- Motion off-by-one positives: N >= 1 ---
    ("Motion\\1",   {"sync": 1, "camsync": ""},                   True),  # profile 2
    ("Motion\\6",   {"sync": 1, "camsync": ""},                   True),  # profile 7

    # --- negatives: sync != 1 ---
    ("Alerts\\2",   {"sync": 0, "camsync": ""},                   False),
    ("AI\\3",       {"sync": 0, "camsync": "SecCam_1"},           False),  # own settings
    ("Motion\\1",   {"sync": 0, "camsync": ""},                   False),

    # --- positives: a leftover camsync. Only profile 1 can copy a camera, so on
    # any other profile the name does nothing (manual § Configuration
    # Synchronization) ---
    ("Alerts\\3",   {"sync": 1, "camsync": "SecCam_1"},           True),
    ("AI\\2",       {"sync": 1, "camsync": "OtherCam"},           True),
    ("Motion\\2",   {"sync": 1, "camsync": "SecCam_1"},           True),
    ("Alerts\\1",   {"sync": 1, "camsync": "SecCam_1"},           False),  # profile 1: copies a camera
    ("Motion",      {"sync": 1, "camsync": "SecCam_1"},           False),  # profile 1

    # --- negatives: profile 1 (sync target, not source) ---
    ("Alerts\\1",   {"sync": 1, "camsync": ""},                   False),
    ("AI\\1",       {"sync": 1, "camsync": ""},                   False),
    ("Clips\\1",    {"sync": 1, "camsync": ""},                   False),
    ("Watchdog\\1", {"sync": 1, "camsync": ""},                   False),
    # Motion's unnumbered top-level key is profile 1 — never a passthrough.
    ("Motion",      {"sync": 1, "camsync": ""},                   False),

    # --- negatives: non-profile-sync page ---
    ("PTZ\\2",      {"sync": 1, "camsync": ""},                   False),
    ("Alerts\\OnTrigger\\3", {"sync": 1, "camsync": ""},          False),  # action row, depth > 2
    ("Schedule\\2", {"sync": 1, "camsync": ""},                   False),

    # --- negatives: malformed tail ---
    ("AI\\foo",     {"sync": 1, "camsync": ""},                   False),
    ("AI\\2a",      {"sync": 1, "camsync": ""},                   False),

    # --- negatives: val isn't a dict ---
    ("AI\\2",       None,                                          False),  # type: ignore[list-item]
]


@pytest.mark.parametrize("key, val, expected", _CLASSIFIER_CASES)
def test_classifier_table(key: str, val, expected: bool) -> None:
    """_is_profile_sync_passthrough returns True iff the row meets all
    four encoding rules (page in set, tail is digit, N meets per-page
    minimum, sync==1). One row per case so failures point
    at the exact rule violated."""
    assert _is_profile_sync_passthrough(key, val) is expected, (
        f"classifier mismatch for {key!r} → {val!r}"
    )


def test_annotator_does_not_mutate_input() -> None:
    """The annotator must not mutate `parsed` or any inner subdict.

    Codex flagged the original in-place mutation as a latent risk if the
    caller reuses `parsed` after shaping (e.g. for raw views or caching).
    Build a parsed dict, snapshot it deeply, run the annotator, assert
    the snapshot still matches.
    """
    import copy
    parsed = {
        "Alerts\\2": {"sync": 1, "camsync": ""},
        "AI\\3":     {"sync": 1, "camsync": "", "smart": 32763},
        "Motion\\1": {"sync": 1, "camsync": ""},
        "Alerts\\1": {"sync": 0, "camsync": "SecCam_1"},  # control: not touched
    }
    snapshot = copy.deepcopy(parsed)
    out = _annotate_profile_sync_passthroughs(parsed)
    assert parsed == snapshot, "annotator must not mutate input dict or inner subdicts"
    # Annotation must be present in output.
    assert out["Alerts\\2"]["_synced_with"] == "profile_1"
    assert out["AI\\3"]["_synced_with"] == "profile_1"
    assert out["Motion\\1"]["_synced_with"] == "profile_1"
    # Non-passthrough rows passed through by reference (no copy needed).
    assert out["Alerts\\1"] is parsed["Alerts\\1"]
    # Annotated rows must be distinct objects from the input.
    assert out["Alerts\\2"] is not parsed["Alerts\\2"]


def test_annotator_returns_same_keys() -> None:
    """The output dict's key set must equal the input's — annotation
    never adds or drops top-level entries."""
    parsed = {
        "Alerts\\2": {"sync": 1, "camsync": ""},
        "Alerts\\1": {"sync": 0, "camsync": ""},
        "PTZ":       {"foo": "bar"},
        "Motion":    {"sync": 0, "camsync": "SecCam_1"},
        "state":     {"x": 1},
    }
    out = _annotate_profile_sync_passthroughs(parsed)
    assert set(out.keys()) == set(parsed.keys())


def test_shape_reg_does_not_mutate_input() -> None:
    """End-to-end check: shape_reg's pipeline must preserve the input.

    Belt-and-suspenders on top of test_annotator_does_not_mutate_input —
    catches regressions where a future refactor reintroduces mutation in
    shape_reg's outer flow rather than the helper.
    """
    import copy
    parsed = {
        "Alerts\\2": {"sync": 1, "camsync": ""},
        "Motion\\1": {"sync": 1, "camsync": ""},
    }
    snapshot = copy.deepcopy(parsed)
    shape_reg(parsed, camera_short="TestCam", mtime_age_days=0.0)
    assert parsed == snapshot


def test_passthrough_marker_present_on_sync1_blank_camsync() -> None:
    """A profile-N subkey with sync=1 and empty camsync gets `_synced_with: profile_1`."""
    out = _shaped("clone_seccam_10_test")
    data = out["data"]
    # clone_seccam_10_test has Alerts\2..7 all with sync=1, camsync=""
    matched = 0
    for n in range(2, 8):
        key = f"Alerts\\{n}"
        if key not in data:
            continue
        matched += 1
        entry = data[key]
        assert entry.get("sync") == 1 and entry.get("camsync", "") == "", (
            f"Fixture changed shape — {key} should still be sync=1, camsync=''"
        )
        assert entry.get("_synced_with") == "profile_1", (
            f"{key} should be annotated as sync-with-profile_1 passthrough"
        )
    # POSITIVE CONTROL. Every assertion above sits behind `if key not in
    # data: continue`, so with no matching rows the loop body never runs and
    # the test passes having proved nothing — green on a `_shaped` stubbed to
    # return `{"data": {}}`, or on a parser that silently stopped emitting
    # profile subkeys. The instrument has to be shown live before its silence
    # counts as a pass. Skipping when the hive is absent is `requires_fixture`'s
    # job (in `_shaped`); reaching here with zero rows means the hive parsed
    # but the data is gone, which is a real failure, not a skip.
    assert matched, (
        "No Alerts\\2..7 rows found in clone_seccam_10_test — the annotation "
        "assertions above never executed, so this test proved nothing. Either "
        "the fixture lost its profile subkeys or parsing/shaping is returning "
        "no profile data."
    )


def test_passthrough_marker_absent_when_sync_zero() -> None:
    """A profile-N subkey with sync=0 is NOT a passthrough — no marker."""
    out = _shaped("clone_seccam_10")
    data = out["data"]
    # clone_seccam_10 has Alerts\3 with sync=0, camsync='SecCam_1' (own settings)
    entry = data.get("Alerts\\3")
    if entry is None:
        pytest.skip("Fixture no longer has Alerts\\3 — un-skip after re-export")
    assert entry.get("sync") == 0, "Fixture changed — Alerts\\3 should be sync=0"
    assert "_synced_with" not in entry, (
        f"Alerts\\3 has sync=0 (its own settings), must NOT be marked as profile-1 passthrough"
    )


def test_every_copied_profile_in_the_exports_is_marked() -> None:
    """The live profile was the one missed: it had an old camera name in camsync."""
    requires_reg_hives()
    leftover = 0
    for short in available_reg_shorts():
        for key, entry in _shaped(short)["data"].items():
            page, _, tail = key.partition("\\")
            if page not in _PROFILE_SYNC_PAGES or not tail.isdigit():
                continue
            other_profile = int(tail) >= (1 if page == "Motion" else 2)
            copied = other_profile and entry.get("sync") == 1
            assert not copied or entry.get("_synced_with"), (short, key)
            assert entry.get("sync") == 1 or "_synced_with" not in entry, (short, key)
            leftover += copied and bool(entry.get("camsync"))
    if not leftover:
        pytest.skip("No export has a copied profile with a leftover camsync")


_PEER = "SecCam_2 (its settings for the same profile)"


@pytest.mark.parametrize(("first", "third"), [("Alerts\\1", "Alerts\\3"), ("Motion", "Motion\\2")])
def test_profile_1_copying_a_camera_names_the_camera(first, third) -> None:
    """Then Blue Iris uses the other camera's same profile, not this camera's
    profile 1 (manual § Configuration Synchronization, Camera synchronization)."""
    copied = {"sync": 1, "camsync": "SecCam_9"}
    parsed = {
        first: {"sync": 1, "camsync": "SecCam_2"},
        third: copied,
        "AI\\1": {"sync": 0, "camsync": "SecCam_2"},
        "AI\\3": copied,
    }
    data = shape_reg(parsed, camera_short="SecCam_1", mtime_age_days=0.0)["data"]
    assert data[first]["_synced_with"] == data[third]["_synced_with"] == _PEER
    assert data["AI\\3"]["_synced_with"] == "profile_1"  # each page has its own
    assert "_synced_with" not in data["AI\\1"]


@pytest.mark.parametrize(
    "own",
    [{"sync": 0, "camsync": "SecCam_2"}, {"sync": 1, "camsync": ""}, {"sync": 1, "camsync": "SecCam_1"}],
)
def test_profile_1_not_copying_a_camera(own) -> None:
    parsed = {
        "Alerts\\1": own,
        "Alerts\\3": {"sync": 1, "camsync": "SecCam_9"},
        "Alerts\\4": {"sync": 0},
    }
    data = shape_reg(parsed, camera_short="SecCam_1", mtime_age_days=0.0)["data"]
    assert data["Alerts\\3"]["_synced_with"] == "profile_1"
    assert "_synced_with" not in data["Alerts\\1"]
    assert "_synced_with" not in data["Alerts\\4"]


@pytest.mark.parametrize(
    ("first", "label"),
    [
        ({"sync": 1, "camsync": "SecCam_2"}, _PEER),
        ({"sync": 0, "camsync": "SecCam_2"}, "profile_1"),
        (None, "profile_1"),
    ],
)
@pytest.mark.parametrize(
    ("asked", "first_page"), [("Alerts\\3", "Alerts\\1"), ("Motion\\2", "Motion")]
)
def test_reading_one_profile_knows_what_profile_1_copies(monkeypatch, asked, first_page, first, label) -> None:
    """The one page asked for can't show it, so the whole hive comes with it."""
    part = {asked: {"sync": 1, "camsync": "SecCam_9"}}
    whole = {**part, **({first_page: first} if first else {})}
    monkeypatch.setattr(tools_reg.reg_mod, "parse_reg_with_whole", lambda *a, **k: (part, whole, 0.0))
    out = tools_reg._tool_get_reg(None, {"camera": "SecCam_1", "key_path": asked})
    assert out["data"] == {asked: {"sync": 1, "camsync": "SecCam_9", "_synced_with": label}}


def test_part_whole_and_age_come_from_one_read(monkeypatch, tmp_path) -> None:
    """A refresh can replace the export between two reads: the label would then
    describe another file than the settings beside it."""
    requires_reg_hives()
    short = available_reg_shorts()[0]
    export = tmp_path / f"{short}.reg"
    shutil.copy2(reg_dir() / export.name, export)
    os.utime(export, (time.time() - 86400 * 30,) * 2)
    monkeypatch.setenv("BI_MCP_REG_DIR", str(tmp_path))
    real, opened = reg.Registry.Registry, []

    def open_then_replace(f):
        hive = real(f)
        opened.append(hive)
        new = tmp_path / "new"
        new.write_bytes(b"not a hive")
        new.replace(export)
        return hive

    monkeypatch.setattr(reg.Registry, "Registry", open_then_replace)
    part, whole, age = reg.parse_reg_with_whole(short, "Alerts")
    assert len(opened) == 1
    assert part and part == {k: v for k, v in whole.items() if k.split("\\")[0] == "Alerts"}
    assert len(whole) > len(part) and round(age) == 30


def test_profile_1_never_annotated() -> None:
    """Profile 1 is the source of sync, not a target — never gets the marker.

    Profile 1's `sync`/`camsync` pair means cross-camera sync (to a peer
    camera), which is a different mechanism. We only annotate N>=2.
    """
    out = _shaped("clone_seccam_10_test")
    data = out["data"]
    for page in _PROFILE_SYNC_PAGES:
        key = f"{page}\\1"
        entry = data.get(key)
        if entry is None:
            continue
        assert "_synced_with" not in entry, (
            f"{key} (profile 1) must never be marked as profile-1 passthrough"
        )


def test_motion_off_by_one_is_handled() -> None:
    """Motion uses off-by-one numbering: `Motion` = profile 1, `Motion\\1` = profile 2.

    Codex caught a bug where the original implementation blanket-skipped
    `N < 2`, so synced Motion profile 2 (stored at `Motion\\1`) never got
    annotated. Pin the per-page minimum-N rule via a fixture that exhibits
    sync=1,camsync="" on `Motion\\<N>` for N>=1.
    """
    out = _shaped("clone_seccam_10_test")
    data = out["data"]
    # In clone_seccam_10_test, Motion\2..6 all have sync=1, camsync=''.
    # These represent profiles 3..7 per BI's off-by-one numbering.
    annotated_any = False
    for n in range(2, 7):
        key = f"Motion\\{n}"
        entry = data.get(key)
        if entry is None:
            continue
        if entry.get("sync") == 1 and entry.get("camsync", "") == "":
            assert entry.get("_synced_with") == "profile_1", (
                f"{key} (profile {n+1}) should be annotated as profile-1 passthrough"
            )
            annotated_any = True
    assert annotated_any, (
        "Fixture clone_seccam_10_test should expose at least one synced "
        "Motion\\<N> entry to exercise this case — re-check fixture or rule"
    )


def test_motion_no_number_key_never_annotated() -> None:
    """`Motion` with no profile number IS profile 1 — must never be marked passthrough.

    The off-by-one fix opens `Motion\\1` for annotation, but the unnumbered
    `Motion` key still represents profile 1 (the sync target). It must
    remain unannotated even if it has a sync/camsync pair (which it does,
    for cross-camera sync).
    """
    out = _shaped("clone_seccam_10_test")
    motion = out["data"].get("Motion")
    if motion is None:
        pytest.skip("Fixture has no top-level Motion key — encoding rule untested")
    assert "_synced_with" not in motion, (
        "Top-level `Motion` (profile 1) must never be marked as profile-1 passthrough"
    )


def test_non_profile_pages_not_annotated() -> None:
    """Subkeys outside the per-profile pages never get the marker.

    E.g. `Alerts\\OnTrigger\\3` is action row 3, not profile 3. Its
    `sync`/`camsync` fields (if any) mean nothing in profile-sync terms.
    """
    out = _shaped("clone_seccam_10_test")
    data = out["data"]
    for key, entry in data.items():
        if not isinstance(entry, dict):
            continue
        parts = key.split("\\")
        if len(parts) != 2:
            continue
        page, tail = parts
        if page in _PROFILE_SYNC_PAGES:
            continue
        assert "_synced_with" not in entry, (
            f"{key} is not on a per-profile page — must not be marked passthrough"
        )


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize(
    ("asked", "section", "peer"),
    [
        ("Alerts\\OnTrigger", "Alerts\\1", "b"),
        ("Alerts\\OnTrigger\\0", "Alerts\\1", "b"),
        ("Alerts\\OnReset\\0", "Alerts\\1", "b"),
        ("Watchdog", "Watchdog\\1", "b"),
        ("AI\\1\\staticobjects\\0", "AI\\1", "b"),
        ("Motion\\1\\x", "Motion\\1", ""),
    ],
)
def test_no_key_of_a_copied_page_is_shown_unmarked(monkeypatch, asked, section, peer, raw) -> None:
    """Only the numbered pages were marked, not the action rows and other keys."""
    part = {asked: {"enabled": 1}}
    for sync in (1, 0):
        whole = {**part, section: {"sync": sync, "camsync": peer}}
        monkeypatch.setattr(tools_reg.reg_mod, "parse_reg_with_whole", lambda *a, w=whole, **k: (part, w, 0.0))
        out = tools_reg._tool_get_reg(None, {"camera": "a", "key_path": asked, "raw": raw})
        label = out["synced_with"].get(asked) if raw else out["data"][asked].get("_synced_with")
        assert (label or "").split(" ")[0] == ((peer or "profile_1") if sync else "")
        if raw and asked.startswith("Alerts"):
            monkeypatch.setattr(tools_actionset.reg_mod, "parse_reg", lambda *a, w=whole, **k: (w, 0.0))
            rows = tools_actionset._tool_get_actionset(None, {"camera": "a", "raw": True})
            assert (asked in rows["synced_with"]) == bool(sync)
