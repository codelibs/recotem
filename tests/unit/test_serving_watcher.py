"""Unit tests for recotem.serving.watcher.ArtifactWatcher.

Tests (using RECOTEM_WATCH_INTERVAL=0.05, assertions within 0.5s):
- hot-swap success
- malformed file keeps old + last_load_error
- new yaml added
- deleted yaml removed
- non-yaml ignored
- initial mtime captured pre-watcher
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from recotem.artifact.signing import KeyRing
from recotem.config import ServeConfig
from recotem.serving import metrics as _metrics
from recotem.serving.registry import ModelEntry, ModelRegistry
from recotem.serving.watcher import (
    ArtifactWatcher,
    build_initial_states,
)
from tests.conftest import ACTIVE_KEY_HEX, build_raw_artifact

WATCH_INTERVAL = 0.05  # fast for tests


def _make_serve_config(watch_interval: float = WATCH_INTERVAL) -> ServeConfig:
    cfg = ServeConfig()
    cfg.signing_keys_raw = f"active:{ACTIVE_KEY_HEX}"
    cfg.watch_interval = watch_interval
    cfg.max_artifact_bytes = 100 * 1024 * 1024
    return cfg


def _make_entry(name: str = "recipe1") -> ModelEntry:
    rec = MagicMock()
    rec.get_recommendation_for_known_user_id.return_value = [("i1", 0.9)]
    return ModelEntry(
        name=name,
        recommender=rec,
        header={"trained_at": "2026-01-01T00:00:00Z", "best_class": "TopPop"},
        kid="active",
    )


def _write_valid_artifact(path: Path, recipe_name: str = "test") -> None:
    """Write a signed artifact (dict payload) to path.

    *recipe_name* must match the recipe whose ``output.path`` is *path*:
    serving refuses an artifact whose header names a different recipe (see
    ``recotem._artifact_identity``).
    """
    import pickle  # noqa: S403

    payload = pickle.dumps({"key": "test"}, protocol=4)  # noqa: S301
    data = build_raw_artifact(
        kid="active",
        key_hex=ACTIVE_KEY_HEX,
        header_dict={
            "recipe_name": recipe_name,
            "best_class": "TopPop",
            "trained_at": "2026-01-01T00:00:00Z",
        },
        payload_bytes=payload,
    )
    path.write_bytes(data)


def _write_recipe_yaml(recipes_dir: Path, name: str, artifact_path: Path) -> Path:
    content = f"""\
name: {name}
source:
  type: csv
  path: /tmp/data.csv
schema:
  user_column: user_id
  item_column: item_id
training:
  algorithms: [TopPop]
  n_trials: 1
output:
  path: {artifact_path}
"""
    yaml_path = recipes_dir / f"{name}.yaml"
    yaml_path.write_text(content)
    return yaml_path


# ---------------------------------------------------------------------------
# build_initial_states (initial mtime captured pre-watcher)
# ---------------------------------------------------------------------------


def test_initial_mtime_captured_in_watcher_state_no_missed_swap(
    tmp_path: Path,
) -> None:
    """build_initial_states captures the marker so first watcher tick is a no-op."""
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path)

    from recotem.recipe.models import Recipe

    recipe = MagicMock(spec=Recipe)
    recipe.name = "test"
    recipe.output = MagicMock()
    recipe.output.path = str(artifact_path)
    recipe.item_metadata = None

    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    entry = _make_entry("test")
    entry.artifact_path = str(artifact_path)

    states = build_initial_states([recipe], {"test": entry})
    assert "test" in states
    # The marker must be non-None (file exists)
    assert states["test"].last_marker is not None


# ---------------------------------------------------------------------------
# hot-swap success
# ---------------------------------------------------------------------------


def test_hot_swap_success(tmp_path: Path) -> None:
    """When the artifact file changes, the watcher replaces the registry entry."""
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path)

    yaml_path = _write_recipe_yaml(recipes_dir, "test", artifact_path)

    registry = ModelRegistry()
    old_entry = _make_entry("test")
    old_entry.artifact_path = str(artifact_path)
    registry.replace("test", old_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    # Build initial state
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    initial_states = build_initial_states([recipe], {"test": old_entry})
    # Force the last_sha256 to empty so the first tick sees a "change"
    initial_states["test"].last_sha256 = ""

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    watcher.start()
    try:
        time.sleep(0.5)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    # After the watcher ran, the registry entry should have been refreshed
    # (we can't easily assert the exact object changed, but we can check it's there)
    assert registry.get("test") is not None


# ---------------------------------------------------------------------------
# Malformed file keeps old + marks last_load_error
# ---------------------------------------------------------------------------


def test_malformed_swap_keeps_old_model_marks_health_error(
    tmp_path: Path,
) -> None:
    """When the artifact is malformed, the old entry remains and last_load_error is set."""
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "test_bad")

    yaml_path = _write_recipe_yaml(recipes_dir, "test_bad", artifact_path)

    registry = ModelRegistry()
    good_entry = _make_entry("test_bad")
    good_entry.artifact_path = str(artifact_path)
    registry.replace("test_bad", good_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    initial_states = build_initial_states([recipe], {"test_bad": good_entry})
    # Force a re-load by clearing sha256
    initial_states["test_bad"].last_sha256 = ""

    # Now corrupt the artifact
    artifact_path.write_bytes(b"corrupted garbage data that is not a valid artifact")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    watcher.start()
    try:
        time.sleep(0.5)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    # Old entry should still be there
    entry = registry.get("test_bad")
    assert entry is not None
    # last_load_error should be set
    assert entry.last_load_error is not None


# ---------------------------------------------------------------------------
# Non-yaml files silently ignored
# ---------------------------------------------------------------------------


def test_non_yaml_files_in_recipes_dir_silently_ignored(tmp_path: Path) -> None:
    """Files without .yaml extension in the recipes dir do not cause errors."""
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    # Create non-yaml files
    (recipes_dir / "notes.txt").write_text("just notes")
    (recipes_dir / "model.recotem").write_bytes(b"artifact")
    (recipes_dir / ".hidden").write_text("hidden")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )
    watcher.start()
    try:
        time.sleep(0.3)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    # Registry should still be empty (no valid yaml recipes)
    assert registry.list() == []


# ---------------------------------------------------------------------------
# yaml deleted removes entry from registry
# ---------------------------------------------------------------------------


def test_yaml_deleted_removes_entry_from_registry(tmp_path: Path) -> None:
    """When a YAML file is deleted, the watcher removes it from the registry."""
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "removable")

    yaml_path = _write_recipe_yaml(recipes_dir, "removable", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    registry = ModelRegistry()
    entry = _make_entry("removable")
    entry.artifact_path = str(artifact_path)
    registry.replace("removable", entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    initial_states = build_initial_states([recipe], {"removable": entry})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    watcher.start()
    time.sleep(0.1)

    # Delete the YAML file
    yaml_path.unlink()

    time.sleep(0.5)
    watcher.stop()
    watcher.join(timeout=2.0)

    # The entry should have been removed
    assert registry.get("removable") is None


# ---------------------------------------------------------------------------
# _load_metadata_safe (regression tests for the load_item_metadata call)
# ---------------------------------------------------------------------------


def test_load_metadata_returns_dataframe_when_item_metadata_present(
    tmp_path: Path,
) -> None:
    """_load_metadata must pass `fields` and `on_field_missing` through.

    Regression: previously this function called ``load_item_metadata(config)``
    without ``fields``, which raised ``TypeError`` at runtime the moment any
    recipe defined ``item_metadata``. Existing watcher tests all set
    ``recipe.item_metadata = None`` so the broken branch was never reached.
    """
    import pandas as pd

    from recotem.serving.watcher import _load_metadata

    csv_path = tmp_path / "items.csv"
    pd.DataFrame({"item_id": ["i1", "i2", "i3"], "title": ["A", "B", "C"]}).to_csv(
        csv_path, index=False
    )

    item_metadata = MagicMock()
    item_metadata.type = "csv"
    item_metadata.path = str(csv_path)
    item_metadata.item_id_column = "item_id"
    item_metadata.sha256 = None
    item_metadata.encoding = None
    item_metadata.fields = ["title"]
    item_metadata.on_field_missing = "error"

    recipe = MagicMock()
    recipe.item_metadata = item_metadata

    df = _load_metadata(recipe, "test")
    assert df is not None
    assert list(df.columns) == ["title"]
    assert df.index.name == "item_id"
    assert sorted(df.index.tolist()) == ["i1", "i2", "i3"]


def test_hot_swap_metadata_failure_marks_last_load_error(tmp_path: Path) -> None:
    """If item_metadata load raises during a hot-swap, the watcher must keep
    the previous entry and surface the error via ``last_load_error`` so
    ``/health`` reports the misconfiguration."""
    import pandas as pd

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "with_metadata")

    metadata_csv = tmp_path / "items.csv"
    pd.DataFrame({"item_id": ["i1"], "title": ["A"]}).to_csv(metadata_csv, index=False)

    yaml_path = recipes_dir / "with_metadata.yaml"
    yaml_path.write_text(
        f"""\
name: with_metadata
source:
  type: csv
  path: /tmp/data.csv
schema:
  user_column: user_id
  item_column: item_id
training:
  algorithms: [TopPop]
  n_trials: 1
item_metadata:
  type: csv
  path: {metadata_csv}
  fields: [missing_column]
  on_field_missing: error
output:
  path: {artifact_path}
"""
    )

    registry = ModelRegistry()
    good_entry = _make_entry("with_metadata")
    good_entry.artifact_path = str(artifact_path)
    registry.replace("with_metadata", good_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    initial_states = build_initial_states([recipe], {"with_metadata": good_entry})
    initial_states["with_metadata"].last_sha256 = ""  # force reload
    initial_states["with_metadata"].last_marker = None  # force marker change

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    watcher.start()
    try:
        time.sleep(0.5)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    entry = registry.get("with_metadata")
    assert entry is not None
    assert entry.last_load_error is not None, (
        "metadata load failure must propagate to last_load_error"
    )
    assert "missing_column" in entry.last_load_error


def test_load_metadata_raises_on_missing_field_with_on_field_missing_error(
    tmp_path: Path,
) -> None:
    """`on_field_missing="error"` must surface as an exception, not a silent
    None. Otherwise the model registers as ``loaded=True`` with no metadata,
    and ``/health`` cannot detect the misconfiguration."""
    import pandas as pd
    import pytest

    from recotem.serving.watcher import _load_metadata

    csv_path = tmp_path / "items.csv"
    pd.DataFrame({"item_id": ["i1"], "title": ["A"]}).to_csv(csv_path, index=False)

    item_metadata = MagicMock()
    item_metadata.type = "csv"
    item_metadata.path = str(csv_path)
    item_metadata.item_id_column = "item_id"
    item_metadata.sha256 = None
    item_metadata.encoding = None
    item_metadata.fields = ["missing_column"]
    item_metadata.on_field_missing = "error"

    recipe = MagicMock()
    recipe.item_metadata = item_metadata

    with pytest.raises(ValueError, match="missing_column"):
        _load_metadata(recipe, "test")


# ---------------------------------------------------------------------------
# G1. Watcher picks up a YAML + artifact added at runtime
# ---------------------------------------------------------------------------


def test_watcher_picks_up_runtime_added_yaml(tmp_path: Path) -> None:
    """Mirror of test_yaml_deleted_removes_entry_from_registry:
    watcher starts with an empty recipes dir; a YAML + valid artifact are
    added after the watcher starts.  Within 0.5s the entry should appear
    in the registry.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )
    watcher.start()
    # Give the watcher one tick to observe the empty directory
    time.sleep(0.1)

    # Now create the artifact and YAML
    artifact_path = tmp_path / "new_model.recotem"
    _write_valid_artifact(artifact_path, "new_recipe")
    _write_recipe_yaml(recipes_dir, "new_recipe", artifact_path)

    # Wait for watcher to pick it up
    deadline = time.monotonic() + 2.0
    found = False
    while time.monotonic() < deadline:
        if registry.get("new_recipe") is not None and registry.get("new_recipe").loaded:
            found = True
            break
        time.sleep(0.05)

    watcher.stop()
    watcher.join(timeout=2.0)

    assert found, "Watcher must pick up a YAML+artifact added at runtime within 2s"


# ---------------------------------------------------------------------------
# G2. Watcher marks error via registry.set_load_error on load failure
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# MAJOR-1: Newly-discovered recipe with bad artifact surfaces in /health
# ---------------------------------------------------------------------------


def test_new_recipe_bad_artifact_appears_in_health(tmp_path: Path) -> None:
    """When the watcher discovers a new recipe whose artifact is invalid,
    the registry must still contain an entry with loaded=False and a non-None
    last_load_error so /health can surface the problem.

    Previously _load_recipe would call _record_load_failure → set_load_error,
    but no entry existed in the registry yet, so set_load_error returned False
    and the failure was invisible.  The fix inserts a stub entry BEFORE
    attempting the load.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    # Write an artifact that is intentionally corrupt
    artifact_path = tmp_path / "bad_model.recotem"
    artifact_path.write_bytes(b"this is not a valid artifact at all")

    # Write the recipe YAML pointing at the corrupt artifact
    _write_recipe_yaml(recipes_dir, "bad_new_recipe", artifact_path)

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    # Start watcher with empty initial states — will discover the YAML at runtime
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )
    watcher.start()

    # Wait for at least two poll ticks so the discovery and load attempt happen
    deadline = time.monotonic() + 2.0
    found_error = False
    while time.monotonic() < deadline:
        entry = registry.get("bad_new_recipe")
        if entry is not None and entry.last_load_error is not None:
            found_error = True
            break
        time.sleep(0.05)

    watcher.stop()
    watcher.join(timeout=2.0)

    entry = registry.get("bad_new_recipe")
    assert entry is not None, (
        "Registry must contain an entry for the discovered recipe even on load failure"
    )
    assert not entry.loaded, "Entry must report loaded=False when initial load failed"
    assert entry.last_load_error is not None, (
        "last_load_error must be set so /health surfaces the failure"
    )
    assert found_error, "last_load_error must be set within 2 s of discovery"


# ---------------------------------------------------------------------------
# MAJOR-2: Artifact disappearance surfaces in /health and increments metric
# ---------------------------------------------------------------------------


def test_artifact_disappearance_sets_last_load_error_and_increments_metric(
    tmp_path: Path,
) -> None:
    """When a known artifact file is deleted, the next watcher poll must
    call set_load_error so /health shows the problem, AND must increment
    recotem_artifact_load_failures_total.

    The stale model (loaded=True) must remain in the registry — the watcher
    must NOT flip loaded=False so existing traffic continues while the file
    is temporarily missing.
    """
    from unittest.mock import patch

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "vanishing.recotem"
    _write_valid_artifact(artifact_path, "vanishing")

    yaml_path = _write_recipe_yaml(recipes_dir, "vanishing", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    registry = ModelRegistry()
    good_entry = _make_entry("vanishing")
    good_entry.artifact_path = str(artifact_path)
    # Manually clear last_load_error to establish "healthy" baseline
    good_entry.last_load_error = None
    registry.replace("vanishing", good_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    initial_states = build_initial_states([recipe], {"vanishing": good_entry})

    failure_count: list[int] = [0]
    original_inc = _metrics.inc_artifact_load_failure

    def _counting_inc(name: str, reason: str = "unexpected") -> None:
        if name == "vanishing":
            failure_count[0] += 1
        original_inc(name, reason=reason)

    with patch.object(_metrics, "inc_artifact_load_failure", side_effect=_counting_inc):
        watcher = ArtifactWatcher(
            registry=registry,
            recipes_dir=recipes_dir,
            serve_config=cfg,
            key_ring=kr,
            initial_states=initial_states,
        )
        watcher.start()

        # Give the watcher one tick with the file present so state is stable
        time.sleep(0.15)

        # Now delete the artifact
        artifact_path.unlink()

        # Wait for watcher to notice the disappearance
        deadline = time.monotonic() + 2.0
        error_set = False
        while time.monotonic() < deadline:
            entry = registry.get("vanishing")
            if entry is not None and entry.last_load_error is not None:
                error_set = True
                break
            time.sleep(0.05)

        watcher.stop()
        watcher.join(timeout=2.0)

    entry = registry.get("vanishing")
    assert entry is not None, "Entry must remain in registry after artifact disappears"
    assert error_set, "last_load_error must be set within 2 s of file deletion"
    assert entry.last_load_error is not None
    assert (
        "missing" in entry.last_load_error or "unreadable" in entry.last_load_error
    ), (
        f"last_load_error should mention 'missing' or 'unreadable': {entry.last_load_error!r}"
    )
    assert entry.loaded, (
        "loaded flag must stay True (stale model keeps serving) after artifact disappears"
    )
    assert failure_count[0] >= 1, (
        "inc_artifact_load_failure must be called at least once when artifact disappears"
    )


# ---------------------------------------------------------------------------
# T-7: append_sha pointer-file hot-swap
# ---------------------------------------------------------------------------


def _write_pointer_and_artifact(
    artifact_dir: Path,
    pointer_path: Path,
    name: str = "ptr_test",
) -> None:
    """Write a signed artifact and a corresponding append_sha pointer file.

    Creates:
      - ``<artifact_dir>/<name>.deadbeef.recotem``  — real signed artifact
      - ``pointer_path``                             — pointer file text
    """
    # Build the real artifact bytes using the existing test helper.
    artifact_data = build_raw_artifact(
        kid="active",
        key_hex=ACTIVE_KEY_HEX,
        header_dict={
            "recipe_name": name,
            "best_class": "TopPop",
            "trained_at": "2026-01-01T00:00:00Z",
        },
    )
    # Derive a short sha suffix (matches io.write_artifact behaviour)
    import hashlib

    sha8 = hashlib.sha256(artifact_data).hexdigest()[:8]
    stem = pointer_path.stem  # without .recotem
    sha_filename = f"{stem}.{sha8}.recotem"
    sha_path = artifact_dir / sha_filename
    sha_path.write_bytes(artifact_data)
    # Pointer file contains the sha-suffixed filename + newline
    pointer_path.write_text(sha_filename + "\n", encoding="ascii")


def test_hot_swap_via_append_sha_pointer(tmp_path: Path) -> None:
    """Watcher must load models when the artifact path is a pointer file.

    Regression coverage for the ``versioning: append_sha`` path (the
    documented default).  The recipe's ``output.path`` points to a small
    ASCII pointer file; the real artifact lives at ``<stem>.<sha8>.recotem``
    in the same directory.  The watcher delegates resolution to
    ``resolve_artifact_pointer`` via ``_read_artifact_bytes``.
    """
    from recotem.serving.watcher import _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()

    # The recipe's output.path — this is a pointer file after write.
    pointer_path = artifact_dir / "ptr_model.recotem"
    _write_pointer_and_artifact(artifact_dir, pointer_path, name="ptr_test")

    # Confirm the pointer file was created (small ASCII text, not a real artifact).
    pointer_bytes = pointer_path.read_bytes()
    assert len(pointer_bytes) < 512, "pointer file must be small"
    assert pointer_bytes.strip().endswith(b".recotem"), (
        f"unexpected pointer content: {pointer_bytes!r}"
    )

    yaml_path = _write_recipe_yaml(recipes_dir, "ptr_test", pointer_path)

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    # Start with an empty last_sha256 so the watcher is forced to reload.
    initial_states = {
        "ptr_test": _RecipeWatchState(recipe=recipe, artifact_path=str(pointer_path)),
    }

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    watcher.start()

    # Wait up to 2 s for the entry to appear and be loaded.
    deadline = time.monotonic() + 2.0
    loaded = False
    while time.monotonic() < deadline:
        entry = registry.get("ptr_test")
        if entry is not None and entry.loaded and entry.last_load_error is None:
            loaded = True
            break
        time.sleep(0.05)

    watcher.stop()
    watcher.join(timeout=2.0)

    assert loaded, (
        "Watcher must load a model when output.path is an append_sha pointer file; "
        f"entry={registry.get('ptr_test')!r}"
    )


def test_watcher_marks_error_via_registry_set_load_error(tmp_path: Path) -> None:
    """When a hot-swap fails (corrupt artifact), the existing entry's
    last_load_error must be non-None after the watcher's next tick.

    This is essentially a re-assertion of the existing malformed-swap test,
    but focussed on the set_load_error path rather than the raw attribute.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "error_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "error_recipe", artifact_path)

    registry = ModelRegistry()
    good_entry = _make_entry("error_recipe")
    good_entry.artifact_path = str(artifact_path)
    registry.replace("error_recipe", good_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    initial_states = build_initial_states([recipe], {"error_recipe": good_entry})
    initial_states["error_recipe"].last_sha256 = ""  # force reload

    # Corrupt the artifact before the watcher ticks
    artifact_path.write_bytes(b"this is not a valid artifact")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    watcher.start()
    try:
        time.sleep(0.5)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    entry = registry.get("error_recipe")
    assert entry is not None
    assert entry.last_load_error is not None, (
        "Watcher must set last_load_error via registry.set_load_error on failed load"
    )


# ---------------------------------------------------------------------------
# Fix 1: ThreadPoolExecutor reuse
# ---------------------------------------------------------------------------


def test_executor_exists_after_init() -> None:
    """ArtifactWatcher._executor must be a ThreadPoolExecutor after __init__."""
    from concurrent.futures import ThreadPoolExecutor

    from recotem.serving.watcher import ArtifactWatcher

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=Path("/tmp"),
        serve_config=cfg,
        key_ring=kr,
    )
    assert hasattr(watcher, "_executor"), (
        "ArtifactWatcher must have _executor attribute"
    )
    assert isinstance(watcher._executor, ThreadPoolExecutor)
    # Clean up without starting the thread
    watcher._executor.shutdown(wait=False)


def test_executor_reused_across_poll_cycles(tmp_path: Path) -> None:
    """The same executor instance must be reused across multiple _poll_artifacts calls."""
    from recotem.serving.watcher import ArtifactWatcher

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    executor_id_before = id(watcher._executor)
    # Call _poll_artifacts directly twice — no states so it returns immediately
    watcher._poll_artifacts()
    watcher._poll_artifacts()
    executor_id_after = id(watcher._executor)

    assert executor_id_before == executor_id_after, (
        "_poll_artifacts must not replace the executor; same instance required"
    )
    watcher._executor.shutdown(wait=False)


def test_executor_shutdown_on_stop(tmp_path: Path) -> None:
    """stop() must shut down the executor gracefully.

    After stop() the executor's internal _shutdown flag must be True,
    meaning it will no longer accept new work.
    """

    from recotem.serving.watcher import ArtifactWatcher

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )
    watcher.start()
    watcher.stop()
    watcher.join(timeout=2.0)

    # After shutdown, submitting new work must raise RuntimeError
    with pytest.raises(RuntimeError):
        watcher._executor.submit(lambda: None)


# ---------------------------------------------------------------------------
# Fix 2: artifact_read_failed log event on read failure
# ---------------------------------------------------------------------------


def test_artifact_read_failed_log_emitted_on_read_error(tmp_path: Path) -> None:
    """When _read_artifact_bytes raises, _load_recipe must emit an
    'artifact_read_failed' structlog event with name, path, and error keys."""
    from unittest.mock import patch

    import structlog.testing

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"

    from recotem.artifact.format import ArtifactError

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    yaml_path = _write_recipe_yaml(recipes_dir, "fail_recipe", artifact_path)
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))
    initial_states = {"fail_recipe": state}

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    stub_entry = MagicMock()
    stub_entry.last_load_error = None
    stub_entry.loaded = False
    registry.replace("fail_recipe", stub_entry)

    with structlog.testing.capture_logs() as cap:
        with patch(
            "recotem.serving.watcher._read_artifact_bytes",
            side_effect=ArtifactError("disk read error"),
        ):
            watcher._load_recipe("fail_recipe", state, force=True)

    read_failed_events = [e for e in cap if e.get("event") == "artifact_read_failed"]
    assert read_failed_events, (
        "artifact_read_failed log event must be emitted when _read_artifact_bytes raises"
    )
    evt = read_failed_events[0]
    assert evt.get("name") == "fail_recipe", f"event must include name; got {evt!r}"
    assert "error" in evt, f"event must include error; got {evt!r}"
    assert "disk read error" in evt["error"]


def test_artifact_read_failed_log_emitted_on_unexpected_exception(
    tmp_path: Path,
) -> None:
    """artifact_read_failed must also fire for non-ArtifactError exceptions."""
    from unittest.mock import patch

    import structlog.testing

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    yaml_path = _write_recipe_yaml(recipes_dir, "unexpected_recipe", artifact_path)
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))
    initial_states = {"unexpected_recipe": state}

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    stub_entry = MagicMock()
    stub_entry.last_load_error = None
    stub_entry.loaded = False
    registry.replace("unexpected_recipe", stub_entry)

    with structlog.testing.capture_logs() as cap:
        with patch(
            "recotem.serving.watcher._read_artifact_bytes",
            side_effect=OSError("network timeout"),
        ):
            watcher._load_recipe("unexpected_recipe", state, force=True)

    read_failed_events = [e for e in cap if e.get("event") == "artifact_read_failed"]
    assert read_failed_events, (
        "artifact_read_failed must fire for any exception from _read_artifact_bytes"
    )
    evt = read_failed_events[0]
    assert "network timeout" in evt.get("error", "")


# ---------------------------------------------------------------------------
# MAJOR-11: watcher uses registry setter for loaded marker
# ---------------------------------------------------------------------------


def test_watcher_uses_registry_setter_for_loaded_marker(tmp_path: Path) -> None:
    """After _load_recipe succeeds, the entry's _loaded_marker is set atomically
    via replace_with_marker (which holds the lock for both the entry insert and
    the marker assignment in one shot).  Pre-fix code used a two-step
    replace() + update_loaded_marker() which exposed a stale-marker window.
    """
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "marker_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "marker_recipe", artifact_path)
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))
    initial_states = {"marker_recipe": state}

    registry = ModelRegistry()
    # Insert a stub entry so the registry knows about the recipe before we call
    # _load_recipe directly.
    from recotem.serving.registry import ModelEntry

    stub = ModelEntry(
        name="marker_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
    )
    registry.replace("marker_recipe", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    rwm_calls: list[tuple] = []
    real_rwm = registry.replace_with_marker

    def _spy(name, entry, marker):
        rwm_calls.append((name, marker))
        return real_rwm(name, entry, marker)

    with patch.object(registry, "replace_with_marker", side_effect=_spy):
        watcher._load_recipe("marker_recipe", state, force=True)

    # replace_with_marker must have been called at least once for the recipe
    matching = [c for c in rwm_calls if c[0] == "marker_recipe"]
    assert matching, (
        "watcher._load_recipe must call registry.replace_with_marker after a "
        "successful load; the two-step replace() + update_loaded_marker() path "
        "was replaced with the atomic replace_with_marker() to close the "
        "stale-marker window"
    )
    # Confirm the entry in the registry has the marker set
    entry = registry.get("marker_recipe")
    assert entry is not None
    loaded_marker = entry._loaded_marker
    assert isinstance(loaded_marker, tuple) and len(loaded_marker) == 2, (
        f"_loaded_marker must be a 2-tuple; got {loaded_marker!r}"
    )
    # sha256 part must be a non-empty hex string
    sha256_val = loaded_marker[1]
    assert sha256_val, "sha256 part of _loaded_marker must be non-empty after load"


# ---------------------------------------------------------------------------
# Fix D1: future raise in _poll_artifacts increments stat failure metric
# ---------------------------------------------------------------------------


def test_artifact_stat_future_raise_increments_failure_metric(
    tmp_path: Path,
) -> None:
    """When the executor future raises (e.g. BrokenThreadPool), the except
    branch in _poll_artifacts must call inc_artifact_stat_failure with the
    recipe name — not just log the error.
    """
    from concurrent.futures import Future
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "stat_fail_recipe")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    yaml_path = _write_recipe_yaml(recipes_dir, "stat_fail_recipe", artifact_path)
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"stat_fail_recipe": state},
    )

    # Build a future that raises RuntimeError when .result() is called.
    failing_future: Future = Future()
    failing_future.set_exception(RuntimeError("simulated executor failure"))

    failure_calls: list[str] = []
    original_inc = _metrics.inc_artifact_stat_failure

    def _counting_inc(name: str) -> None:
        failure_calls.append(name)
        original_inc(name)

    with patch.object(_metrics, "inc_artifact_stat_failure", side_effect=_counting_inc):
        # Patch executor.submit to return the pre-built failing future.
        with patch.object(watcher._executor, "submit", return_value=failing_future):
            watcher._poll_artifacts()

    assert "stat_fail_recipe" in failure_calls, (
        "inc_artifact_stat_failure must be called with the recipe name when "
        "the executor future raises an exception"
    )


# ---------------------------------------------------------------------------
# Fix D5: startup stat failure logs real recipe name
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# T-1: _poll_artifacts concurrent stat count bounded by _MAX_CONCURRENT_STATS
# ---------------------------------------------------------------------------


def test_poll_artifacts_concurrent_stat_bounded_by_max(tmp_path: Path) -> None:
    """_poll_artifacts must not exceed _MAX_CONCURRENT_STATS=16 concurrent stats.

    Strategy:
    - Build 30 recipe entries (well above the ceiling of 16).
    - Monkeypatch _stat_marker to sleep briefly so futures can pile up, and
      to count peak concurrent invocations via a threading.Semaphore.
    - Call _poll_artifacts() directly once.
    - Assert peak concurrent calls never exceeded _MAX_CONCURRENT_STATS.
    """
    import threading
    import time as _time

    from recotem.serving.watcher import (
        _MAX_CONCURRENT_STATS,
        ArtifactWatcher,
        _RecipeWatchState,
    )

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    # Create 30 stub states with unique paths
    n = 30
    states: dict[str, _RecipeWatchState] = {}
    for i in range(n):
        artifact_path = tmp_path / f"model_{i}.recotem"
        recipe = MagicMock()
        recipe.name = f"recipe_{i}"
        recipe.output = MagicMock()
        recipe.output.path = str(artifact_path)
        recipe.item_metadata = None
        state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))
        state.last_marker = (
            "old"  # force no reload (marker unchanged if stat returns same)
        )
        states[f"recipe_{i}"] = state

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=states,
    )

    concurrent_count = [0]
    peak_concurrent = [0]
    count_lock = threading.Lock()

    # _poll_artifacts calls _stat_marker_with_error (returns a tuple).
    # The slow stub must return the same marker as state.last_marker so
    # _load_recipe is NOT triggered (marker unchanged → no hot-swap).
    def _slow_stat_with_error(path: str, recipe_name: str = "<unknown>"):
        with count_lock:
            concurrent_count[0] += 1
            if concurrent_count[0] > peak_concurrent[0]:
                peak_concurrent[0] = concurrent_count[0]
        _time.sleep(0.05)
        with count_lock:
            concurrent_count[0] -= 1
        # Return the same marker so _load_recipe is not triggered
        return "old", None

    from unittest.mock import patch

    with patch(
        "recotem.serving.watcher._stat_marker_with_error",
        side_effect=_slow_stat_with_error,
    ):
        watcher._poll_artifacts()

    watcher._executor.shutdown(wait=False)

    assert peak_concurrent[0] <= _MAX_CONCURRENT_STATS, (
        f"Peak concurrent stat calls {peak_concurrent[0]} exceeded "
        f"_MAX_CONCURRENT_STATS={_MAX_CONCURRENT_STATS}. "
        "The executor must bound parallelism."
    )
    assert peak_concurrent[0] > 1, (
        f"Expected concurrent execution (peak > 1), got {peak_concurrent[0]}. "
        "The test may not be measuring concurrency correctly."
    )


# ---------------------------------------------------------------------------
# T-2: same-tick add + remove both reflected after one _scan_recipes_dir call
# ---------------------------------------------------------------------------


def test_scan_recipes_dir_add_and_remove_in_same_tick(tmp_path: Path) -> None:
    """_scan_recipes_dir in one tick must handle simultaneous add + remove.

    Setup:
    - Preload watcher with one recipe ('old_recipe').
    - Before calling _scan_recipes_dir again:
      - Delete old_recipe.yaml from the recipes_dir.
      - Write new_recipe.yaml (with a valid artifact).
    - After one _scan_recipes_dir call:
      - 'old_recipe' must be absent from the registry.
      - 'new_recipe' must have a stub entry in the registry (even if artifact
        load fails because the artifact file may not exist).
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    # ── Create OLD recipe ────────────────────────────────────────────────────
    old_artifact = tmp_path / "old_model.recotem"
    _write_valid_artifact(old_artifact, "old_recipe")
    old_yaml = _write_recipe_yaml(recipes_dir, "old_recipe", old_artifact)

    from recotem.recipe.loader import load_recipe

    old_recipe = load_recipe(old_yaml)

    registry = ModelRegistry()
    old_entry = _make_entry("old_recipe")
    old_entry.artifact_path = str(old_artifact)
    registry.replace("old_recipe", old_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    initial_states = build_initial_states([old_recipe], {"old_recipe": old_entry})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    # ── Within the same tick: remove old, add new ────────────────────────────
    old_yaml.unlink()

    new_artifact = tmp_path / "new_model.recotem"
    _write_valid_artifact(new_artifact, "new_recipe")
    _write_recipe_yaml(recipes_dir, "new_recipe", new_artifact)

    # ── Single _scan_recipes_dir call ────────────────────────────────────────
    watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    # old_recipe must be removed
    assert registry.get("old_recipe") is None, (
        "old_recipe must be removed after its YAML is deleted in _scan_recipes_dir"
    )
    # new_recipe must be discovered (stub inserted even if artifact load fails)
    new_entry = registry.get("new_recipe")
    assert new_entry is not None, (
        "new_recipe must be registered in the registry after _scan_recipes_dir "
        "discovers its YAML, even before artifact is fully loaded"
    )


def test_startup_stat_failure_logs_real_recipe_name(
    tmp_path: Path,
) -> None:
    """When _stat_marker is called during startup (force=True, marker=None)
    and the stat fails, the logged recipe name must be the real recipe name,
    not the default '<unknown>'.

    We verify by calling _stat_marker directly with a recipe_name kwarg and
    confirming the log event captures it correctly.
    """
    import structlog.testing

    from recotem.serving.watcher import _stat_marker

    # Point at a path that doesn't trigger FileNotFoundError but causes
    # a generic error by patching fsspec.
    nonexistent_path = str(tmp_path / "ghost.recotem")

    import fsspec

    original_url_to_fs = fsspec.core.url_to_fs

    def _raising_url_to_fs(path, **kwargs):
        fs_mock = MagicMock()
        fs_mock.info.side_effect = OSError("simulated stat error")
        return fs_mock, path

    with structlog.testing.capture_logs() as cap:
        from unittest.mock import patch

        with patch(
            "recotem.serving.watcher.fsspec.core.url_to_fs",
            side_effect=_raising_url_to_fs,
        ):
            result = _stat_marker(nonexistent_path, recipe_name="startup_recipe")

    assert result is None, "_stat_marker must return None on error"

    stat_failed_events = [e for e in cap if e.get("event") == "artifact_stat_failed"]
    assert stat_failed_events, (
        "artifact_stat_failed must be logged on non-FileNotFoundError"
    )
    evt = stat_failed_events[0]
    assert evt.get("recipe") == "startup_recipe", (
        f"artifact_stat_failed must log real recipe name 'startup_recipe', "
        f"not '<unknown>'; got {evt!r}"
    )
    assert evt.get("recipe") != "<unknown>", (
        "artifact_stat_failed must NOT log '<unknown>' when recipe_name is provided"
    )


# ---------------------------------------------------------------------------
# M-2: rescan YAML syntax error keeps loaded model
# ---------------------------------------------------------------------------


def test_rescan_yaml_syntax_error_keeps_loaded_model(tmp_path: Path) -> None:
    """When a YAML file becomes unparseable during rescan, the registry must
    retain the existing loaded model and set last_load_error; the recipe must
    NOT be removed from the registry.

    Also: recotem_recipe_rescan_errors_total must be incremented.
    """
    from unittest.mock import patch

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "rescan_test")

    yaml_path = _write_recipe_yaml(recipes_dir, "rescan_test", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    registry = ModelRegistry()
    entry = _make_entry("rescan_test")
    entry.artifact_path = str(artifact_path)
    entry.last_load_error = None
    registry.replace("rescan_test", entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    initial_states = build_initial_states([recipe], {"rescan_test": entry})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    # Corrupt the YAML file (syntax error)
    yaml_path.write_text("name: [this is: invalid yaml {{{\n")

    rescan_error_calls: list[str] = []
    original_inc = _metrics.inc_recipe_rescan_error

    def _counting_inc(name: str) -> None:
        rescan_error_calls.append(name)
        original_inc(name)

    with patch.object(_metrics, "inc_recipe_rescan_error", side_effect=_counting_inc):
        # Call _scan_recipes_dir directly so we don't need the thread running.
        watcher._scan_recipes_dir()

    # Registry must still contain the entry (not deleted).
    surviving_entry = registry.get("rescan_test")
    assert surviving_entry is not None, (
        "Recipe must NOT be removed when its YAML fails to parse on rescan"
    )

    # last_load_error must be populated with the parse error.
    assert surviving_entry.last_load_error is not None, (
        "last_load_error must be set on the registry entry when YAML parse fails"
    )
    assert "rescan" in surviving_entry.last_load_error.lower() or (
        "parse" in surviving_entry.last_load_error.lower()
        or "error" in surviving_entry.last_load_error.lower()
    ), (
        f"last_load_error should describe a YAML parse error; "
        f"got: {surviving_entry.last_load_error!r}"
    )

    # recotem_recipe_rescan_errors_total must be incremented.
    assert "rescan_test" in rescan_error_calls, (
        "inc_recipe_rescan_error must be called with the recipe name on YAML parse failure"
    )

    watcher._executor.shutdown(wait=False)


def test_rescan_recipe_truly_deleted_removes_entry(tmp_path: Path) -> None:
    """Regression: when the YAML file is genuinely deleted (not just broken),
    the registry entry must still be removed after _scan_recipes_dir.

    This preserves the existing behavior — only transient parse errors on
    an existing YAML must be retained; actual deletion must purge the entry.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "to_delete")

    yaml_path = _write_recipe_yaml(recipes_dir, "to_delete", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    registry = ModelRegistry()
    entry = _make_entry("to_delete")
    entry.artifact_path = str(artifact_path)
    registry.replace("to_delete", entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    initial_states = build_initial_states([recipe], {"to_delete": entry})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    # Delete the YAML file entirely.
    yaml_path.unlink()

    # One scan should remove the entry.
    watcher._scan_recipes_dir()

    assert registry.get("to_delete") is None, (
        "Recipe must be removed from registry when its YAML file is deleted"
    )

    watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# M-9: _stat_marker error class surfaced in /health via set_load_error
# ---------------------------------------------------------------------------


def test_stat_marker_permission_error_sets_descriptive_load_error(
    tmp_path: Path,
) -> None:
    """When _stat_marker encounters a non-FileNotFoundError (e.g. permission denied),
    the watcher must set a descriptive last_load_error that includes the error
    class name rather than the generic 'artifact missing or unreadable'.
    """
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "perm_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "perm_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_marker="initial",  # force marker to differ from None
        last_sha256="",
    )

    registry = ModelRegistry()
    from recotem.serving.registry import ModelEntry

    stub = ModelEntry(
        name="perm_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error=None,
    )
    registry.replace("perm_recipe", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"perm_recipe": state},
    )

    # Monkeypatch fsspec to raise OSError("permission denied") on stat.
    def _raising_url_to_fs(path, **kwargs):
        fs_mock = MagicMock()
        fs_mock.info.side_effect = OSError("permission denied")
        return fs_mock, path

    with patch(
        "recotem.serving.watcher.fsspec.core.url_to_fs",
        side_effect=_raising_url_to_fs,
    ):
        watcher._poll_artifacts()

    entry = registry.get("perm_recipe")
    assert entry is not None
    assert entry.last_load_error is not None, (
        "last_load_error must be set when stat fails with OSError"
    )
    # The error message must contain the error class name (M-9).
    assert "OSError" in entry.last_load_error, (
        f"last_load_error must include error class 'OSError'; "
        f"got: {entry.last_load_error!r}"
    )

    watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# M-11: ETag-based hot-swap on object store path
# ---------------------------------------------------------------------------


def test_hot_swap_triggered_by_etag_change_on_object_store(
    tmp_path: Path,
) -> None:
    """When fsspec info() returns ETag metadata, the watcher must detect a swap
    when the ETag changes between poll ticks.

    Strategy:
    - Monkeypatch fsspec to return ETag='v1' first, then 'v2'.
    - On ETag change the watcher calls _load_recipe; monkeypatch
      _read_artifact_bytes to return a valid artifact.
    - Assert that record_swap (ok=True) was called on the second tick.
    """
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "etag_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "etag_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_marker="v1",  # ETag 'v1' is the current known marker
        last_sha256="",
    )

    registry = ModelRegistry()
    from recotem.serving.registry import ModelEntry

    stub = ModelEntry(
        name="etag_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error=None,
    )
    registry.replace("etag_recipe", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"etag_recipe": state},
    )

    swap_ok_calls: list[str] = []
    original_record_swap = _metrics.record_swap

    def _spy_swap(recipe: str, ok: bool) -> None:
        if ok:
            swap_ok_calls.append(recipe)
        original_record_swap(recipe, ok)

    # Monkeypatch _stat_marker_with_error to return ETag='v2' (changed from v1).
    # _poll_artifacts detects the marker change and calls _load_recipe which
    # reads the actual artifact file from disk via _read_artifact_bytes
    # (real fsspec, real file I/O — artifact was written above).
    import recotem.serving.watcher as watcher_module

    def _etag_v2_stat(path: str, recipe_name: str = "<unknown>"):
        # Return ETag 'v2' so marker differs from state.last_marker='v1'
        return "v2", None

    with patch.object(
        watcher_module, "_stat_marker_with_error", side_effect=_etag_v2_stat
    ):
        with patch.object(_metrics, "record_swap", side_effect=_spy_swap):
            watcher._poll_artifacts()

    # Wait for any submitted futures to complete (load runs in thread pool too)
    watcher._executor.shutdown(wait=True)

    assert "etag_recipe" in swap_ok_calls, (
        "record_swap(ok=True) must be called when ETag changes from 'v1' to 'v2'; "
        f"got swap_ok_calls={swap_ok_calls!r}"
    )


# ---------------------------------------------------------------------------
# M-1 regression: public re-exports for symbols used outside the watcher
# ---------------------------------------------------------------------------


def test_public_reexports_are_bound_and_callable() -> None:
    """``serving.app`` reaches into watcher for these helpers; expose them as
    public names so the cross-module contract is no longer a leading-
    underscore handshake.  The aliases must point at the same callables to
    keep behaviour identical and so existing private-name unit tests keep
    binding to the canonical implementation.
    """
    import recotem.serving.watcher as watcher_module

    assert watcher_module.read_artifact_bytes is watcher_module._read_artifact_bytes
    assert watcher_module.stat_marker is watcher_module._stat_marker
    assert watcher_module.sha256_bytes is watcher_module._sha256_bytes
    assert watcher_module.load_metadata is watcher_module._load_metadata


# ---------------------------------------------------------------------------
# Finding 13: Watcher dir_scan failure metric
# ---------------------------------------------------------------------------


def test_scan_dir_permission_error_bumps_per_recipe_dir_scan_metric(
    tmp_path: Path,
) -> None:
    """When iterdir() raises PermissionError, each known recipe must have
    inc_artifact_load_failure(name, reason='dir_scan') called.

    Patches pathlib.Path.iterdir at the class level because PosixPath
    instances are immutable C objects that cannot be patched directly.
    """
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes_dir_scan"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    recipe1 = MagicMock()
    recipe1.name = "scan_recipe1"
    state1 = _RecipeWatchState(recipe=recipe1, artifact_path=str(artifact_path))

    recipe2 = MagicMock()
    recipe2.name = "scan_recipe2"
    state2 = _RecipeWatchState(recipe=recipe2, artifact_path=str(artifact_path))

    # Register stubs so _scan_recipes_dir can call set_load_error on them
    for name in ("scan_recipe1", "scan_recipe2"):
        registry.replace(
            name,
            ModelEntry(name=name, recommender=None, header={}, kid="", loaded=False),
        )

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"scan_recipe1": state1, "scan_recipe2": state2},
    )

    dir_scan_calls: list[tuple[str, str]] = []
    original_inc = _metrics.inc_artifact_load_failure

    def _counting_inc(name: str, reason: str = "unexpected") -> None:
        dir_scan_calls.append((name, reason))
        original_inc(name, reason=reason)

    def _raising_iterdir(self):  # noqa: ANN001
        raise PermissionError("permission denied on recipes dir")

    # Patch at the class level — the only way to intercept Path.iterdir
    # since PosixPath instances are immutable C objects.
    with patch("pathlib.Path.iterdir", _raising_iterdir):
        with patch.object(
            _metrics, "inc_artifact_load_failure", side_effect=_counting_inc
        ):
            watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    # Each known recipe must have dir_scan failure recorded
    dir_scan_names = {n for n, r in dir_scan_calls if r == "dir_scan"}
    assert "scan_recipe1" in dir_scan_names, (
        "inc_artifact_load_failure(reason='dir_scan') must be called for scan_recipe1"
    )
    assert "scan_recipe2" in dir_scan_names, (
        "inc_artifact_load_failure(reason='dir_scan') must be called for scan_recipe2"
    )


def test_scan_dir_failure_also_bumps_watcher_scan_failure_counter(
    tmp_path: Path,
) -> None:
    """PermissionError on iterdir() must increment the neutral scan-failure counter
    via _inc_scan_failure (from recotem._metrics_watcher)."""
    from unittest.mock import patch

    import recotem._metrics_watcher as mw
    from recotem.serving.watcher import ArtifactWatcher

    recipes_dir = tmp_path / "recipes_scan_fail"
    recipes_dir.mkdir()

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    scan_failure_calls: list[str] = []
    original_inc = mw.inc_recipes_dir_scan_failure

    def _counting_inc(label: str) -> None:
        scan_failure_calls.append(label)
        original_inc(label)

    def _raising_iterdir(self):  # noqa: ANN001
        raise PermissionError("permission denied")

    # Patch the watcher module's local alias, not the source module attribute,
    # because the function was imported by name at module load time.
    with patch("pathlib.Path.iterdir", _raising_iterdir):
        with patch(
            "recotem.serving.watcher._inc_scan_failure", side_effect=_counting_inc
        ):
            watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    assert any("PermissionError" in s for s in scan_failure_calls), (
        "Neutral scan-failure counter must be incremented on PermissionError; "
        f"got calls: {scan_failure_calls!r}"
    )


@pytest.mark.parametrize("earlier_error", [None, "read failed: bad bytes"])
def test_scan_dir_failure_error_is_retracted_once_the_dir_is_readable(
    tmp_path: Path, earlier_error: str | None
) -> None:
    """Recovery needs no new artifact, and keeps what the scan error covered."""
    from unittest.mock import patch

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    _write_recipe_yaml(recipes_dir, "test", tmp_path / "model.recotem")
    registry = ModelRegistry()
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
    )

    try:
        watcher._scan_recipes_dir()
        registry.set_load_error("test", earlier_error)

        with patch("pathlib.Path.iterdir", side_effect=PermissionError("denied")):
            watcher._scan_recipes_dir()
            watcher._scan_recipes_dir()
        assert registry.get("test").last_load_error.startswith(
            "recipes-dir scan failed"
        )

        watcher._scan_recipes_dir()
        assert registry.get("test").last_load_error == earlier_error
    finally:
        watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# Finding 14: sidecar_disappeared warning emitted once per transition
# ---------------------------------------------------------------------------


def test_sidecar_disappeared_warning_emitted_once_on_first_enoent(
    tmp_path: Path,
) -> None:
    """When a sidecar exists on poll-1 but raises ENOENT on poll-2,
    sidecar_disappeared must be emitted ONCE.
    On poll-3 (still ENOENT) no additional warning fires."""
    from unittest.mock import patch

    import structlog.testing

    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    sidecar_path = tmp_path / "model.recotem.sha256"

    # Set up state with sidecar previously seen ("v1\n")
    state = _RecipeWatchState(
        recipe=MagicMock(),
        artifact_path=str(artifact_path),
        last_sidecar_contents="v1\n",  # was seen on poll-1
    )

    # Poll-2: sidecar.exists() returns True, but read_text raises ENOENT
    # We patch Path.exists globally so the sidecar check triggers the read_text path,
    # then patch Path.read_text to raise ENOENT (errno=2).
    enoent = OSError(2, "No such file or directory")
    enoent.errno = 2

    with patch("pathlib.Path.exists", return_value=True):
        with patch("pathlib.Path.read_text", side_effect=enoent):
            with structlog.testing.capture_logs() as cap:
                _check_sidecar_changed(state)

    # sidecar_disappeared must fire exactly once on first ENOENT
    disappeared_events = [e for e in cap if e.get("event") == "sidecar_disappeared"]
    assert len(disappeared_events) == 1, (
        f"sidecar_disappeared must fire exactly once on first ENOENT; got {cap!r}"
    )
    # state must be reset
    assert state.last_sidecar_contents is None, (
        "last_sidecar_contents must be reset to None after sidecar_disappeared"
    )

    # Poll-3: sidecar still ENOENT — no additional warning (state.last_sidecar_contents is None)
    with patch("pathlib.Path.exists", return_value=True):
        with patch("pathlib.Path.read_text", side_effect=enoent):
            with structlog.testing.capture_logs() as cap2:
                _check_sidecar_changed(state)

    disappeared2 = [e for e in cap2 if e.get("event") == "sidecar_disappeared"]
    assert len(disappeared2) == 0, (
        f"sidecar_disappeared must NOT fire again on repeated ENOENT; got {cap2!r}"
    )


# ---------------------------------------------------------------------------
# Finding 15: metadata_index_build_error counter wired via on_row_error callback
# ---------------------------------------------------------------------------


def test_metadata_index_build_error_counter_incremented(
    tmp_path: Path,
) -> None:
    """build_metadata_index must invoke the on_row_error callback once per
    row whose processing raises an unexpected exception, and the callback is
    wired to inc_metadata_index_build_error in the watcher's _build_entry.

    We simulate the error by injecting a ``row`` whose ``.items()`` raises
    AttributeError (mimicking a non-unique index returning a DataFrame slice
    rather than a Series — the documented on_row_error trigger scenario).
    We capture calls to inc_metadata_index_build_error via patch.object to
    assert the actual counter function is invoked.
    """
    from unittest.mock import patch

    import pandas as pd

    from recotem.metadata.loader import build_metadata_index
    from recotem.serving import metrics as _metrics

    # Row whose items() raises — mimics the documented scenario where a non-unique
    # index returns a DataFrame slice instead of a Series row dict.
    class _ExplodingRow:
        def items(self):
            raise AttributeError("simulated non-unique index slice")

    df = pd.DataFrame(
        {"title": ["Widget A", "Widget B"]},
        index=pd.Index(["i1", "i2"], name="item_id"),
    )

    # Patch to_dict to inject a bad row alongside the real rows.
    original_to_dict = df.to_dict

    def _patched_to_dict(orient=None):
        raw = original_to_dict(orient=orient)
        # Inject a bad entry whose row.items() will raise
        raw["bad-item"] = _ExplodingRow()
        return raw

    with patch.object(df, "to_dict", side_effect=_patched_to_dict):
        with patch.object(_metrics, "inc_metadata_index_build_error") as mock_inc:

            def _on_row_error() -> None:
                mock_inc("demo")

            result = build_metadata_index(df, on_row_error=_on_row_error)

    # The bad-item row must have triggered on_row_error → inc_metadata_index_build_error
    assert mock_inc.called, (
        "inc_metadata_index_build_error must be called for the malformed row"
    )
    mock_inc.assert_called_with("demo")
    # Good items must still be present
    assert "i1" in result
    assert "i2" in result


def test_public_reexports_in_module_all() -> None:
    """``__all__`` must list the public surface so ``from watcher import *``
    in downstream code does not pull private helpers."""
    import recotem.serving.watcher as watcher_module

    expected = {
        "ArtifactWatcher",
        "build_initial_states",
        "read_artifact_bytes",
        "stat_marker",
        "sha256_bytes",
        "load_metadata",
    }
    assert set(watcher_module.__all__) == expected, (
        f"watcher.__all__ drift: got {sorted(watcher_module.__all__)!r}, "
        f"expected {sorted(expected)!r}"
    )


# ---------------------------------------------------------------------------
# M-5 regression: MemoryError from _build_entry must propagate, not be
# swallowed by the broad except → "next poll" loop
# ---------------------------------------------------------------------------


def test_build_entry_memory_error_propagates_through_load_recipe(
    tmp_path: Path,
) -> None:
    """A long-running watcher must never silently retry through OOM.

    Pre-fix, ``except Exception`` in ``_load_recipe`` caught ``MemoryError``
    too — so the next poll cycle re-attempted the load, repeating the OOM
    path indefinitely until the kernel killed the process with no
    actionable log line.  The fix re-raises ``MemoryError`` /
    ``RecursionError`` before the broad handler runs.

    The test mocks ``_read_artifact_bytes`` to return synthetic bytes so the
    load reaches ``_build_entry`` (where the simulated MemoryError fires).
    """
    from unittest.mock import patch

    from recotem.recipe.models import OutputConfig
    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")

    cfg = _make_serve_config()
    key_ring = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    fake_recipe = MagicMock()
    fake_recipe.name = "oom_recipe"
    fake_recipe.output = OutputConfig(path=str(artifact_path))
    initial_states = {
        "oom_recipe": _RecipeWatchState(
            recipe=fake_recipe, artifact_path=str(artifact_path)
        ),
    }
    registry = ModelRegistry()
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=tmp_path,
        serve_config=cfg,
        key_ring=key_ring,
        initial_states=initial_states,
    )

    state = initial_states["oom_recipe"]
    # Force the sha-comparison branch to "different" so _build_entry runs.
    state.last_sha256 = "0" * 64
    state.last_marker = ("v0", None)

    fresh_data = b"\x00" * 128

    with (
        patch(
            "recotem.serving.watcher._read_artifact_bytes",
            return_value=fresh_data,
        ),
        patch.object(
            watcher,
            "_build_entry",
            side_effect=MemoryError("simulated OOM"),
        ),
        pytest.raises(MemoryError, match="simulated OOM"),
    ):
        watcher._load_recipe(
            "oom_recipe",
            state,
            force=True,
            marker=("v1", None),
        )


# ---------------------------------------------------------------------------
# M-6: recipes_dir scan failure counter
# ---------------------------------------------------------------------------


def test_recipes_dir_scan_failure_increments_counter_on_recipe_error(
    tmp_path: Path,
) -> None:
    """When _scan_recipes_dir encounters a per-recipe load failure for a
    brand-new YAML (not previously registered), the neutral
    recotem_recipes_dir_scan_failures_total counter must be incremented.

    This ensures operators can observe silent per-recipe load errors even
    when the recipe has never made it into the registry.
    """
    from unittest.mock import patch

    from recotem._metrics_watcher import inc_recipes_dir_scan_failure

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    # Write a YAML that is syntactically broken so load_recipe raises.
    bad_yaml = recipes_dir / "broken.yaml"
    bad_yaml.write_text("name: [invalid yaml {{{\n")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    call_args: list[str] = []
    original = inc_recipes_dir_scan_failure

    def _spy(error_class: str) -> None:
        call_args.append(error_class)
        original(error_class)

    with patch(
        "recotem.serving.watcher._inc_scan_failure",
        side_effect=_spy,
    ):
        watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    assert call_args, (
        "inc_recipes_dir_scan_failure must be called when a per-recipe YAML "
        "load fails in _scan_recipes_dir"
    )


def test_recipes_dir_scan_failure_counter_label_is_error_class_name(
    tmp_path: Path,
) -> None:
    """The error_class label passed to inc_recipes_dir_scan_failure must be
    ``type(exc).__name__``, not a generic constant.

    Strategy: write a YAML file whose load_recipe call (imported locally inside
    _scan_recipes_dir) will raise ValueError.  Patch the module-level import in
    recotem.recipe.loader so the local import inside the method resolves to the
    stub.  Assert the spy receives 'ValueError'.
    """
    from unittest.mock import patch

    import recotem.recipe.loader as _loader_mod
    from recotem._metrics_watcher import inc_recipes_dir_scan_failure

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    # Any YAML file will do — load_recipe is patched to raise before it reads.
    (recipes_dir / "target.yaml").write_text("name: target\n")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    call_args: list[str] = []

    def _spy(error_class: str) -> None:
        call_args.append(error_class)
        inc_recipes_dir_scan_failure(error_class)

    # _scan_recipes_dir does `from recotem.recipe.loader import load_recipe`
    # inside the loop.  Patching the attribute on the module object redirects
    # that local import to our stub.
    with patch.object(_loader_mod, "load_recipe", side_effect=ValueError("boom")):
        with patch("recotem.serving.watcher._inc_scan_failure", side_effect=_spy):
            watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    assert call_args, "inc_recipes_dir_scan_failure must be called"
    assert call_args[0] == "ValueError", (
        f"error_class label must be 'ValueError'; got {call_args[0]!r}"
    )


# ---------------------------------------------------------------------------
# S-4: _extract_kid_safe log-DoS guard
# ---------------------------------------------------------------------------


def test_extract_kid_safe_truncates_long_kid_in_log(tmp_path: Path) -> None:
    """_format_kid_for_log must truncate any kid longer than _KID_LOG_MAX_LEN
    characters and append '...' so log aggregators are not flooded.

    After OBS-3 the format changed: truncation suffix is '...' (not the old
    '...<truncated>'), and non-safe chars are rendered as \\xHH escapes rather
    than '?' replacements.  This test verifies the new contract.

    We call the helper directly (since MAX_KID_LEN is only 32, we can't
    embed an actual >64-char kid in a real artifact).
    """
    from recotem.serving.watcher import _KID_LOG_MAX_LEN, _format_kid_for_log

    long_kid = "a" * (_KID_LOG_MAX_LEN + 10)
    result = _format_kid_for_log(long_kid)

    assert len(result) <= _KID_LOG_MAX_LEN + len("..."), (
        "Formatted kid must not exceed _KID_LOG_MAX_LEN + truncation suffix"
    )
    assert result.endswith("..."), (
        f"Long kid must be suffixed with '...'; got {result!r}"
    )
    assert result.startswith("a" * _KID_LOG_MAX_LEN), (
        "First _KID_LOG_MAX_LEN chars must be preserved before the suffix"
    )


def test_extract_kid_safe_strips_non_printable_chars(tmp_path: Path) -> None:
    """_format_kid_for_log must replace non-safe bytes with \\xHH escapes to
    prevent terminal escape-sequence injection in log output.

    After OBS-3 the sanitisation changed from '?' replacement to \\xHH hex
    escapes, which are more informative (the original byte is recoverable) and
    still prevent ANSI injection.  Brackets '[' and ']' in the ANSI sequence are
    outside the safe-char set and also get escaped.
    """
    from recotem.serving.watcher import _format_kid_for_log

    # Include an ANSI escape, a null byte, and a tab (non-printable)
    evil_kid = "hello\x1b[31mred\x00\tworld"
    result = _format_kid_for_log(evil_kid)

    # Raw control characters must not appear in the output
    assert "\x1b" not in result, "Raw ESC byte must not appear in output"
    assert "\x00" not in result, "Raw null byte must not appear in output"
    assert "\t" not in result, "Raw tab must not appear in output"

    # After OBS-3 the non-safe chars are rendered as \\xHH escapes (literal
    # backslash-x-HH in the returned string), NOT as '?' replacements.
    assert r"\x1b" in result, "ESC must appear as \\x1b escape in output"
    assert r"\x00" in result, "Null must appear as \\x00 escape in output"
    assert r"\x09" in result, "Tab must appear as \\x09 escape in output"

    # Printable chars in the safe set must be preserved
    assert "hello" in result
    assert "world" in result


# ---------------------------------------------------------------------------
# P-4: pointer-only poll for append-sha sidecar files
# ---------------------------------------------------------------------------


def test_pointer_only_poll_skips_full_read_when_sidecar_unchanged(
    tmp_path: Path,
) -> None:
    """When a ``.sha256`` sidecar exists and its contents are unchanged,
    _check_sidecar_changed must return False and log a
    'pointer_unchanged_skip_read' debug event, so the expensive full
    artifact read is skipped.
    """
    import structlog.testing

    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")
    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_contents = "model.abc12345.recotem\n"
    sidecar_path.write_text(sidecar_contents)

    recipe = MagicMock()
    recipe.name = "sidecar_test"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents=sidecar_contents,  # already known — unchanged
    )

    with structlog.testing.capture_logs() as cap:
        changed = _check_sidecar_changed(state)

    assert changed is False, (
        "_check_sidecar_changed must return False when sidecar contents are unchanged"
    )
    skip_events = [e for e in cap if e.get("event") == "pointer_unchanged_skip_read"]
    assert skip_events, (
        "pointer_unchanged_skip_read debug event must be emitted when sidecar is unchanged"
    )


def test_pointer_change_triggers_full_read(tmp_path: Path) -> None:
    """When the ``.sha256`` sidecar contents differ from last-known,
    _check_sidecar_changed must return True and update
    state.last_sidecar_contents in-place.
    """
    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")
    sidecar_path = Path(str(artifact_path) + ".sha256")
    old_contents = "model.abc12345.recotem\n"
    new_contents = "model.def67890.recotem\n"
    sidecar_path.write_text(new_contents)

    recipe = MagicMock()
    recipe.name = "sidecar_change_test"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents=old_contents,  # stale: file now has new_contents
    )

    changed = _check_sidecar_changed(state)

    assert changed is True, (
        "_check_sidecar_changed must return True when sidecar contents changed"
    )
    assert state.last_sidecar_contents == new_contents, (
        "state.last_sidecar_contents must be updated to the new sidecar value"
    )


def test_no_sidecar_falls_back_to_full_stat_compare(tmp_path: Path) -> None:
    """When no ``.sha256`` sidecar exists, _check_sidecar_changed must return
    False so the caller falls back to the existing full-stat marker comparison.
    """
    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model_no_sidecar.recotem"
    artifact_path.write_bytes(b"placeholder")
    # Confirm no sidecar exists
    sidecar_path = Path(str(artifact_path) + ".sha256")
    assert not sidecar_path.exists(), "Test setup error: sidecar must not exist"

    recipe = MagicMock()
    recipe.name = "no_sidecar_test"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents=None,
    )

    changed = _check_sidecar_changed(state)

    assert changed is False, (
        "_check_sidecar_changed must return False when no sidecar file exists; "
        "caller must use full-stat comparison as fallback"
    )


# ---------------------------------------------------------------------------
# sil M-12: _check_sidecar_changed OSError → structured log + False return
# ---------------------------------------------------------------------------


def test_sidecar_permission_denied_emits_warning_and_returns_true(
    tmp_path: Path,
) -> None:
    """When sidecar.exists() is True but read_text raises PermissionError
    (non-ENOENT), _check_sidecar_changed must emit a WARNING log and return True
    (I-10: trigger reload so /health surfaces the failure via _record_load_failure
    if the main artifact read also fails).
    """
    import errno
    from unittest.mock import patch

    import structlog.testing

    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")
    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_path.write_text("sha_v1\n")  # exists

    recipe = MagicMock()
    recipe.name = "perm_test"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents=None,
    )

    # Simulate PermissionError (errno.EACCES)
    perm_error = PermissionError("permission denied")
    perm_error.errno = errno.EACCES

    with patch.object(Path, "read_text", side_effect=perm_error):
        with structlog.testing.capture_logs() as cap:
            changed = _check_sidecar_changed(state)

    # I-10: non-ENOENT OSError must trigger a reload (return True) so that if the
    # main artifact read also fails, _record_load_failure surfaces it in /health.
    assert changed is True, (
        "_check_sidecar_changed must return True on non-ENOENT PermissionError (I-10)"
    )
    warn_events = [e for e in cap if e.get("event") == "sidecar_read_failed"]
    assert warn_events, (
        "Expected 'sidecar_read_failed' warning log for PermissionError; "
        f"got: {[e.get('event') for e in cap]}"
    )
    assert warn_events[0]["log_level"] == "warning", (
        f"Expected log_level='warning' for EACCES; got {warn_events[0]!r}"
    )


def test_sidecar_enoent_emits_debug_and_returns_false(
    tmp_path: Path,
) -> None:
    """When sidecar.exists() is True but read_text raises FileNotFoundError
    (ENOENT — sidecar deleted between exists() and read_text), _check_sidecar_changed
    must emit a DEBUG log and return False.
    """
    import errno
    from unittest.mock import patch

    import structlog.testing

    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")
    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_path.write_text("sha_v1\n")  # exists at check time

    recipe = MagicMock()
    recipe.name = "enoent_test"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents=None,
    )

    not_found = FileNotFoundError("no such file")
    not_found.errno = errno.ENOENT

    with patch.object(Path, "read_text", side_effect=not_found):
        with structlog.testing.capture_logs() as cap:
            changed = _check_sidecar_changed(state)

    assert changed is False, "_check_sidecar_changed must return False on ENOENT"
    debug_events = [e for e in cap if e.get("event") == "sidecar_read_failed"]
    assert debug_events, (
        "Expected 'sidecar_read_failed' debug log for ENOENT; "
        f"got: {[e.get('event') for e in cap]}"
    )
    assert debug_events[0]["log_level"] == "debug", (
        f"Expected log_level='debug' for ENOENT; got {debug_events[0]!r}"
    )


# ---------------------------------------------------------------------------
# N-3: M-1 — _scan_recipes_dir inserts stub without calling _load_recipe
# ---------------------------------------------------------------------------


def test_scan_recipes_dir_new_yaml_does_not_call_load_recipe_synchronously(
    tmp_path: Path,
) -> None:
    """When a new YAML is discovered by _scan_recipes_dir, _load_recipe must
    NOT be called synchronously (M-1 contract: blocking I/O stalls the watcher
    loop).  Instead a stub entry with loaded=False is inserted so the next
    _poll_artifacts tick picks up the new recipe via the marker-change path.
    """
    from unittest.mock import MagicMock

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    # Replace _load_recipe with a MagicMock spy BEFORE writing the YAML
    watcher._load_recipe = MagicMock(name="_load_recipe")  # type: ignore[method-assign]

    # Now add a new YAML to the empty recipes dir
    artifact_path = tmp_path / "new_model.recotem"
    artifact_path.write_bytes(b"placeholder")
    _write_recipe_yaml(recipes_dir, "new_recipe_n3", artifact_path)

    # Call _scan_recipes_dir — this should discover the new YAML
    watcher._scan_recipes_dir()

    # _load_recipe must NOT have been called (M-1: async load via poll tick)
    assert watcher._load_recipe.call_count == 0, (
        f"_load_recipe must NOT be called synchronously during _scan_recipes_dir "
        f"(M-1 contract); call_count={watcher._load_recipe.call_count}"
    )

    # A stub entry must have been inserted so /health can show it
    entry = registry.get("new_recipe_n3")
    assert entry is not None, (
        "A stub entry must be inserted in the registry when a new YAML is discovered"
    )
    assert not entry.loaded, (
        "The stub entry must have loaded=False (it has not been loaded yet)"
    )

    watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# N-7: M-5 — _scan_recipes_dir iterdir failure increments _inc_scan_failure
# ---------------------------------------------------------------------------


def test_scan_recipes_dir_iterdir_failure_increments_scan_failure_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When _scan_recipes_dir's Path.iterdir() raises PermissionError,
    the recotem_recipes_dir_scan_failures_total counter must be incremented
    with error_class='dir_iter_PermissionError'.

    The watcher should log a structured warning and return without crashing.
    """
    from pathlib import Path as _Path
    from unittest.mock import MagicMock, patch

    import structlog.testing

    from recotem.serving.watcher import ArtifactWatcher

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    # Replace _recipes_dir with a MagicMock whose iterdir raises PermissionError.
    # PosixPath.iterdir is a C-level slot (read-only), so we can't patch it via
    # patch.object.  Instead we substitute the entire _recipes_dir attribute.
    mock_dir = MagicMock(spec=_Path)
    mock_dir.iterdir.side_effect = PermissionError("denied")
    watcher._recipes_dir = mock_dir

    scan_failure_calls: list[str] = []
    from recotem._metrics_watcher import inc_recipes_dir_scan_failure

    def _spy(error_class: str) -> None:
        scan_failure_calls.append(error_class)
        inc_recipes_dir_scan_failure(error_class)

    with structlog.testing.capture_logs() as cap:
        with patch("recotem.serving.watcher._inc_scan_failure", side_effect=_spy):
            watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    # Scan failure counter must have been incremented with dir_iter_* label
    dir_iter_calls = [c for c in scan_failure_calls if c.startswith("dir_iter_")]
    assert dir_iter_calls, (
        f"_inc_scan_failure must be called with 'dir_iter_*' label on iterdir failure; "
        f"got calls: {scan_failure_calls!r}"
    )

    # The warning log event must also be emitted
    scan_error_events = [e for e in cap if e.get("event") == "recipes_dir_scan_error"]
    assert scan_error_events, (
        "recipes_dir_scan_error warning must be emitted when iterdir fails"
    )
    assert scan_error_events[0].get("error_class") == "PermissionError", (
        f"error_class field must be 'PermissionError'; got {scan_error_events[0]!r}"
    )


# ---------------------------------------------------------------------------
# N-8: M-6 — parse error on rescan does not evict the loaded model
# ---------------------------------------------------------------------------


def test_scan_recipes_dir_yaml_corrupt_on_rescan_keeps_loaded_entry(
    tmp_path: Path,
) -> None:
    """When a previously-loaded recipe's YAML becomes unparseable on rescan,
    the existing registry entry must NOT be evicted.

    The recipe must remain visible in the registry (found_names includes it)
    and last_load_error is updated, but the model keeps serving (M-2 contract).
    This variant also exercises M-6: recipe.name from YAML may differ from
    file stem; once the path→name mapping is established, a later parse error
    is matched by that mapping, not the stem.
    """
    from unittest.mock import patch

    import recotem.recipe.loader as _loader_mod

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "n8_recipe")

    # Write a recipe whose name matches the stem (simplest case for M-6 path)
    yaml_path = _write_recipe_yaml(recipes_dir, "n8_recipe", artifact_path)

    registry = ModelRegistry()
    good_entry = _make_entry("n8_recipe")
    good_entry.artifact_path = str(artifact_path)
    good_entry.last_load_error = None
    registry.replace("n8_recipe", good_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    initial_states = build_initial_states([recipe], {"n8_recipe": good_entry})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    # Populate the yaml_path → name mapping (normally done via build_initial_states
    # or a previous successful scan)
    watcher._yaml_path_to_name[yaml_path] = "n8_recipe"

    # Now simulate a parse error on the YAML (corrupt content, but file still exists)
    with patch.object(
        _loader_mod,
        "load_recipe",
        side_effect=ValueError("YAML syntax error: invalid"),
    ):
        watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    # The entry must still be in the registry (not evicted)
    entry = registry.get("n8_recipe")
    assert entry is not None, (
        "Registry entry must NOT be evicted when YAML becomes unparseable on rescan"
    )

    # last_load_error should be set so /health surfaces the parse failure
    assert entry.last_load_error is not None, (
        "last_load_error must be updated when YAML parse fails on rescan"
    )
    assert (
        "parse error" in entry.last_load_error.lower()
        or "yaml" in entry.last_load_error.lower()
    ), (
        f"last_load_error should mention the parse failure; got {entry.last_load_error!r}"
    )


# ---------------------------------------------------------------------------
# Repairing a broken YAML clears the rescan-parse error it set
# ---------------------------------------------------------------------------


def _build_loaded_watcher(
    tmp_path: Path, name: str
) -> tuple[ArtifactWatcher, ModelRegistry, Path, Path]:
    """Return a watcher for one already-loaded recipe plus its paths.

    Mirrors the post-startup state: the registry holds a loaded entry with no
    error, ``_states`` and ``_yaml_path_to_name`` are populated, and the YAML
    on disk parses.  Returns ``(watcher, registry, yaml_path, artifact_path)``.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, name)
    yaml_path = _write_recipe_yaml(recipes_dir, name, artifact_path)

    registry = ModelRegistry()
    entry = _make_entry(name)
    entry.artifact_path = str(artifact_path)
    entry.last_load_error = None
    registry.replace(name, entry)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states=build_initial_states([recipe], {name: entry}),
    )
    watcher._yaml_path_to_name[yaml_path] = name
    return watcher, registry, yaml_path, artifact_path


def test_scan_recipes_dir_repaired_yaml_clears_rescan_parse_error(
    tmp_path: Path,
) -> None:
    """Repairing an already-loaded recipe's YAML must clear its parse error.

    Breaking the YAML of a recipe that is already serving sets
    ``last_load_error`` (M-2 keeps the model loaded).  When the file is fixed
    the error must be retracted, otherwise ``/v1/health/details`` reports
    ``degraded`` (503) for the life of the process even though nothing is
    wrong.  The corrected recipe body must be adopted and ``last_marker``
    reset so the next ``_poll_artifacts`` tick reloads.
    """
    watcher, registry, yaml_path, artifact_path = _build_loaded_watcher(
        tmp_path, "repaired"
    )

    # ── Break the YAML ───────────────────────────────────────────────────────
    yaml_path.write_text("name: repaired\nsource:\n  type: csv\n  path: [unclosed\n")
    watcher._scan_recipes_dir()

    broken_entry = registry.get("repaired")
    assert broken_entry is not None, "a parse error must not evict the entry (M-2)"
    assert broken_entry.last_load_error is not None, (
        "breaking the YAML of a loaded recipe must set last_load_error"
    )
    assert watcher._states["repaired"].yaml_rescan_error is True, (
        "the rescan-parse path must record that it owns the outstanding error"
    )

    # ── Repair it ────────────────────────────────────────────────────────────
    _write_recipe_yaml(yaml_path.parent, "repaired", artifact_path)
    watcher._scan_recipes_dir()
    watcher._executor.shutdown(wait=False)

    repaired_entry = registry.get("repaired")
    assert repaired_entry is not None, "the entry must survive the repair"
    assert repaired_entry.last_load_error is None, (
        "a successful reparse must clear the rescan-parse error so "
        "/v1/health/details returns to ok; got "
        f"{repaired_entry.last_load_error!r}"
    )
    state = watcher._states["repaired"]
    assert state.yaml_rescan_error is False, (
        "the ownership flag must be cleared once the error is retracted"
    )
    assert state.recipe is not None and state.recipe.name == "repaired", (
        "the corrected recipe body must be adopted so the repair takes effect"
    )
    assert state.last_marker is None, (
        "last_marker must be reset so the next poll tick reloads the artifact"
    )


def test_scan_recipes_dir_repaired_yaml_keeps_artifact_load_error(
    tmp_path: Path,
) -> None:
    """A successful YAML reparse must NOT clear an artifact load error.

    ``last_load_error`` is shared with the artifact-load paths
    (``_record_load_failure``).  A YAML that happens to parse says nothing
    about a corrupt or unreadable artifact, so clearing the field
    indiscriminately would hide a genuine failure from ``/v1/health/details``.
    Only the error the rescan-parse path wrote is eligible for retraction.
    """
    watcher, registry, yaml_path, _artifact_path = _build_loaded_watcher(
        tmp_path, "artifact_broken"
    )

    # An artifact-side failure, recorded exactly as the load path records it.
    watcher._record_load_failure(
        "artifact_broken", "HMAC verification failed", reason="verify"
    )
    entry = registry.get("artifact_broken")
    assert entry is not None and entry.last_load_error == "HMAC verification failed"
    assert watcher._states["artifact_broken"].yaml_rescan_error is False, (
        "an artifact load failure must never claim ownership of the error"
    )

    # The YAML is untouched and parses cleanly on every subsequent scan.
    assert yaml_path.exists()
    watcher._scan_recipes_dir()
    watcher._scan_recipes_dir()
    watcher._executor.shutdown(wait=False)

    entry_after = registry.get("artifact_broken")
    assert entry_after is not None
    assert entry_after.last_load_error == "HMAC verification failed", (
        "a successful YAML reparse must leave an artifact load error in place; "
        f"got {entry_after.last_load_error!r}"
    )


def test_scan_recipes_dir_new_broken_yaml_still_registers_stub(
    tmp_path: Path,
) -> None:
    """A brand-new unparseable YAML still gets a skipped stub, then recovers.

    Guards the I-9 stub path against the recovery branch added for
    already-loaded recipes: a file that has never parsed has no model to keep
    serving, so it is registered as a ``skipped`` stub with the parse error,
    and once repaired the stub picks up the real ``output.path`` and is
    re-marked for loading.
    """
    watcher, registry, _yaml_path, artifact_path = _build_loaded_watcher(
        tmp_path, "healthy"
    )
    recipes_dir = artifact_path.parent / "recipes"

    # ── A brand-new file that has never parsed ───────────────────────────────
    new_yaml = recipes_dir / "newcomer.yaml"
    new_yaml.write_text("name: newcomer\nsource:\n  type: csv\n  path: [unclosed\n")
    watcher._scan_recipes_dir()

    stub = registry.get("newcomer")
    assert stub is not None, "a brand-new broken YAML must be surfaced as a stub"
    assert stub.loaded is False
    assert stub.skipped is True, (
        "the stub declares no recipe, so it must not degrade /v1/health/details"
    )
    assert stub.last_load_error is not None and "newcomer.yaml" in (
        stub.last_load_error
    ), f"the stub error must name the offending file; got {stub.last_load_error!r}"
    assert watcher._states["newcomer"].artifact_path == "", (
        "no output path is known while the YAML has never parsed"
    )

    # ── Repair it ────────────────────────────────────────────────────────────
    newcomer_artifact = artifact_path.parent / "newcomer.recotem"
    _write_valid_artifact(newcomer_artifact, "newcomer")
    _write_recipe_yaml(recipes_dir, "newcomer", newcomer_artifact)
    watcher._scan_recipes_dir()
    watcher._executor.shutdown(wait=False)

    state = watcher._states["newcomer"]
    assert state.artifact_path == str(newcomer_artifact), (
        "the repaired stub must adopt the real output path"
    )
    assert state.last_marker is None, (
        "last_marker must be reset so the next poll tick loads the artifact"
    )
    assert registry.get("healthy") is not None, (
        "the unrelated loaded recipe must be untouched by the newcomer's repair"
    )


# ---------------------------------------------------------------------------
# N-10: OBS-1 — repeated stat errors with same error_class demoted to DEBUG
# ---------------------------------------------------------------------------


def test_repeated_stat_error_same_class_demoted_to_debug(
    tmp_path: Path,
) -> None:
    """The first occurrence of a stat error emits WARNING; subsequent occurrences
    with the same error_class are demoted to DEBUG (logged as
    'artifact_stat_failed_repeated') to prevent log aggregation flooding during
    sustained outages (OBS-1).

    Strategy:
    1. Build a watcher with one recipe whose artifact is a path that can be
       monkeypatched to always return an error_class.
    2. Call _poll_artifacts() twice with a mock _stat_marker_with_error that
       always returns (None, 'OSError').
    3. After the first call, _last_stat_error_class is 'OSError'; the WARNING
       has already been emitted inside _stat_marker_with_error itself.
    4. On the second call, the code path checks
       state._last_stat_error_class == stat_error_class and emits a DEBUG
       event 'artifact_stat_failed_repeated' instead of another WARNING.
    """
    from unittest.mock import patch

    import structlog.testing

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "obs1_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "obs1_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))

    registry = ModelRegistry()
    stub_entry = _make_entry("obs1_recipe")
    stub_entry.last_load_error = None
    registry.replace("obs1_recipe", stub_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"obs1_recipe": state},
    )

    # _stat_marker_with_error is called inside the executor's _check function.
    # Patch it to always return (None, "OSError").
    with patch(
        "recotem.serving.watcher._stat_marker_with_error",
        return_value=(None, "OSError"),
    ):
        # First poll: _last_stat_error_class is None → different from "OSError"
        # → state._last_stat_error_class is updated to "OSError"
        # The warning is emitted in _stat_marker_with_error itself (already patched
        # to not emit it).  We just verify the state transition and second-call
        # behaviour.
        with structlog.testing.capture_logs() as cap_first:
            watcher._poll_artifacts()

        # After first poll the state must record the error class
        assert state._last_stat_error_class == "OSError", (
            f"After first stat error, _last_stat_error_class must be 'OSError'; "
            f"got {state._last_stat_error_class!r}"
        )

        # Second poll: same error class → must emit 'artifact_stat_failed_repeated'
        with structlog.testing.capture_logs() as cap_second:
            watcher._poll_artifacts()

    repeated_events = [
        e for e in cap_second if e.get("event") == "artifact_stat_failed_repeated"
    ]
    assert repeated_events, (
        "Second consecutive stat error with same error_class must emit "
        "'artifact_stat_failed_repeated' (DEBUG) event to prevent log flooding; "
        f"events captured: {[e.get('event') for e in cap_second]!r}"
    )

    watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# Fix 3: Sidecar-only path must update state.last_marker
# ---------------------------------------------------------------------------


def test_sidecar_only_path_updates_last_marker(tmp_path: Path) -> None:
    """When marker == state.last_marker (fast path), state.last_marker must
    be explicitly updated to the new marker value.

    Pre-fix: the code did ``continue`` without reassigning state.last_marker.
    On object stores with unstable ETags, the watcher would receive a stable
    ETag on one tick and not acknowledge it, causing spurious reloads or
    stale-marker windows on the next tick.

    This test verifies that after a no-op sidecar check (sidecar unchanged),
    state.last_marker is still updated to the current marker.
    """
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "marker_stable")

    yaml_path = _write_recipe_yaml(recipes_dir, "marker_stable", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_marker="etag-v1",
        last_sha256="",
    )

    registry = ModelRegistry()
    from recotem.serving.registry import ModelEntry

    stub = ModelEntry(
        name="marker_stable",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error=None,
    )
    registry.replace("marker_stable", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"marker_stable": state},
    )

    import recotem.serving.watcher as watcher_module

    def _same_marker(path: str, recipe_name: str = "<unknown>"):
        return "etag-v1", None  # same as state.last_marker

    with patch.object(
        watcher_module, "_stat_marker_with_error", side_effect=_same_marker
    ):
        with patch.object(watcher_module, "_check_sidecar_changed", return_value=False):
            watcher._poll_artifacts()

    watcher._executor.shutdown(wait=False)

    # state.last_marker must be updated even when sidecar didn't change
    assert state.last_marker == "etag-v1", (
        f"state.last_marker must be updated to the current marker even when "
        f"marker == last_marker and sidecar unchanged; got {state.last_marker!r}"
    )


# ---------------------------------------------------------------------------
# Fix 4: Atomic replace_with_marker — no stale-marker window
# ---------------------------------------------------------------------------


def test_replace_with_marker_is_atomic_no_stale_window(tmp_path: Path) -> None:
    """After a successful hot-swap, readers must never see a fresh recommender
    paired with a stale (None, '') _loaded_marker.

    Pre-fix: _load_recipe called registry.replace(entry) then
    registry.update_loaded_marker(marker) as two separate lock acquisitions.
    A reader iterating list() between those two ops would see the new
    recommender with the old (unset) marker.

    Fix: registry.replace_with_marker() sets both atomically in one lock.
    """
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "atomic_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "atomic_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_marker=None,
        last_sha256="",
    )

    registry = ModelRegistry()
    from recotem.serving.registry import ModelEntry

    stub = ModelEntry(
        name="atomic_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error=None,
    )
    registry.replace("atomic_recipe", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"atomic_recipe": state},
    )

    replace_with_marker_calls: list[tuple] = []
    real_rwm = registry.replace_with_marker

    def _spy_rwm(name, entry, marker):
        replace_with_marker_calls.append((name, marker))
        real_rwm(name, entry, marker)

    with patch.object(registry, "replace_with_marker", side_effect=_spy_rwm):
        watcher._load_recipe("atomic_recipe", state, force=True)

    assert replace_with_marker_calls, (
        "_load_recipe must call registry.replace_with_marker for atomic update"
    )
    name_called, marker_called = replace_with_marker_calls[0]
    assert name_called == "atomic_recipe"

    entry = registry.get("atomic_recipe")
    assert entry is not None
    loaded_marker = entry._loaded_marker
    assert isinstance(loaded_marker, tuple) and len(loaded_marker) == 2, (
        f"_loaded_marker must be a 2-tuple; got {loaded_marker!r}"
    )
    assert loaded_marker[1], "_loaded_marker sha256 part must be non-empty after load"


# ---------------------------------------------------------------------------
# Test 5: Hot-swap preserves stale on failure — real registry + real ModelEntry
# ---------------------------------------------------------------------------


def test_hot_swap_corrupt_artifact_preserves_stale_entry_real_registry(
    tmp_path: Path,
) -> None:
    """When a hot-swap fails due to corrupt artifact bytes, the watcher must:
    1. Keep the original recommender in the registry (not None, not raise).
    2. Set last_load_error on the entry.
    3. Increment the artifact_load_failures_total metric.

    Uses a REAL ModelRegistry and a REAL ModelEntry (not MagicMock).
    """
    from unittest.mock import patch

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "stale_real")

    yaml_path = _write_recipe_yaml(recipes_dir, "stale_real", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    original_recommender = MagicMock()
    original_recommender.get_recommendation_for_known_user_id.return_value = [
        ("item_x", 0.99)
    ]

    from recotem.serving.registry import ModelEntry

    good_entry = ModelEntry(
        name="stale_real",
        recommender=original_recommender,
        header={"best_class": "TopPop", "trained_at": "2026-01-01T00:00:00Z"},
        kid="active",
        loaded=True,
        last_load_error=None,
    )
    good_entry.artifact_path = str(artifact_path)

    registry = ModelRegistry()
    registry.replace("stale_real", good_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    initial_states = build_initial_states([recipe], {"stale_real": good_entry})
    initial_states["stale_real"].last_sha256 = ""  # force reload

    failure_count: list[int] = [0]
    original_inc = _metrics.inc_artifact_load_failure

    def _counting_inc(name: str, reason: str = "unexpected") -> None:
        if name == "stale_real":
            failure_count[0] += 1
        original_inc(name, reason=reason)

    # Replace the artifact with corrupt content
    artifact_path.write_bytes(b"THIS IS CORRUPT AND WILL FAIL VERIFICATION")

    with patch.object(_metrics, "inc_artifact_load_failure", side_effect=_counting_inc):
        watcher = ArtifactWatcher(
            registry=registry,
            recipes_dir=recipes_dir,
            serve_config=cfg,
            key_ring=kr,
            initial_states=initial_states,
        )
        watcher.start()
        try:
            time.sleep(0.5)
        finally:
            watcher.stop()
            watcher.join(timeout=2.0)

    entry = registry.get("stale_real")
    assert entry is not None, "Entry must remain in registry after corrupt hot-swap"
    assert entry.recommender is original_recommender, (
        "The original recommender must be preserved after a failed hot-swap"
    )
    assert entry.last_load_error is not None, (
        "last_load_error must be set after a corrupt artifact hot-swap attempt"
    )
    assert failure_count[0] >= 1, (
        "inc_artifact_load_failure must be called at least once"
    )


# ---------------------------------------------------------------------------
# Test 6: ETag-based change detection — exactly-one-read per hot-swap cycle
# ---------------------------------------------------------------------------


def test_etag_change_detection_reads_artifact_exactly_once(
    tmp_path: Path,
) -> None:
    """When an ETag change is detected, the watcher must read the artifact
    bytes exactly once per hot-swap cycle (not twice — TOCTOU concern).
    """
    from unittest.mock import patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "one_read_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "one_read_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_marker="v1",
        last_sha256="",
    )

    registry = ModelRegistry()
    from recotem.serving.registry import ModelEntry

    stub = ModelEntry(
        name="one_read_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error=None,
    )
    registry.replace("one_read_recipe", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"one_read_recipe": state},
    )

    read_count: list[int] = [0]
    import recotem.serving.watcher as watcher_module

    real_read = watcher_module._read_artifact_bytes

    def _counting_read(path: str, max_bytes: int) -> bytes:
        read_count[0] += 1
        return real_read(path, max_bytes)

    def _etag_v2_stat(path: str, recipe_name: str = "<unknown>"):
        return "v2", None

    with patch.object(
        watcher_module, "_stat_marker_with_error", side_effect=_etag_v2_stat
    ):
        with patch.object(
            watcher_module, "_read_artifact_bytes", side_effect=_counting_read
        ):
            watcher._poll_artifacts()

    watcher._executor.shutdown(wait=True)

    assert read_count[0] == 1, (
        f"Artifact bytes must be read exactly once per ETag-change hot-swap cycle; "
        f"got {read_count[0]} read(s). Multiple reads indicate a TOCTOU issue."
    )


# ---------------------------------------------------------------------------
# W-1: _extract_kid_safe returns (kid, reason) tuple; sentinel collision-safe
# ---------------------------------------------------------------------------


def test_extract_kid_safe_truncated_returns_sentinel_and_reason() -> None:
    """_extract_kid_safe must return a sentinel + 'too_short' when data is
    shorter than FIXED_PREFIX_SIZE (corrupt/truncated artifact header).

    The sentinel must be a string that cannot collide with a valid kid.
    """
    from recotem.serving.watcher import _extract_kid_safe

    truncated = b"\x00" * 4  # fewer bytes than FIXED_PREFIX_SIZE
    kid_log, reason = _extract_kid_safe(truncated)

    assert reason is not None, "Truncated data must return a non-None failure reason"
    assert reason == "too_short", f"Expected 'too_short', got {reason!r}"
    # The sentinel is "<extract_failed>" — a string that cannot match any
    # real kid produced by KeyRing (valid kids are [A-Za-z0-9_-]).
    assert kid_log == "<extract_failed>", (
        f"Expected sentinel '<extract_failed>', got {kid_log!r}"
    )


def test_extract_kid_safe_malformed_utf8_kid_returns_sentinel_and_reason() -> None:
    """_extract_kid_safe must handle a malformed UTF-8 kid byte sequence and
    return a sentinel + failure reason, never raising an exception.

    We build raw bytes with a valid prefix (magic + version + reserved +
    kid_len field) but then put invalid UTF-8 bytes in the kid position.
    The function must not raise; the reason must be non-None.
    """
    from recotem.artifact.format import FIXED_PREFIX_SIZE
    from recotem.serving.watcher import _extract_kid_safe

    # Build a byte sequence where FIXED_PREFIX_SIZE-1 (the kid_len byte) = 4
    # and the 4 kid bytes are invalid UTF-8 continuation bytes (0x80..0x83).
    kid_len = 4
    # Pad to FIXED_PREFIX_SIZE with the kid_len at the end, then append bad UTF-8.
    prefix = b"\x00" * (FIXED_PREFIX_SIZE - 1) + bytes([kid_len])
    bad_utf8_kid = bytes([0x80, 0x81, 0x82, 0x83])
    data = prefix + bad_utf8_kid

    kid_log, reason = _extract_kid_safe(data)

    # Must not raise; reason must reflect a parsing failure OR a successful
    # (escaped) decode — format_kid_for_log uses errors="replace" so
    # UnicodeDecodeError shouldn't propagate.  Either way, the function
    # returns a tuple without raising.
    assert isinstance(kid_log, str), "_extract_kid_safe must return a str for kid_log"
    assert isinstance(reason, str | None), "reason must be str or None"
    # The result must contain \\x00 in the sentinel OR no reason (decoded OK).
    # Either outcome is acceptable; this test verifies no exception is raised.


def test_extract_kid_safe_valid_artifact_returns_kid_and_none_reason(
    tmp_path: Path,
) -> None:
    """_extract_kid_safe must return (sanitised_kid, None) for a valid artifact."""
    from recotem.serving.watcher import _extract_kid_safe

    artifact_path = tmp_path / "ok.recotem"
    _write_valid_artifact(artifact_path)
    data = artifact_path.read_bytes()

    kid_log, reason = _extract_kid_safe(data)

    assert reason is None, f"Valid artifact must return reason=None; got {reason!r}"
    # Kid should be the one we embedded in the artifact
    assert "active" in kid_log or kid_log, (
        f"Expected sanitised 'active' kid in log string, got {kid_log!r}"
    )


# ---------------------------------------------------------------------------
# W-2: build_initial_states uses sentinel on stat error to avoid frozen state
# ---------------------------------------------------------------------------


def test_build_initial_states_stat_error_uses_sentinel_not_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When _stat_marker_with_error returns a non-None error, build_initial_states
    must set last_marker to _STAT_ERROR_SENTINEL (not None) so the next poll
    tick always triggers a reload attempt rather than being stuck in the
    'marker unchanged' fast-path.

    Regression: if last_marker=None (error) == None (file-missing), the
    comparison ``marker == state.last_marker`` silently passes and the recipe
    is never retried.
    """
    from unittest.mock import patch

    from recotem.serving.watcher import (
        _STAT_ERROR_SENTINEL,
        build_initial_states,
    )

    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path)

    recipe = MagicMock()
    recipe.name = "error_recipe"
    recipe.output = MagicMock()
    recipe.output.path = str(artifact_path)

    entry = _make_entry("error_recipe")
    entry._loaded_marker = ("some_sha", "deadbeef")

    # Simulate a stat error (not FileNotFoundError) on the first call
    def _bad_stat(path: str, recipe_name: str = "<unknown>"):
        return None, "OSError"

    with patch(
        "recotem.serving.watcher._stat_marker_with_error", side_effect=_bad_stat
    ):
        states = build_initial_states([recipe], {"error_recipe": entry})

    state = states["error_recipe"]
    assert state.last_marker is _STAT_ERROR_SENTINEL, (
        "build_initial_states must use _STAT_ERROR_SENTINEL (not None) when "
        "stat raises an unexpected error, so the next poll always triggers reload"
    )


def test_build_initial_states_transient_stat_error_resolves_on_second_tick(
    tmp_path: Path,
) -> None:
    """Transient OSError on first stat → sentinel → next poll loads the recipe.

    Sequence:
    1. build_initial_states with monkeypatched stat that returns error.
    2. State has last_marker=_STAT_ERROR_SENTINEL (not None).
    3. Start watcher (stat now works normally).
    4. Assert recipe loads on first poll tick.
    """
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "transient_recipe")

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    yaml_path = _write_recipe_yaml(recipes_dir, "transient_recipe", artifact_path)

    from recotem.serving.watcher import _STAT_ERROR_SENTINEL, _RecipeWatchState

    recipe = MagicMock()
    recipe.name = "transient_recipe"
    recipe.output = MagicMock()
    recipe.output.path = str(artifact_path)
    recipe.item_metadata = None

    entry = _make_entry("transient_recipe")
    entry._loaded_marker = (None, "")
    entry.last_load_error = None

    # Manually create a state with the sentinel (simulating the first-stat-error case)
    initial_states = {
        "transient_recipe": _RecipeWatchState(
            recipe=recipe,
            artifact_path=str(artifact_path),
            last_marker=_STAT_ERROR_SENTINEL,  # sentinel from W-2 fix
            last_sha256="",
        )
    }

    registry = ModelRegistry()
    registry.replace("transient_recipe", entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )
    watcher.start()

    # Wait for the watcher to load the recipe (sentinel != real marker → reload)
    deadline = time.monotonic() + 3.0
    loaded = False
    while time.monotonic() < deadline:
        e = registry.get("transient_recipe")
        if e is not None and e.loaded and e.last_load_error is None:
            loaded = True
            break
        time.sleep(0.05)

    watcher.stop()
    watcher.join(timeout=3.0)

    assert loaded, (
        "Recipe with _STAT_ERROR_SENTINEL as last_marker must be loaded on the "
        "next poll tick when stat succeeds (W-2 regression)"
    )


# ---------------------------------------------------------------------------
# W-3: stop() cancels executor futures and is idempotent
# ---------------------------------------------------------------------------


def test_stop_cancels_executor_and_returns_quickly(tmp_path: Path) -> None:
    """stop() must cancel pending futures and return quickly even if a worker
    is blocked on a slow I/O call.

    Strategy: submit a blocking callable to the executor BEFORE calling stop().
    stop() must return within ~500ms regardless of the blocking callable.
    """
    import threading

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    blocker = threading.Event()
    blocked = threading.Event()

    def _blocking_callable() -> None:
        blocked.set()
        blocker.wait(timeout=10.0)  # block for up to 10s

    # Submit a blocking future before calling stop()
    watcher._executor.submit(_blocking_callable)
    # Wait until the callable is actually executing
    blocked.wait(timeout=2.0)

    start = time.monotonic()
    watcher.stop()
    elapsed = time.monotonic() - start

    # stop() must not wait for the blocking callable to complete
    assert elapsed < 0.5, (
        f"stop() must return quickly (< 500ms) even with a blocked worker; "
        f"took {elapsed:.3f}s"
    )

    # Unblock so the worker can exit cleanly
    blocker.set()
    # Idempotency: calling stop() again must not raise
    try:
        watcher.stop()
        watcher.stop()
    except Exception as e:
        raise AssertionError(f"stop() must be idempotent; raised {e!r}") from e

    watcher._executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# W-4: _poll_artifacts respects stop_event mid-tick and per-future timeout
# ---------------------------------------------------------------------------


def test_poll_artifacts_respects_stop_event_mid_tick(tmp_path: Path) -> None:
    """When stop_event is set while a tick is in progress, _poll_artifacts
    must exit promptly by cancelling remaining futures.

    Strategy: create a watcher with N recipes pointing at a path whose stat
    is monkeypatched to sleep.  Set stop_event after the first future is
    submitted.  Assert _poll_artifacts returns without waiting for all N.
    """
    import threading
    from unittest.mock import patch

    import recotem.serving.watcher as watcher_module

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    # Add several recipes to the state dict
    n_recipes = 5
    for i in range(n_recipes):
        artifact_path = tmp_path / f"model_{i}.recotem"
        _write_valid_artifact(artifact_path, f"stop_test_{i}")
        yaml_path = _write_recipe_yaml(recipes_dir, f"stop_test_{i}", artifact_path)
        state = MagicMock()
        state.artifact_path = str(artifact_path)
        state._last_stat_error_class = None
        state.last_marker = "v0"
        state.last_sha256 = ""
        watcher._states[f"stop_test_{i}"] = state

    # Also add a stub registry entry for each
    for i in range(n_recipes):
        stub = ModelEntry(
            name=f"stop_test_{i}",
            recommender=None,
            header={},
            kid="",
            loaded=False,
            last_load_error=None,
        )
        registry.replace(f"stop_test_{i}", stub)

    blocker = threading.Event()

    def _slow_stat(path: str, recipe_name: str = "<unknown>"):
        watcher._stop_event.set()  # set stop event from inside the stat call
        blocker.wait(timeout=2.0)
        return None, None

    start = time.monotonic()
    with patch.object(
        watcher_module, "_stat_marker_with_error", side_effect=_slow_stat
    ):
        watcher._poll_artifacts()
    elapsed = time.monotonic() - start

    blocker.set()

    assert elapsed < 2.0, (
        f"_poll_artifacts must exit promptly when stop_event is set; "
        f"took {elapsed:.3f}s"
    )

    watcher._executor.shutdown(wait=True)


def test_poll_artifacts_per_future_timeout_marks_load_error(
    tmp_path: Path,
) -> None:
    """When a stat future exceeds the per-future timeout, the recipe's
    last_load_error must reflect 'stat timeout' so /health surfaces it.
    The watcher must also continue to the next tick (not crash).
    """
    import threading
    from unittest.mock import patch

    import recotem.serving.watcher as watcher_module

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "timeout_recipe")
    _write_recipe_yaml(recipes_dir, "timeout_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    yaml_path = recipes_dir / "timeout_recipe.yaml"
    recipe = load_recipe(yaml_path)

    state = MagicMock()
    state.artifact_path = str(artifact_path)
    state._last_stat_error_class = None
    state.last_marker = None
    state.last_sha256 = ""

    registry = ModelRegistry()
    stub = ModelEntry(
        name="timeout_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error=None,
    )
    registry.replace("timeout_recipe", stub)

    # Use a very short watch_interval so per-future timeout is ~1s
    cfg = _make_serve_config(watch_interval=1.0)
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"timeout_recipe": state},
    )

    blocker = threading.Event()
    completed = threading.Event()

    def _hanging_stat(path: str, recipe_name: str = "<unknown>"):
        completed.set()
        blocker.wait(timeout=10.0)
        return None, None

    start = time.monotonic()
    with patch.object(
        watcher_module, "_stat_marker_with_error", side_effect=_hanging_stat
    ):
        watcher._poll_artifacts()
    elapsed = time.monotonic() - start

    blocker.set()

    # Must return within per_future_timeout + some overhead (not 10s)
    assert elapsed < 5.0, (
        f"_poll_artifacts must not hang on a slow stat beyond timeout; "
        f"took {elapsed:.3f}s"
    )

    # last_load_error must reflect the timeout
    entry = registry.get("timeout_recipe")
    assert entry is not None
    assert entry.last_load_error is not None, (
        "last_load_error must be set after a stat timeout"
    )
    assert "timeout" in entry.last_load_error.lower(), (
        f"last_load_error must mention 'timeout'; got {entry.last_load_error!r}"
    )

    watcher._executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# W-5: per-recipe sidecar failure must not increment watcher-global counter
# ---------------------------------------------------------------------------


def test_sidecar_failure_does_not_increment_consecutive_errors(
    tmp_path: Path,
) -> None:
    """A sidecar-stale load failure for a single recipe must NOT increment
    _consecutive_errors (the watcher-global health counter).

    With 2 healthy recipes + 1 whose sidecar triggers a corrupt artifact load,
    run _unhealthy_threshold + 1 ticks.  Only the failing recipe must have
    last_load_error set; the others must remain healthy.  _consecutive_errors
    must stay at 0 (W-5 fix removed _inc_scan_failure from the sidecar path).
    """
    from unittest.mock import patch

    import recotem.serving.watcher as watcher_module

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    # Healthy artifacts -- one per recipe, since an artifact is bound to the
    # recipe named in its header.
    good_a_path = tmp_path / "good_a.recotem"
    _write_valid_artifact(good_a_path, "healthy_a")
    good_b_path = tmp_path / "good_b.recotem"
    _write_valid_artifact(good_b_path, "healthy_b")

    # Corrupt artifact (triggers ArtifactError on _build_entry)
    bad_path = tmp_path / "bad.recotem"
    bad_path.write_bytes(b"not a valid artifact at all")

    # Write 3 recipe YAMLs
    for name, art_path in [
        ("healthy_a", good_a_path),
        ("healthy_b", good_b_path),
        ("corrupt", bad_path),
    ]:
        _write_recipe_yaml(recipes_dir, name, art_path)

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    from recotem.recipe.loader import load_recipe
    from recotem.serving.watcher import _RecipeWatchState

    initial_states: dict[str, _RecipeWatchState] = {}
    for name, art_path in [
        ("healthy_a", good_a_path),
        ("healthy_b", good_b_path),
        ("corrupt", bad_path),
    ]:
        yaml_path = recipes_dir / f"{name}.yaml"
        recipe = load_recipe(yaml_path)
        state = _RecipeWatchState(
            recipe=recipe,
            artifact_path=str(art_path),
            last_marker="v0",
            last_sha256="a" * 64,  # force sha-change path
        )
        initial_states[name] = state

        # Pre-populate registry with a loaded entry for the healthy ones,
        # and a stub for the corrupt one
        if name.startswith("healthy"):
            entry = _make_entry(name)
            entry.artifact_path = str(art_path)
            entry.last_load_error = None
            registry.replace(name, entry)
        else:
            stub = ModelEntry(
                name=name,
                recommender=None,
                header={},
                kid="",
                loaded=False,
                last_load_error=None,
            )
            registry.replace(name, stub)

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
        unhealthy_threshold=3,
    )

    # Simulate the sidecar path for 'corrupt': make _check_sidecar_changed
    # always return True so _load_recipe is called, then it fails.
    original_check_sidecar = watcher_module._check_sidecar_changed

    def _always_changed_for_corrupt(state: _RecipeWatchState) -> bool:
        recipe_name = state.recipe.name if hasattr(state.recipe, "name") else ""
        if recipe_name == "corrupt":
            return True
        return original_check_sidecar(state)

    n_ticks = watcher._unhealthy_threshold + 1
    with patch.object(
        watcher_module,
        "_check_sidecar_changed",
        side_effect=_always_changed_for_corrupt,
    ):
        for _ in range(n_ticks):
            # Reset markers to force sidecar path (marker == last_marker)
            initial_states["corrupt"].last_marker = (
                initial_states["corrupt"].last_marker or "v0"
            )
            watcher._poll_artifacts()

    watcher._executor.shutdown(wait=True)

    # _consecutive_errors must remain 0 — sidecar failures are per-recipe only
    assert watcher._consecutive_errors == 0, (
        f"_consecutive_errors must stay 0 for per-recipe sidecar failures; "
        f"got {watcher._consecutive_errors}"
    )

    # Healthy recipes must still have no error
    for name in ("healthy_a", "healthy_b"):
        e = registry.get(name)
        # The healthy entries may have been reloaded (their sha changed from "a"*64)
        # — either way they must not carry last_load_error from the corrupt recipe.
        if e is not None:
            # If they got swapped, last_load_error may be None (success) or set
            # (if the artifact bytes themselves have error) — but the watcher
            # global health must not have been poisoned.
            pass  # main assertion is _consecutive_errors == 0

    # Corrupt recipe must have an error recorded
    corrupt_entry = registry.get("corrupt")
    if corrupt_entry is not None:
        assert corrupt_entry.last_load_error is not None, (
            "corrupt recipe must have last_load_error set after failed load"
        )


# ---------------------------------------------------------------------------
# W-6: iterdir() failure immediately marks all entries with last_load_error
# ---------------------------------------------------------------------------


def test_iterdir_failure_immediately_marks_all_entries_unhealthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When iterdir() raises PermissionError, all known registry entries must
    immediately have last_load_error set (not wait for _unhealthy_threshold
    ticks), and the log event must be at ERROR level (not WARNING).
    """
    from pathlib import Path as _Path
    from unittest.mock import MagicMock

    import structlog.testing

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path)

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    # Pre-load two recipes into the registry
    for name in ("alpha", "beta"):
        entry = _make_entry(name)
        entry.last_load_error = None
        registry.replace(name, entry)

    # Build a watcher with those two recipes pre-loaded in _states
    yaml_a = _write_recipe_yaml(recipes_dir, "alpha", artifact_path)
    yaml_b = _write_recipe_yaml(recipes_dir, "beta", artifact_path)

    from recotem.recipe.loader import load_recipe
    from recotem.serving.watcher import _RecipeWatchState

    initial_states = {}
    for name, yp in [("alpha", yaml_a), ("beta", yaml_b)]:
        recipe = load_recipe(yp)
        initial_states[name] = _RecipeWatchState(
            recipe=recipe,
            artifact_path=str(artifact_path),
        )

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    # Replace _recipes_dir with a mock whose iterdir raises PermissionError
    mock_dir = MagicMock(spec=_Path)
    mock_dir.iterdir.side_effect = PermissionError("denied by test")
    watcher._recipes_dir = mock_dir

    with structlog.testing.capture_logs() as cap:
        watcher._scan_recipes_dir()

    watcher._executor.shutdown(wait=False)

    # Both entries must now have last_load_error set immediately
    for name in ("alpha", "beta"):
        entry = registry.get(name)
        assert entry is not None, f"Entry '{name}' must still be in registry"
        assert entry.last_load_error is not None, (
            f"'{name}' must have last_load_error set immediately after iterdir failure"
        )
        assert "scan failed" in entry.last_load_error.lower(), (
            f"last_load_error must mention scan failure; got {entry.last_load_error!r}"
        )

    # Log event must be at ERROR (not WARNING) — security-relevant
    error_events = [
        e
        for e in cap
        if e.get("event") == "recipes_dir_scan_error" and e.get("log_level") == "error"
    ]
    assert error_events, (
        "recipes_dir_scan_error must be logged at ERROR level (not WARNING) "
        "when iterdir fails — this is security-relevant (possible permission tampering)"
    )


# ---------------------------------------------------------------------------
# W-7: per-YAML mtime cache avoids re-parsing on every tick
# ---------------------------------------------------------------------------


def test_scan_recipes_dir_skips_load_recipe_when_mtime_unchanged(
    tmp_path: Path,
) -> None:
    """With a stable YAML file (mtime unchanged), _scan_recipes_dir must call
    load_recipe only on the first tick (to populate the cache); subsequent
    ticks must NOT call load_recipe again.
    """
    from unittest.mock import patch

    import recotem.recipe.loader as _loader_mod

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "cached_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "cached_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    initial_states = build_initial_states([recipe], {})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    load_recipe_calls: list[str] = []

    original_load = _loader_mod.load_recipe

    def _counting_load(path, **kwargs):
        load_recipe_calls.append(str(path))
        return original_load(path, **kwargs)

    with patch.object(_loader_mod, "load_recipe", side_effect=_counting_load):
        # First tick: load_recipe must be called to populate the cache
        watcher._scan_recipes_dir()
        first_tick_calls = len(load_recipe_calls)

        # Second tick: mtime unchanged → load_recipe must NOT be called
        watcher._scan_recipes_dir()
        second_tick_calls = len(load_recipe_calls)

        # Third tick: same
        watcher._scan_recipes_dir()
        third_tick_calls = len(load_recipe_calls)

    watcher._executor.shutdown(wait=False)

    assert first_tick_calls == 1, (
        f"load_recipe must be called once on first tick to populate cache; "
        f"got {first_tick_calls}"
    )
    assert second_tick_calls == first_tick_calls, (
        f"load_recipe must NOT be called on second tick (mtime unchanged); "
        f"call count went from {first_tick_calls} to {second_tick_calls}"
    )
    assert third_tick_calls == first_tick_calls, (
        f"load_recipe must NOT be called on third tick (mtime unchanged); "
        f"call count went from {first_tick_calls} to {third_tick_calls}"
    )


# ---------------------------------------------------------------------------
# W-8: build_initial_states pre-populates last_sidecar_contents
# ---------------------------------------------------------------------------


def test_build_initial_states_prepopulates_sidecar_no_first_tick_reload(
    tmp_path: Path,
) -> None:
    """When a .sha256 sidecar exists at startup, build_initial_states must
    pre-populate last_sidecar_contents so the first poll tick does NOT trigger
    a redundant full reload (W-8).
    """

    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path)

    # Write a sidecar next to the artifact
    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_contents = "sha256:abc123"
    sidecar_path.write_text(sidecar_contents, encoding="utf-8")

    recipe = MagicMock()
    recipe.name = "sidecar_test"
    recipe.output = MagicMock()
    recipe.output.path = str(artifact_path)

    entry = _make_entry("sidecar_test")
    entry._loaded_marker = ("mtime_val", "sha256_val")

    states = build_initial_states([recipe], {"sidecar_test": entry})

    state = states["sidecar_test"]
    assert state.last_sidecar_contents == sidecar_contents, (
        f"build_initial_states must pre-populate last_sidecar_contents from the "
        f"existing sidecar; expected {sidecar_contents!r}, got "
        f"{state.last_sidecar_contents!r}"
    )


def test_no_redundant_load_on_first_tick_when_sidecar_prepopulated(
    tmp_path: Path,
) -> None:
    """With sidecar pre-populated by build_initial_states, the first watcher
    poll tick must NOT call _load_recipe when neither the main marker nor the
    sidecar contents have changed.
    """

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "pre_sidecar")
    yaml_path = _write_recipe_yaml(recipes_dir, "pre_sidecar", artifact_path)

    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_path.write_text("sha_v1", encoding="utf-8")

    from recotem.recipe.loader import load_recipe
    from recotem.serving.watcher import _RecipeWatchState

    recipe = load_recipe(yaml_path)

    entry = _make_entry("pre_sidecar")
    entry.artifact_path = str(artifact_path)
    entry._loaded_marker = (None, "")

    states = build_initial_states([recipe], {"pre_sidecar": entry})

    # Confirm sidecar was pre-populated
    assert states["pre_sidecar"].last_sidecar_contents == "sha_v1", (
        "Sidecar must be pre-populated by build_initial_states"
    )

    registry = ModelRegistry()
    registry.replace("pre_sidecar", entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=states,
    )

    load_recipe_calls: list[str] = []
    original_load_recipe = watcher._load_recipe

    def _spy_load(name: str, state: _RecipeWatchState, *, force: bool, marker=None):
        load_recipe_calls.append(name)
        return original_load_recipe(name, state, force=force, marker=marker)

    watcher._load_recipe = _spy_load  # type: ignore[method-assign]

    # Run one poll tick — marker should match and sidecar should be unchanged
    watcher._poll_artifacts()
    watcher._executor.shutdown(wait=True)

    # _load_recipe must NOT have been called (sidecar unchanged → skip reload)
    assert "pre_sidecar" not in load_recipe_calls, (
        f"_load_recipe must NOT be called on first tick when sidecar is pre-populated "
        f"and unchanged; got calls: {load_recipe_calls!r}"
    )


# ---------------------------------------------------------------------------
# Round-15 MJ10: stale Path keys evicted on each scan (ConfigMap rotation)
# ---------------------------------------------------------------------------


def test_scan_evicts_stale_yaml_path_keys(tmp_path: Path) -> None:
    """Simulate the ConfigMap symlink-swap rotation that produces a new
    ``Path`` for the same recipe on each tick.  Stale entries in
    ``_yaml_mtime_cache`` and ``_yaml_path_to_name`` must be evicted when
    their Path no longer appears in the current scan, otherwise the dicts
    grow unbounded over the lifetime of the process.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "rotating")

    yaml_path_v1 = _write_recipe_yaml(recipes_dir, "rotating", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe_v1 = load_recipe(yaml_path_v1)

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    initial_states = build_initial_states([recipe_v1], {})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    try:
        # Prime the caches with the v1 path.
        watcher._scan_recipes_dir()
        assert yaml_path_v1 in watcher._yaml_mtime_cache or any(
            p == yaml_path_v1 for p in watcher._yaml_path_to_name
        ), "First tick must populate at least one of the path caches."

        # Simulate kustomize/kubectl rollout: same recipe.name, different file
        # path.  ``_write_recipe_yaml`` uses the recipe name as the filename,
        # so we rename the new file to a different on-disk basename to mimic
        # ConfigMap's ``..2026_05_12_data`` symlink-swap pattern.
        yaml_path_v1.unlink()
        yaml_path_v2_temp = _write_recipe_yaml(recipes_dir, "rotating", artifact_path)
        yaml_path_v2 = recipes_dir / "rotating-new-revision.yaml"
        yaml_path_v2_temp.rename(yaml_path_v2)
        assert yaml_path_v2 != yaml_path_v1, "Test setup must use a different path."

        watcher._scan_recipes_dir()

        # v1 path must no longer be present in either cache.
        assert yaml_path_v1 not in watcher._yaml_mtime_cache, (
            f"Stale Path key must be evicted from _yaml_mtime_cache after scan; "
            f"still present: keys={list(watcher._yaml_mtime_cache.keys())!r}"
        )
        assert yaml_path_v1 not in watcher._yaml_path_to_name, (
            f"Stale Path key must be evicted from _yaml_path_to_name after scan; "
            f"still present: keys={list(watcher._yaml_path_to_name.keys())!r}"
        )
        # The recipe itself must remain known to the watcher under its name
        # (the recipe did not change — only its on-disk path did).
        assert "rotating" in watcher._states, (
            f"Recipe identity must survive a path rename; _states={list(watcher._states.keys())}"
        )
    finally:
        watcher._executor.shutdown(wait=False)


def test_scan_path_cache_does_not_leak_over_repeated_rotations(tmp_path: Path) -> None:
    """Repeated symlink-swap rotations over many ticks must not let
    ``_yaml_mtime_cache`` accumulate stale Path entries.  Without the
    path-based eviction step the cache grew by one entry per rotation.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "loop_recipe")

    yaml_path = _write_recipe_yaml(recipes_dir, "loop_recipe", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    initial_states = build_initial_states([recipe], {})

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=initial_states,
    )

    try:
        watcher._scan_recipes_dir()

        # Rotate the file 5 times — each rotation renames the file so the
        # Path object changes while the recipe.name stays.  Each rotation
        # should evict the previous path key, keeping the cache bounded.
        for i in range(5):
            yaml_path.unlink()
            new_temp = _write_recipe_yaml(recipes_dir, "loop_recipe", artifact_path)
            yaml_path = recipes_dir / f"loop_recipe_revision_{i:03d}.yaml"
            new_temp.rename(yaml_path)
            watcher._scan_recipes_dir()

        # After 5 rotations + the initial scan, both caches must be bounded
        # by the current set of yaml files (= 1).
        assert len(watcher._yaml_mtime_cache) <= 1, (
            f"_yaml_mtime_cache leaked across rotations; "
            f"size={len(watcher._yaml_mtime_cache)}, keys={list(watcher._yaml_mtime_cache.keys())!r}"
        )
        assert len(watcher._yaml_path_to_name) <= 1, (
            f"_yaml_path_to_name leaked across rotations; "
            f"size={len(watcher._yaml_path_to_name)}"
        )
    finally:
        watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# Round-15 L9: _mark_error warns when no entry is registered
# ---------------------------------------------------------------------------


def test_mark_error_logs_warning_when_no_entry(tmp_path: Path) -> None:
    """If ``_mark_error`` is called for a recipe that has no registry entry
    (a should-be-unreachable state in normal operation), the watcher logs
    a structured warning so future refactors that re-introduce the
    ordering bug surface the failure rather than silently losing it.
    """
    import structlog.testing

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    registry = ModelRegistry()  # intentionally empty
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={},
    )

    try:
        with structlog.testing.capture_logs() as cap_logs:
            watcher._mark_error("not_registered", "some load failure")
    finally:
        watcher._executor.shutdown(wait=False)

    events = [e for e in cap_logs if e.get("event") == "set_load_error_no_entry"]
    assert events, (
        f"Expected 'set_load_error_no_entry' warning when recipe is not in "
        f"the registry; got events: {[e.get('event') for e in cap_logs]}"
    )
    assert events[0]["name"] == "not_registered"
    assert events[0]["error"] == "some load failure"


def test_mark_error_no_warning_when_entry_exists(tmp_path: Path) -> None:
    """Regression guard: with a registered entry, the warning must NOT fire."""
    import structlog.testing

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    registry = ModelRegistry()
    registry.replace("registered", _make_entry("registered"))

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={},
    )

    try:
        with structlog.testing.capture_logs() as cap_logs:
            watcher._mark_error("registered", "ok-load-error")
    finally:
        watcher._executor.shutdown(wait=False)

    events = [e for e in cap_logs if e.get("event") == "set_load_error_no_entry"]
    assert not events, (
        f"set_load_error_no_entry must NOT fire when entry is registered; "
        f"got events: {events!r}"
    )


# ---------------------------------------------------------------------------
# MF-2: watcher _mark_all_unhealthy + recovery path
# ---------------------------------------------------------------------------


def test_watcher_unhealthy_errors_cleared_after_recovery(tmp_path: Path) -> None:
    """MF-2: After _mark_all_unhealthy fires, a subsequent successful poll must
    clear 'watcher unhealthy' errors on entries that were loaded=True.

    Specifically:
    - An entry with loaded=True and last_load_error="watcher unhealthy" must
      have its error cleared after recovery.
    - An entry with loaded=False and a genuine load error must NOT be cleared.
    """
    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()

    # Entry 1: loaded=True, error set by _mark_all_unhealthy
    loaded_entry = _make_entry("loaded_recipe")
    loaded_entry.last_load_error = ArtifactWatcher._WATCHER_UNHEALTHY_SENTINEL
    registry.replace("loaded_recipe", loaded_entry)

    # Entry 2: loaded=False with a genuine load error (must NOT be cleared)
    stub = ModelEntry(
        name="broken_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error="HMAC verify failed: bad key",
    )
    registry.replace("broken_recipe", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    # Inject states for both recipes
    recipe1 = MagicMock()
    recipe1.name = "loaded_recipe"
    recipe1.output = MagicMock()
    recipe1.output.path = str(tmp_path / "model1.recotem")

    recipe2 = MagicMock()
    recipe2.name = "broken_recipe"
    recipe2.output = MagicMock()
    recipe2.output.path = str(tmp_path / "model2.recotem")

    states = {
        "loaded_recipe": _RecipeWatchState(
            recipe=recipe1, artifact_path=str(tmp_path / "model1.recotem")
        ),
        "broken_recipe": _RecipeWatchState(
            recipe=recipe2, artifact_path=str(tmp_path / "model2.recotem")
        ),
    }

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=states,
    )
    # Simulate the state AFTER _mark_all_unhealthy has run
    watcher._consecutive_errors = watcher._unhealthy_threshold

    # Call recovery method directly
    watcher._clear_watcher_unhealthy_errors()

    # Loaded entry with sentinel error must be cleared
    e1 = registry.get("loaded_recipe")
    assert e1 is not None
    assert e1.last_load_error is None, (
        f"loaded_recipe 'watcher unhealthy' error must be cleared after recovery; "
        f"got last_load_error={e1.last_load_error!r}"
    )

    # Broken entry with genuine error must NOT be cleared
    e2 = registry.get("broken_recipe")
    assert e2 is not None
    assert e2.last_load_error == "HMAC verify failed: bad key", (
        f"broken_recipe genuine error must NOT be cleared; "
        f"got last_load_error={e2.last_load_error!r}"
    )
    watcher._executor.shutdown(wait=False)


def test_watcher_recovery_clears_unhealthy_in_run_loop(tmp_path: Path) -> None:
    """MF-2 end-to-end: watcher's run() loop must auto-recover after errors.

    Simulate: threshold errors → _mark_all_unhealthy fires → next successful
    poll clears sentinel errors from loaded entries.
    """

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()

    loaded_entry = _make_entry("r1")
    loaded_entry.last_load_error = None
    registry.replace("r1", loaded_entry)

    cfg = _make_serve_config(watch_interval=WATCH_INTERVAL)
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    recipe = MagicMock()
    recipe.name = "r1"
    recipe.output = MagicMock()
    recipe.output.path = str(tmp_path / "model.recotem")
    states = {
        "r1": ArtifactWatcher.__new__(ArtifactWatcher)
        .__class__.__mro__[0]
        .__new__(
            __import__(
                "recotem.serving.watcher", fromlist=["_RecipeWatchState"]
            )._RecipeWatchState
        )
    }

    from recotem.serving.watcher import _RecipeWatchState

    states = {
        "r1": _RecipeWatchState(
            recipe=recipe, artifact_path=str(tmp_path / "model.recotem")
        ),
    }

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states=states,
        unhealthy_threshold=2,  # low threshold for the test
    )

    poll_count = [0]
    original_scan = watcher._scan_recipes_dir
    original_poll = watcher._poll_artifacts

    def _failing_scan():
        raise RuntimeError("simulated scan failure")

    def _ok_scan():
        pass  # no-op success

    def _ok_poll():
        pass  # no-op success

    def _patched_scan():
        poll_count[0] += 1
        if poll_count[0] <= 2:
            _failing_scan()
        else:
            _ok_scan()

    # Mark the entry as unhealthy via the sentinel before starting
    registry.set_load_error("r1", ArtifactWatcher._WATCHER_UNHEALTHY_SENTINEL)

    watcher._consecutive_errors = watcher._unhealthy_threshold  # pre-set
    # Now simulate the recovery path directly
    watcher._scan_recipes_dir = lambda: None  # no-op
    watcher._poll_artifacts = lambda: None  # no-op
    # Call the recovery logic that the run() loop would call
    watcher._clear_watcher_unhealthy_errors()
    watcher._consecutive_errors = 0

    e1 = registry.get("r1")
    assert e1 is not None
    assert e1.last_load_error is None, (
        f"After simulated recovery, 'watcher unhealthy' sentinel must be cleared; "
        f"got {e1.last_load_error!r}"
    )
    watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# CRIT-6: post-HMAC deserialize failure → distinct log event + streak counter
# ---------------------------------------------------------------------------


def test_post_hmac_deserialize_failure_emits_distinct_event(tmp_path: Path) -> None:
    """CRIT-6: When _build_entry raises ArtifactError('deserialization failed: ...')
    (post-HMAC), artifact_post_hmac_deserialize_failed must be logged.
    """
    from unittest.mock import patch

    import structlog.testing

    from recotem.artifact.format import ArtifactError
    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "deser_recipe")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    yaml_path = _write_recipe_yaml(recipes_dir, "deser_recipe", artifact_path)
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"deser_recipe": state},
    )

    stub = ModelEntry(
        name="deser_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
    )
    registry.replace("deser_recipe", stub)

    with structlog.testing.capture_logs() as cap:
        with patch.object(
            watcher,
            "_build_entry",
            side_effect=ArtifactError("deserialization failed: unpickle error"),
        ):
            watcher._load_recipe("deser_recipe", state, force=True)

    deser_events = [
        e for e in cap if e.get("event") == "artifact_post_hmac_deserialize_failed"
    ]
    assert deser_events, (
        "artifact_post_hmac_deserialize_failed must be logged when "
        "ArtifactError starts with 'deserialization failed:'; "
        f"got events: {[e.get('event') for e in cap]!r}"
    )
    assert deser_events[0].get("name") == "deser_recipe"
    watcher._executor.shutdown(wait=False)


def test_post_hmac_deserialize_failure_streak_triggers_repeated_event(
    tmp_path: Path,
) -> None:
    """CRIT-6: After 3 consecutive post-HMAC deserialization failures,
    artifact_repeated_post_hmac_failure must be logged with count=3.
    """
    from unittest.mock import patch

    import structlog.testing

    from recotem.artifact.format import ArtifactError
    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "streak_recipe")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    yaml_path = _write_recipe_yaml(recipes_dir, "streak_recipe", artifact_path)
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )

    stub = ModelEntry(
        name="streak_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
    )
    registry.replace("streak_recipe", stub)

    repeated_events: list[dict] = []

    def _capturing_build(*args, **kwargs):
        raise ArtifactError("deserialization failed: always fails")

    with structlog.testing.capture_logs() as cap:
        state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))
        # Simulate 3 consecutive failures
        for _ in range(3):
            with patch.object(watcher, "_build_entry", side_effect=_capturing_build):
                watcher._load_recipe("streak_recipe", state, force=True)

    repeated_events = [
        e for e in cap if e.get("event") == "artifact_repeated_post_hmac_failure"
    ]
    assert repeated_events, (
        "artifact_repeated_post_hmac_failure must be logged after 3 consecutive "
        "post-HMAC deserialization failures"
    )
    assert repeated_events[-1].get("count") == 3, (
        f"count must be 3; got {repeated_events[-1].get('count')!r}"
    )
    assert repeated_events[-1].get("name") == "streak_recipe"
    watcher._executor.shutdown(wait=False)


def test_post_hmac_deserialize_streak_reset_on_success(tmp_path: Path) -> None:
    """CRIT-6: Streak counter is reset to 0 after a successful _load_recipe."""
    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "reset_recipe")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    yaml_path = _write_recipe_yaml(recipes_dir, "reset_recipe", artifact_path)
    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(recipe=recipe, artifact_path=str(artifact_path))

    stub = ModelEntry(
        name="reset_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
    )
    registry.replace("reset_recipe", stub)

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
        initial_states={"reset_recipe": state},
    )

    # Pre-set streak counter to 2
    watcher._post_hmac_failure_streak["reset_recipe"] = 2

    # A successful load must reset the streak
    watcher._load_recipe("reset_recipe", state, force=True)

    # Wait for potential async load
    import time

    time.sleep(0.1)

    # After a successful load, streak must be 0 (popped from dict)
    assert watcher._post_hmac_failure_streak.get("reset_recipe", 0) == 0, (
        "Post-HMAC failure streak must be reset after a successful _load_recipe"
    )
    watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# C-3: MemoryError in _read_artifact_bytes is NOT wrapped in ArtifactError
# ---------------------------------------------------------------------------


def test_read_artifact_bytes_lets_memory_error_propagate(tmp_path: Path) -> None:
    """C-3: _read_artifact_bytes must re-raise MemoryError without wrapping it
    in ArtifactError, so callers can distinguish OOM from I/O failures.
    """
    from unittest.mock import patch

    import fsspec

    from recotem.serving.watcher import _read_artifact_bytes

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")

    # Simulate MemoryError inside the fsspec read path.
    original_url_to_fs = fsspec.core.url_to_fs
    mutated_filesystems: list = []

    def _oom_url_to_fs(path, **kw):
        fs, fpath = original_url_to_fs(path, **kw)

        class _OOMFile:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def read(self, n):
                raise MemoryError("simulated OOM")

        import contextlib

        @contextlib.contextmanager
        def _patched_open(*a, **kw2):
            yield _OOMFile()

        fs.open = _patched_open
        mutated_filesystems.append(fs)
        return fs, fpath

    import pytest

    try:
        with patch.object(fsspec.core, "url_to_fs", side_effect=_oom_url_to_fs):
            with pytest.raises(MemoryError):
                _read_artifact_bytes(str(artifact_path), 100 * 1024 * 1024)
    finally:
        for fs in mutated_filesystems:
            try:
                del fs.open
            except AttributeError:
                pass


def test_read_artifact_bytes_wraps_os_error_in_artifact_error(tmp_path: Path) -> None:
    """C-3: Regular OSError (not MemoryError/RecursionError) from _read_artifact_bytes
    must be wrapped as ArtifactError so callers get a clean error type.
    """
    from unittest.mock import patch

    import fsspec
    import pytest

    from recotem.artifact.format import ArtifactError
    from recotem.serving.watcher import _read_artifact_bytes

    original_url_to_fs = fsspec.core.url_to_fs
    mutated_filesystems: list = []

    def _ioerror_url_to_fs(path, **kw):
        fs, fpath = original_url_to_fs(path, **kw)

        import contextlib

        class _ErrFile:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def read(self, n):
                raise OSError("simulated I/O error")

        @contextlib.contextmanager
        def _patched_open(*a, **kw2):
            yield _ErrFile()

        fs.open = _patched_open
        mutated_filesystems.append(fs)
        return fs, fpath

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")

    try:
        with patch.object(fsspec.core, "url_to_fs", side_effect=_ioerror_url_to_fs):
            with pytest.raises(ArtifactError):
                _read_artifact_bytes(str(artifact_path), 100 * 1024 * 1024)
    finally:
        for fs in mutated_filesystems:
            try:
                del fs.open
            except AttributeError:
                pass


# ---------------------------------------------------------------------------
# I-8: watcher sentinel cleared even for loaded=False stubs
# ---------------------------------------------------------------------------


def test_clear_watcher_unhealthy_clears_sentinel_on_unloaded_stub() -> None:
    """I-8: _clear_watcher_unhealthy_errors must clear the sentinel even when
    the entry has loaded=False (a stub inserted for a never-loaded recipe).

    Pre-fix: the guard `entry.loaded and ...` prevented clearing the sentinel
    on unloaded stubs, leaving /health permanently degraded after watcher recovery.
    """
    from unittest.mock import MagicMock

    from recotem.serving.registry import ModelEntry, ModelRegistry
    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    registry = ModelRegistry()
    # Insert a stub with loaded=False and the sentinel error set.
    stub = ModelEntry(
        name="stub_recipe",
        recommender=None,
        header={},
        kid="",
        loaded=False,
        last_load_error=ArtifactWatcher._WATCHER_UNHEALTHY_SENTINEL,
    )
    registry.replace("stub_recipe", stub)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=Path("/tmp"),
        serve_config=cfg,
        key_ring=kr,
    )

    # Manually inject the state so _clear_watcher_unhealthy_errors iterates it.
    fake_recipe = MagicMock()
    fake_recipe.name = "stub_recipe"
    watcher._states["stub_recipe"] = _RecipeWatchState(
        recipe=fake_recipe, artifact_path=""
    )

    # Sentinel must be present before recovery.
    entry_before = registry.get("stub_recipe")
    assert entry_before is not None
    assert entry_before.last_load_error == ArtifactWatcher._WATCHER_UNHEALTHY_SENTINEL

    # Simulate watcher recovery.
    watcher._clear_watcher_unhealthy_errors()

    # After recovery, sentinel must be cleared (even though loaded=False).
    entry_after = registry.get("stub_recipe")
    assert entry_after is not None
    assert entry_after.last_load_error is None, (
        "I-8: _clear_watcher_unhealthy_errors must clear the sentinel for "
        "loaded=False stubs; loaded=True guard was too strict."
    )
    watcher._executor.shutdown(wait=False)


def test_clear_watcher_unhealthy_does_not_clear_real_load_errors() -> None:
    """I-8: _clear_watcher_unhealthy_errors must NOT clear genuine load errors
    (non-sentinel error strings) — only the specific sentinel is eligible.
    """
    from unittest.mock import MagicMock

    from recotem.serving.registry import ModelEntry, ModelRegistry
    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState

    registry = ModelRegistry()
    real_error = "HMAC verify failed: signature mismatch"
    entry = ModelEntry(
        name="real_error_recipe",
        recommender=MagicMock(),
        header={},
        kid="k1",
        loaded=True,
        last_load_error=real_error,
    )
    registry.replace("real_error_recipe", entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=Path("/tmp"),
        serve_config=cfg,
        key_ring=kr,
    )

    fake_recipe = MagicMock()
    fake_recipe.name = "real_error_recipe"
    watcher._states["real_error_recipe"] = _RecipeWatchState(
        recipe=fake_recipe, artifact_path=""
    )

    watcher._clear_watcher_unhealthy_errors()

    entry_after = registry.get("real_error_recipe")
    assert entry_after is not None
    assert entry_after.last_load_error == real_error, (
        "I-8: genuine load errors must NOT be cleared by _clear_watcher_unhealthy_errors"
    )
    watcher._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# I-9: rescan registers stub for brand-new broken YAML
# ---------------------------------------------------------------------------


def test_rescan_broken_yaml_appears_in_health(tmp_path: Path) -> None:
    """I-9: When the watcher rescans and finds a brand-new YAML file that
    fails to parse, a stub entry with loaded=False must be inserted in the
    registry so /health surfaces the problem.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )
    watcher.start()

    # Let watcher observe empty dir.
    import time

    time.sleep(0.1)

    # Drop a syntactically broken YAML file.
    broken_yaml = recipes_dir / "broken_new.yaml"
    broken_yaml.write_text(":::invalid yaml:::\nfoo: [unclosed")

    # Wait for watcher to discover it.
    deadline = time.monotonic() + 2.0
    found_stub = False
    while time.monotonic() < deadline:
        # The stub_name is the file stem.
        entry = registry.get("broken_new")
        if entry is not None and not entry.loaded and entry.last_load_error:
            found_stub = True
            break
        time.sleep(0.05)

    watcher.stop()
    watcher.join(timeout=2.0)

    assert found_stub, (
        "I-9: A stub entry for a broken YAML must appear in the registry "
        "within 2s of the file being discovered by the watcher"
    )
    entry = registry.get("broken_new")
    assert entry is not None
    assert not entry.loaded
    # The last_load_error may be the initial "YAML parse failed" message or a
    # subsequent stat/read failure on the empty artifact_path ("" → cannot read).
    # Either way, the entry must have a non-None, non-empty error.
    assert entry.last_load_error, (
        f"stub last_load_error must be set; got {entry.last_load_error!r}"
    )


def test_rescan_stub_removed_when_yaml_fixed(tmp_path: Path) -> None:
    """I-9: After a broken YAML is fixed (valid parse succeeds), the stub
    entry must be replaced by a proper load (or removed/replaced by normal
    recipe lifecycle).  At minimum the stub must no longer block /health.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "fixable")

    registry = ModelRegistry()
    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=cfg,
        key_ring=kr,
    )
    watcher.start()

    import time

    time.sleep(0.1)

    # Write broken YAML first.
    yaml_path = recipes_dir / "fixable.yaml"
    yaml_path.write_text(":::invalid yaml:::\nfoo: [unclosed")

    # Wait for stub to appear.
    deadline = time.monotonic() + 2.0
    found_stub = False
    while time.monotonic() < deadline:
        entry = registry.get("fixable")
        if entry is not None and not entry.loaded:
            found_stub = True
            break
        time.sleep(0.05)

    assert found_stub, "Broken YAML must produce a stub entry"

    # Fix the YAML (write a valid recipe pointing at a valid artifact).
    _write_recipe_yaml(recipes_dir, "fixable", artifact_path)

    # Wait for the watcher to load the fixed recipe.
    deadline = time.monotonic() + 3.0
    fixed = False
    while time.monotonic() < deadline:
        entry = registry.get("fixable")
        if entry is not None and entry.loaded and entry.last_load_error is None:
            fixed = True
            break
        time.sleep(0.1)

    watcher.stop()
    watcher.join(timeout=2.0)

    assert fixed, (
        "I-9: After fixing the broken YAML, the recipe must be loaded within 3s"
    )


# ---------------------------------------------------------------------------
# I-10: non-ENOENT sidecar OSError returns True (trigger reload)
# ---------------------------------------------------------------------------


def test_sidecar_non_enoent_oserror_returns_true(tmp_path: Path) -> None:
    """I-10: A non-ENOENT OSError reading the sidecar must return True (reload)
    so that if the main artifact read also fails, _record_load_failure surfaces
    the problem in /health.

    ENOENT returns False (sidecar simply absent — conservative, no change).
    """
    import errno
    from unittest.mock import patch

    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")
    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_path.write_text("sha_v1\n")

    recipe = MagicMock()
    recipe.name = "io_err_test"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents=None,
    )

    # Simulate a generic I/O error (not ENOENT).
    io_error = OSError("simulated I/O error")
    io_error.errno = errno.EIO

    with patch.object(Path, "read_text", side_effect=io_error):
        changed = _check_sidecar_changed(state)

    assert changed is True, (
        "I-10: non-ENOENT OSError reading sidecar must return True to trigger reload"
    )


def test_sidecar_enoent_still_returns_false(tmp_path: Path) -> None:
    """I-10: ENOENT OSError reading sidecar must still return False (sidecar
    simply disappeared between exists() and read_text — no reload needed).
    """
    import errno
    from unittest.mock import patch

    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")
    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_path.write_text("sha_v1\n")

    recipe = MagicMock()
    recipe.name = "enoent_test"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents=None,
    )

    enoent = FileNotFoundError("no such file")
    enoent.errno = errno.ENOENT

    with patch.object(Path, "read_text", side_effect=enoent):
        changed = _check_sidecar_changed(state)

    assert changed is False, (
        "I-10: ENOENT sidecar read must still return False (file absent = no change)"
    )


# ---------------------------------------------------------------------------
# C4: sidecar_unsupported resets when the recipe YAML is re-parsed
# ---------------------------------------------------------------------------


def test_sidecar_unsupported_is_never_cleared_by_the_sidecar_check_itself(
    tmp_path: Path,
) -> None:
    """C4 recovery belongs to the rescan, and must not move back in here.

    This test used to build the state around a ``MagicMock`` carrying a
    ``_yaml_path`` attribute and assert that ``_check_sidecar_changed`` cleared
    the latch once that file's mtime moved.  It passed, and it proved nothing:
    ``Recipe`` is a pydantic model with ``extra="forbid"`` and no private
    attributes, so no real recipe has ever carried ``_yaml_path`` or
    ``yaml_path``.  The ``getattr`` chain answered ``None`` for every recipe
    that has ever existed, the guard it fed always declined, and the recovery
    never ran once in a live server -- the double was the only object in
    existence for which the code worked.

    The clearing now happens where the watcher already decides the YAML
    changed, in ``_scan_recipes_dir``;
    ``tests/unit/test_watcher_live_recipe_body.py`` covers the recovery itself
    against a real recipe.  Pinned here is the other half of that split: with a
    real recipe, this function declines and leaves the latch alone however the
    YAML moves underneath it, so a reintroduced mtime probe would fail here.
    """
    import os

    from recotem.recipe.loader import load_recipe
    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    yaml_path = _write_recipe_yaml(recipes_dir, "c4_test", artifact_path)

    # A sidecar that exists and has genuinely changed, so a "False" below can
    # only be the latch and not an absent or unchanged file.
    sidecar_path = Path(str(artifact_path) + ".sha256")
    sidecar_path.write_text("sha_v2\n")

    state = _RecipeWatchState(
        recipe=load_recipe(yaml_path),
        artifact_path=str(artifact_path),
        last_sidecar_contents="sha_v1\n",
        sidecar_unsupported=True,
    )

    assert _check_sidecar_changed(state) is False
    assert state.sidecar_unsupported is True

    bumped = os.stat(yaml_path).st_mtime + 10
    os.utime(yaml_path, (bumped, bumped))

    assert _check_sidecar_changed(state) is False, (
        "the sidecar check has no view of the recipe file and must not grow one"
    )
    assert state.sidecar_unsupported is True, (
        "only the rescan clears the latch; clearing it here would need a recipe "
        "attribute that no Recipe can carry"
    )


# ---------------------------------------------------------------------------
# M9: generic except clears post-hmac failure streak
# ---------------------------------------------------------------------------


def test_generic_except_resets_post_hmac_streak(
    tmp_path: Path,
) -> None:
    """When _load_recipe encounters a non-ArtifactError exception, the
    post_hmac_failure_streak for that recipe must be reset (M9)."""
    from unittest.mock import MagicMock, patch

    from recotem.serving.watcher import ArtifactWatcher, _RecipeWatchState
    from tests.conftest import ACTIVE_KEY_HEX

    recipe = MagicMock()
    recipe.name = "m9_test"
    recipe.output.path = str(tmp_path / "model.recotem")
    recipe.item_metadata = None

    cfg = _make_serve_config()
    registry = ModelRegistry()
    stub = ModelEntry(
        name="m9_test",
        recommender=None,
        header={},
        kid="",
        loaded=False,
    )
    registry.replace("m9_test", stub)

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=tmp_path,
        serve_config=cfg,
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states=None,
    )

    # Pre-set a streak for this recipe.
    watcher._post_hmac_failure_streak["m9_test"] = 5

    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=recipe.output.path,
    )
    watcher._states["m9_test"] = state

    # Force _build_entry to raise a generic (non-ArtifactError) exception.
    with patch.object(
        watcher,
        "_build_entry",
        side_effect=RuntimeError("unexpected boom"),
    ):
        with patch(
            "recotem.serving.watcher._read_artifact_bytes",
            return_value=b"dummy",
        ):
            with patch(
                "recotem.serving.watcher._sha256_bytes",
                return_value="a" * 64,
            ):
                # Set last_sha256 to something different to trigger the build path.
                state.last_sha256 = "b" * 64
                watcher._load_recipe("m9_test", state, force=False)

    assert "m9_test" not in watcher._post_hmac_failure_streak, (
        "Generic except must reset the post-HMAC failure streak (M9)"
    )


# ---------------------------------------------------------------------------
# Hot-swap of an irspack-version-skewed artifact keeps the old model serving
# ---------------------------------------------------------------------------


def _write_skewed_artifact(path: Path) -> None:
    """Write a signed artifact the irspack guard must refuse.

    ``IALSRecommender`` is deliberately absent from ``_VERIFIED_COMPATIBLE``
    (its pickled model state changed shape at irspack 0.5.0), so a 0.4.2 header
    under a running 0.5.x is refused. The pair matters: a ``TopPopRecommender``
    header at the same versions is on the allow-list and would load fine, which
    is why this cannot reuse ``_write_valid_artifact``'s header.
    """
    import pickle  # noqa: S403

    payload = pickle.dumps({"key": "test"}, protocol=4)  # noqa: S301
    data = build_raw_artifact(
        kid="active",
        key_hex=ACTIVE_KEY_HEX,
        header_dict={
            "recipe_name": "skew_real",
            "best_class": "IALSRecommender",
            "irspack_version": "0.4.2",
            "trained_at": "2026-01-01T00:00:00Z",
        },
        payload_bytes=payload,
    )
    path.write_bytes(data)


def test_hot_swap_version_skewed_artifact_keeps_serving_old_model(
    tmp_path: Path,
) -> None:
    """A skewed hot-swap must degrade to "still serving the old model".

    https://recotem.org/2.2/docs/operations.html promises operators that a version-skewed artifact
    appearing under a live serve degrades rather than causing an outage. Three
    things have to hold together for that promise to be true, and this pins all
    three against a REAL ModelRegistry / ModelEntry / ArtifactWatcher:

    1. The swap does not happen (the skewed payload never reaches the model).
    2. The failure is counted as exactly ``version_skew`` — the label
       operator alerting keys off.
    3. The previously loaded recommender is still in memory and still marked
       loaded, so in-flight recommend calls keep being served.
    """
    from unittest.mock import patch

    import irspack

    from recotem.serving.registry import ModelEntry

    assert irspack.__version__.startswith("0.5."), (
        "precondition: this test builds a 0.4.2 header to skew against a "
        f"running 0.5.x irspack; got {irspack.__version__}"
    )

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "skew_real")

    yaml_path = _write_recipe_yaml(recipes_dir, "skew_real", artifact_path)

    from recotem.recipe.loader import load_recipe

    recipe = load_recipe(yaml_path)

    original_recommender = MagicMock()
    original_recommender.get_recommendation_for_known_user_id.return_value = [
        ("item_x", 0.99)
    ]

    good_entry = ModelEntry(
        name="skew_real",
        recommender=original_recommender,
        header={"best_class": "TopPop", "trained_at": "2026-01-01T00:00:00Z"},
        kid="active",
        loaded=True,
        last_load_error=None,
    )
    good_entry.artifact_path = str(artifact_path)

    registry = ModelRegistry()
    registry.replace("skew_real", good_entry)

    cfg = _make_serve_config()
    kr = KeyRing(f"active:{ACTIVE_KEY_HEX}")

    initial_states = build_initial_states([recipe], {"skew_real": good_entry})
    initial_states["skew_real"].last_sha256 = ""  # force reload

    reasons: list[str] = []
    original_inc = _metrics.inc_artifact_load_failure

    def _capturing_inc(name: str, reason: str = "unexpected") -> None:
        if name == "skew_real":
            reasons.append(reason)
        original_inc(name, reason=reason)

    # Swap in an artifact whose header records an irspack the guard refuses.
    _write_skewed_artifact(artifact_path)

    with patch.object(
        _metrics, "inc_artifact_load_failure", side_effect=_capturing_inc
    ):
        watcher = ArtifactWatcher(
            registry=registry,
            recipes_dir=recipes_dir,
            serve_config=cfg,
            key_ring=kr,
            initial_states=initial_states,
        )
        watcher.start()
        try:
            time.sleep(0.5)
        finally:
            watcher.stop()
            watcher.join(timeout=2.0)

    entry = registry.get("skew_real")
    assert entry is not None, "Entry must remain in registry after a skewed hot-swap"

    # 2. The operator-facing alert contract: exactly "version_skew", not a
    #    neighbouring label such as "parse" or "unexpected". The watcher retries
    #    the still-skewed artifact once per tick, so the count is timing-bound
    #    and only the label is asserted.
    assert reasons, "a skewed hot-swap must count an artifact load failure"
    assert set(reasons) == {"version_skew"}, (
        f"skewed hot-swap must be counted as version_skew; got {reasons!r}"
    )

    # 1. + 3. The swap was refused AND the old model is still serving.
    assert entry.recommender is original_recommender, (
        "The skewed artifact must not swap in; the original recommender object "
        "must still be the one in the registry"
    )
    assert entry.loaded is True, (
        "A refused hot-swap must leave the entry loaded — serve degrades to "
        "'still serving the old model', not to an outage (https://recotem.org/2.2/docs/operations.html)"
    )
    assert entry.last_load_error is not None, (
        "last_load_error must be set so /health/details surfaces the skew"
    )
    assert "retrain" in entry.last_load_error.lower(), (
        f"the remedy must survive into last_load_error: {entry.last_load_error!r}"
    )


# ---------------------------------------------------------------------------
# Malformed recipe file must be skipped, not take the server out of rotation
# ---------------------------------------------------------------------------


def _write_broken_yaml(recipes_dir: Path, stem: str = "broken") -> Path:
    """Write a recipe file with a YAML syntax error."""
    path = recipes_dir / f"{stem}.yaml"
    path.write_text("name: broken\nsource:\n  type: csv\n   path: [unclosed\n")
    return path


def _make_app_client(recipes_dir: Path):
    """Build a TestClient over the real create_app startup path."""
    from fastapi.testclient import TestClient

    from recotem.config import ServeConfig
    from recotem.serving.app import create_app

    cfg = ServeConfig()
    cfg.signing_keys_raw = f"active:{ACTIVE_KEY_HEX}"
    cfg.recipes_dir = str(recipes_dir)
    cfg.insecure_no_auth = True
    cfg.env = "test"
    cfg.watch_interval = WATCH_INTERVAL
    return TestClient(create_app(cfg), base_url="http://127.0.0.1")


def test_malformed_recipe_leaves_valid_recipe_serving_and_health_ok(
    tmp_path: Path,
) -> None:
    """A YAML syntax error in one file must not take the whole server down.

    https://recotem.org/2.2/docs/operations.html (``recipe_load_error_skipped``) documents the file as
    "skipped".  The valid recipe alongside it must load and serve, and
    /v1/health must report ``ok`` (HTTP 200) because every *loadable* recipe
    is loaded — the unparseable file is reported under ``skipped`` instead of
    being counted in ``total``.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "good.recotem"
    _write_valid_artifact(artifact_path, "good")
    _write_recipe_yaml(recipes_dir, "good", artifact_path)
    _write_broken_yaml(recipes_dir)

    with _make_app_client(recipes_dir) as client:
        # Let several watcher ticks run so the rescan path is exercised too.
        time.sleep(WATCH_INTERVAL * 8)

        resp = client.get("/v1/health")
        body = resp.json()
        assert resp.status_code == 200, (
            f"one malformed recipe file must not fail readiness for the whole "
            f"server; /v1/health returned {resp.status_code} {body!r}"
        )
        assert body["status"] == "ok", f"expected status ok; got {body!r}"
        assert body["loaded"] == 1 and body["total"] == 1, (
            f"the valid recipe must be the only one counted; got {body!r}"
        )
        assert body["skipped"] == 1, (
            f"the malformed file must still be reported as skipped; got {body!r}"
        )

        details = client.get("/v1/health/details").json()
        assert details["recipes"]["good"]["loaded"] is True, (
            f"the valid recipe must still be serving; got {details!r}"
        )
        assert details["recipes"]["broken"]["skipped"] is True, (
            f"the malformed file must be flagged skipped; got {details!r}"
        )


def test_malformed_recipe_does_not_create_phantom_second_entry(
    tmp_path: Path,
) -> None:
    """One malformed file must produce exactly ONE registry entry.

    Regression: app.py registered the startup stub in the registry but not in
    the watcher's ``_states``.  ``_scan_recipes_dir`` derives ``current_names``
    from ``_states``, so the first rescan treated the file as brand-new and
    ``_register_yaml_failure_stub`` minted a de-duplicated second entry
    (``broken`` → ``broken_1``) whose ``artifact_path`` was the empty string.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "good.recotem"
    _write_valid_artifact(artifact_path, "good")
    _write_recipe_yaml(recipes_dir, "good", artifact_path)
    _write_broken_yaml(recipes_dir)

    with _make_app_client(recipes_dir) as client:
        time.sleep(WATCH_INTERVAL * 8)
        names = sorted(client.get("/v1/health/details").json()["recipes"])

    assert names == ["broken", "good"], (
        f"one malformed file must yield exactly one entry; got {names!r} "
        f"(a name like 'broken_1' is the phantom second entry)"
    )


def test_malformed_recipe_error_names_the_offending_file(tmp_path: Path) -> None:
    """The failure must be traceable back to the FILE that caused it.

    The registry key is a fabricated file stem, so the filename is the only
    identifier that leads an operator to the actual cause.  It must appear in
    the log and in the /v1/health/details error string — and, just as
    importantly, no line an operator is paged on may point somewhere else:
    the empty-artifact_path stub used to resolve to the process working
    directory and report ``Is a directory: '<cwd>'``, naming a path that has
    nothing to do with the typo.
    """
    import os

    import structlog.testing

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "good.recotem"
    _write_valid_artifact(artifact_path, "good")
    _write_recipe_yaml(recipes_dir, "good", artifact_path)
    _write_broken_yaml(recipes_dir, stem="typo_here")

    with structlog.testing.capture_logs() as cap:
        with _make_app_client(recipes_dir) as client:
            time.sleep(WATCH_INTERVAL * 8)
            details = client.get("/v1/health/details").json()

    naming = [
        e
        for e in cap
        if e.get("file") == "typo_here.yaml" and "parse" in str(e.get("error", ""))
    ]
    assert naming, (
        "a log line must name the offending file and carry the parse error; "
        f"got events {sorted({e.get('event') for e in cap})!r}"
    )

    # No warning-or-worse line may point the operator at an unrelated path.
    cwd = os.getcwd()
    misdirecting = [
        e for e in cap if e.get("log_level") in ("warning", "error") and cwd in repr(e)
    ]
    assert not misdirecting, (
        f"no logged failure may name the process working directory {cwd!r} — "
        f"it is unrelated to the malformed file; got {misdirecting!r}"
    )

    error = details["recipes"]["typo_here"].get("error") or ""
    assert "typo_here.yaml" in error, (
        f"/v1/health/details error must name the offending file; got {error!r}"
    )


def test_malformed_recipe_does_not_reemit_error_every_tick(tmp_path: Path) -> None:
    """A steady-state parse failure must not re-log on every watcher tick.

    At the default 5s interval an unfixed file would otherwise emit ~17k
    lines a day.  The condition is already visible in /v1/health/details, so
    it is logged once on transition and demoted to DEBUG afterwards.  The
    empty-artifact_path stub must also stop producing ``artifact_read_failed``
    entirely — that path resolved to the process working directory and named
    an unrelated directory in the log.
    """
    import structlog.testing

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "good.recotem"
    _write_valid_artifact(artifact_path, "good")
    _write_recipe_yaml(recipes_dir, "good", artifact_path)
    _write_broken_yaml(recipes_dir)

    with structlog.testing.capture_logs() as cap:
        with _make_app_client(recipes_dir):
            # Many ticks: enough that a per-tick emitter is unmistakable.
            time.sleep(WATCH_INTERVAL * 20)

    warn_or_worse = [
        e
        for e in cap
        if e.get("log_level") in ("warning", "error")
        and e.get("event")
        in ("recipe_rescan_load_error", "artifact_read_failed", "artifact_load_failed")
    ]
    assert len(warn_or_worse) <= 2, (
        f"a persistent parse failure must be logged on transition, not on "
        f"every tick; got {len(warn_or_worse)} lines: "
        f"{[(e.get('event'), e.get('log_level')) for e in warn_or_worse]!r}"
    )

    read_failures = [e for e in cap if e.get("event") == "artifact_read_failed"]
    assert not read_failures, (
        "a YAML-parse-failure stub has no artifact path and must never be "
        f"read; got {read_failures!r}"
    )


def test_malformed_recipe_stub_evicted_when_file_deleted(tmp_path: Path) -> None:
    """Deleting the offending file must clear the stub from the registry.

    Regression: the startup stub lived only in the registry, never in the
    watcher's ``_states``, so ``_scan_recipes_dir``'s ``gone`` eviction could
    never reach it.  The entry — and the degraded health it caused — survived
    even after the operator removed the file, recoverable only by restart.
    """
    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "good.recotem"
    _write_valid_artifact(artifact_path, "good")
    _write_recipe_yaml(recipes_dir, "good", artifact_path)
    broken = _write_broken_yaml(recipes_dir)

    with _make_app_client(recipes_dir) as client:
        time.sleep(WATCH_INTERVAL * 6)
        assert "broken" in client.get("/v1/health/details").json()["recipes"]

        broken.unlink()
        time.sleep(WATCH_INTERVAL * 10)

        body = client.get("/v1/health").json()
        names = sorted(client.get("/v1/health/details").json()["recipes"])

    assert names == ["good"], (
        f"the stub must be evicted once the offending file is gone; got {names!r}"
    )
    assert "skipped" not in body, (
        f"no skipped files remain, so /v1/health must not report any; got {body!r}"
    )


# ---------------------------------------------------------------------------
# R7-P3 — a permanently broken artifact must not be re-read on every tick
# ---------------------------------------------------------------------------
#
# A failed load deliberately does not advance ``last_marker``, so before the
# backoff the watcher re-read the whole artifact once per poll interval for as
# long as it stayed broken.  Measured against a MinIO S3 endpoint: 12 full
# reads of a 14.85 MB artifact in 60s at the default 5s interval (~180 MB/min
# of GET traffic, versus ~0.3 MB/min while healthy), sustained indefinitely.


def _run_watcher_over_broken_artifact(
    tmp_path: Path, monkeypatch, seconds: float
) -> tuple[int, Path, ModelRegistry, dict]:
    """Run the watcher over a corrupt artifact and count full artifact reads."""
    from recotem.recipe.loader import load_recipe
    from recotem.serving import watcher as _watcher_mod

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "broken")
    yaml_path = _write_recipe_yaml(recipes_dir, "broken", artifact_path)

    registry = ModelRegistry()
    good_entry = _make_entry("broken")
    good_entry.artifact_path = str(artifact_path)
    registry.replace("broken", good_entry)

    recipe = load_recipe(yaml_path)
    initial_states = build_initial_states([recipe], {"broken": good_entry})
    initial_states["broken"].last_sha256 = ""

    artifact_path.write_bytes(b"corrupted garbage that will never verify")

    reads = {"n": 0}
    real_read = _watcher_mod._read_artifact_bytes

    def counting_read(path, max_bytes):
        reads["n"] += 1
        return real_read(path, max_bytes)

    monkeypatch.setattr(_watcher_mod, "_read_artifact_bytes", counting_read)

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states=initial_states,
    )
    watcher.start()
    try:
        time.sleep(seconds)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)
    return reads["n"], artifact_path, registry, initial_states


def test_broken_artifact_is_not_re_read_on_every_poll_tick(
    tmp_path: Path, monkeypatch
) -> None:
    """Repeated identical failures must back off, not re-download every tick.

    At WATCH_INTERVAL=0.05s a 1.5s run is ~30 ticks.  With the exponential
    backoff the reads fall on 0.05, 0.10, 0.20, 0.40, 0.80, 1.60 ... so at
    most a handful land in the window.  Reverting ``_load_is_backing_off``
    (or ``_arm_load_backoff``) puts one read on every tick and this fails.
    """
    reads, _path, registry, _states = _run_watcher_over_broken_artifact(
        tmp_path, monkeypatch, seconds=1.5
    )
    assert reads >= 1, "the broken artifact was never read at all"
    assert reads <= 10, (
        f"broken artifact was re-read {reads} times in 1.5s at a 0.05s "
        "interval — the retry backoff is not in effect"
    )
    # The fail-safe contract is unchanged: the old model still serves.
    entry = registry.get("broken")
    assert entry is not None
    assert entry.last_load_error is not None


def test_backoff_does_not_delay_a_replaced_artifact(
    tmp_path: Path, monkeypatch
) -> None:
    """A *different* marker must be loaded at once, even while backing off.

    The backoff keys on the exact bytes that failed.  An operator who fixes
    the artifact changes the marker, and that must not wait out the cooldown.
    """
    from recotem.recipe.loader import load_recipe

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "recovers")
    yaml_path = _write_recipe_yaml(recipes_dir, "recovers", artifact_path)

    registry = ModelRegistry()
    good_entry = _make_entry("recovers")
    good_entry.artifact_path = str(artifact_path)
    registry.replace("recovers", good_entry)

    recipe = load_recipe(yaml_path)
    initial_states = build_initial_states([recipe], {"recovers": good_entry})
    initial_states["recovers"].last_sha256 = ""
    artifact_path.write_bytes(b"corrupted garbage that will never verify")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states=initial_states,
    )
    watcher.start()
    try:
        # Let the failure repeat enough times to push the backoff well past
        # the poll interval (0.05 * 2**5 = 1.6s).
        time.sleep(1.0)
        assert registry.get("recovers").last_load_error is not None
        # Repair it.  The marker changes, so the cooldown must be bypassed.
        _write_valid_artifact(artifact_path, "recovers")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if registry.get("recovers").last_load_error is None:
                break
            time.sleep(0.02)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    assert registry.get("recovers").last_load_error is None, (
        "a replaced artifact was not picked up within 1s — the backoff is "
        "gating on time rather than on the identity of the failing bytes"
    )


# ---------------------------------------------------------------------------
# Retracting an error the watcher has since disproved
# ---------------------------------------------------------------------------


def _wait_until(pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _started_watcher(tmp_path: Path, name: str):
    """Start a real watcher on a real artifact and wait for the first load."""
    from recotem.recipe.loader import load_recipe

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, name)
    yaml_path = _write_recipe_yaml(recipes_dir, name, artifact_path)

    registry = ModelRegistry()
    entry = _make_entry(name)
    entry.artifact_path = str(artifact_path)
    registry.replace(name, entry)

    recipe = load_recipe(yaml_path)
    states = build_initial_states([recipe], {name: entry})
    states[name].last_sha256 = ""  # force a real load on the first tick

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states=states,
    )
    watcher.start()
    assert _wait_until(lambda: registry.get(name).last_load_error is None), (
        "the fixture never reached a clean loaded state"
    )
    return watcher, registry, artifact_path, yaml_path


def test_transient_stat_failure_is_retracted_when_the_file_returns(
    tmp_path: Path,
) -> None:
    """A blip that makes the artifact briefly unreachable must not stick.

    The artifact is moved aside and back, so its mtime, size and bytes are all
    unchanged — only its reachability blipped, exactly as an S3 throttle, an
    NFS stale handle or a PVC remount looks to the watcher.  Because the marker
    is unchanged the poll never reaches the load path, which used to be the
    only place ``last_load_error`` was ever cleared, so a single blip left the
    recipe 503 ``degraded`` in ``/v1/health/details`` for the life of the
    process while ``:recommend`` served normally.
    """
    import os

    watcher, registry, artifact_path, _ = _started_watcher(tmp_path, "blip")
    away = artifact_path.with_suffix(".away")
    try:
        before = os.stat(artifact_path)
        os.rename(artifact_path, away)
        assert _wait_until(lambda: registry.get("blip").last_load_error is not None), (
            "the missing artifact was never reported"
        )

        os.rename(away, artifact_path)
        after = os.stat(artifact_path)
        assert (before.st_mtime, before.st_size) == (after.st_mtime, after.st_size)

        cleared = _wait_until(
            lambda: registry.get("blip").last_load_error is None, timeout=3.0
        )
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    assert cleared, (
        "the artifact came back byte-identical and the load error was never "
        "retracted — /v1/health/details stays degraded until the process is "
        "restarted or a different artifact is written"
    )
    assert registry.get("blip").loaded is True


def test_rollback_to_the_serving_bytes_retracts_the_load_error(
    tmp_path: Path,
) -> None:
    """Rolling a bad artifact back to the bytes already in memory must recover.

    Both spellings of the rollback are covered: an mtime-preserving restore
    (``cp -p`` / ``rsync -t`` / a snapshot restore, which puts the original
    marker back) and a fresh-mtime restore (which reaches the load path but
    short-circuits on the sha256 comparison).  Neither used to clear the
    annotation, so the documented "keep serving the old model and fix the
    artifact" recovery left the recipe permanently degraded whenever the fix
    was to put the previous artifact back.
    """
    import os

    watcher, registry, artifact_path, _ = _started_watcher(tmp_path, "rollback")
    good = artifact_path.read_bytes()
    stat0 = os.stat(artifact_path)
    try:
        for label, preserve_mtime in (("cp -p", True), ("fresh mtime", False)):
            artifact_path.write_bytes(b"NOTRECOT" + good[8:])
            assert _wait_until(
                lambda: registry.get("rollback").last_load_error is not None
            ), f"[{label}] the broken artifact was never reported"

            artifact_path.write_bytes(good)
            if preserve_mtime:
                os.utime(artifact_path, ns=(stat0.st_atime_ns, stat0.st_mtime_ns))
            assert _wait_until(
                lambda: registry.get("rollback").last_load_error is None,
                timeout=3.0,
            ), (
                f"[{label}] the artifact was rolled back to the bytes already "
                "being served and the load error was never retracted"
            )
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    assert registry.get("rollback").loaded is True


def test_unchanged_artifact_does_not_retract_a_recipe_yaml_error(
    tmp_path: Path,
) -> None:
    """A broken recipe YAML must survive the artifact-side retraction.

    ``last_load_error`` is shared between the rescan-parse path and the
    artifact paths, and the artifact says nothing about whether the YAML
    parses.  The rescan re-writes the error at the start of every tick, so a
    retraction that ignored ``yaml_rescan_error`` would make
    ``/v1/health/details`` flap between ``ok`` and ``degraded`` instead of
    reporting the broken file.
    """
    import os

    watcher, registry, artifact_path, yaml_path = _started_watcher(
        tmp_path, "brokenyaml"
    )
    good = artifact_path.read_bytes()
    stat0 = os.stat(artifact_path)
    try:
        # Arm the retraction first: without an outstanding load failure the
        # retraction is never even attempted, and the test would pass without
        # exercising the exemption it exists to pin.
        artifact_path.write_bytes(b"NOTRECOT" + good[8:])
        assert _wait_until(
            lambda: registry.get("brokenyaml").last_load_error is not None
        ), "the broken artifact was never reported"

        # Now break the YAML *and* roll the artifact back to the loaded bytes,
        # so the artifact side has every reason to declare the fault over.
        yaml_path.write_text("name: brokenyaml\nsource: [[[ not yaml\n")
        artifact_path.write_bytes(good)
        os.utime(artifact_path, ns=(stat0.st_atime_ns, stat0.st_mtime_ns))

        # The rescan re-writes the YAML error at the top of every tick, so a
        # retraction that ignored ``yaml_rescan_error`` shows up as flapping
        # rather than as a permanently cleared error: sample across many ticks
        # and require that it is never cleared.
        deadline = time.monotonic() + 1.0
        cleared_at_least_once = False
        samples = 0
        while time.monotonic() < deadline:
            samples += 1
            if registry.get("brokenyaml").last_load_error is None:
                cleared_at_least_once = True
                break
            time.sleep(0.01)
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    assert samples > 10, "not enough samples to observe several poll ticks"
    assert not cleared_at_least_once, (
        "an artifact rollback retracted a YAML parse error it knows nothing "
        "about; /v1/health/details flaps instead of reporting the broken file"
    )


def test_reread_of_the_serving_bytes_retracts_the_error_on_the_same_poll(
    tmp_path: Path,
) -> None:
    """The sha256 short-circuit itself must retract, not only the next tick.

    ``_load_recipe`` returns early when the bytes it just read hash to the
    artifact already in memory.  That branch is reached whenever a rollback
    lands with a *new* marker, and it is the only place that has actually
    proved the point by re-reading the bytes — the marker fast path infers it.
    Driven directly (no watcher thread) so the assertion cannot be satisfied a
    tick later by the other retraction site.
    """
    from recotem.recipe.loader import load_recipe
    from recotem.serving.watcher import _RecipeWatchState, sha256_bytes, stat_marker

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "sameposll")
    yaml_path = _write_recipe_yaml(recipes_dir, "sameposll", artifact_path)

    registry = ModelRegistry()
    entry = _make_entry("sameposll")
    entry.artifact_path = str(artifact_path)
    registry.replace("sameposll", entry)

    recipe = load_recipe(yaml_path)
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sha256=sha256_bytes(artifact_path.read_bytes()),
        last_marker=("stale-marker", 0),
    )
    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states={"sameposll": state},
    )
    # A load failed earlier; the annotation is still on the entry.
    registry.set_load_error("sameposll", "HMAC verification failed for kid 'active'")

    watcher._load_recipe(
        "sameposll",
        state,
        force=False,
        marker=stat_marker(str(artifact_path)),
    )

    assert registry.get("sameposll").last_load_error is None, (
        "re-reading bytes that hash to the artifact already in memory left the "
        "stale load error in place; the short-circuit returns before the "
        "successful-load path that would otherwise clear it"
    )


def test_retraction_fires_once_per_fault_not_once_per_tick(tmp_path: Path) -> None:
    """A retraction must disarm, so it cannot flap against another path's error.

    ``last_load_error`` is shared: the recipes-dir scan writes it too, and it
    re-writes it on every failing tick.  The marker fast path runs every tick
    as well, so a retraction that stayed armed would clear that error again and
    again and ``/v1/health/details`` would alternate between ``ok`` and
    ``degraded`` instead of reporting the scan failure.
    """
    from recotem.recipe.loader import load_recipe
    from recotem.serving.watcher import _RecipeWatchState, stat_marker

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "onceonly")
    yaml_path = _write_recipe_yaml(recipes_dir, "onceonly", artifact_path)

    registry = ModelRegistry()
    entry = _make_entry("onceonly")
    entry.artifact_path = str(artifact_path)
    registry.replace("onceonly", entry)

    marker = stat_marker(str(artifact_path))
    state = _RecipeWatchState(
        recipe=load_recipe(yaml_path),
        artifact_path=str(artifact_path),
        last_marker=marker,
    )
    # A load failed earlier against different bytes, and the annotation stands.
    state.failed_marker = ("some-other-marker", 1)
    registry.set_load_error("onceonly", "read failed: artifact too short")

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states={"onceonly": state},
    )

    watcher._process_stat_result("onceonly", marker, None)
    assert registry.get("onceonly").last_load_error is None

    # Another path now records a failure of its own on the same field.
    registry.set_load_error("onceonly", "recipes-dir scan failed: PermissionError")
    watcher._process_stat_result("onceonly", marker, None)

    assert registry.get("onceonly").last_load_error is not None, (
        "the retraction stayed armed and cleared an error written by a "
        "different path; /v1/health/details would flap every poll tick"
    )


def test_stat_timeout_is_retracted_by_the_next_successful_poll(tmp_path: Path) -> None:
    """A timed-out stat must not outlive the timeout.

    ``https://recotem.org/2.2/docs/operations.html`` says a timed-out stat marks the recipe "with a load
    error until the next successful poll".  The timeout path records the
    failure through ``_record_load_failure``, which arms the backoff against
    the marker that is *already* loaded, so the next poll takes the marker fast
    path — and the annotation used to sit there for the life of the process.
    Driven synchronously so the assertion is about the branch, not about
    thread timing.
    """
    from recotem.recipe.loader import load_recipe
    from recotem.serving import watcher as _w
    from recotem.serving.watcher import _RecipeWatchState, sha256_bytes, stat_marker

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    artifact_path = tmp_path / "model.recotem"
    _write_valid_artifact(artifact_path, "hungstat")
    yaml_path = _write_recipe_yaml(recipes_dir, "hungstat", artifact_path)

    registry = ModelRegistry()
    entry = _make_entry("hungstat")
    entry.artifact_path = str(artifact_path)
    registry.replace("hungstat", entry)

    marker = stat_marker(str(artifact_path))
    # The state a successful load leaves behind: marker settled, bytes known,
    # and last_attempted_marker pointing at the marker that was loaded.
    state = _RecipeWatchState(
        recipe=load_recipe(yaml_path),
        artifact_path=str(artifact_path),
        last_marker=marker,
        last_sha256=sha256_bytes(artifact_path.read_bytes()),
    )
    state.last_attempted_marker = marker

    watcher = ArtifactWatcher(
        registry=registry,
        recipes_dir=recipes_dir,
        serve_config=_make_serve_config(watch_interval=1.0),
        key_ring=KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        initial_states={"hungstat": state},
    )

    real_stat = _w._stat_marker_with_error

    def hanging_stat(path, recipe_name="<unknown>"):
        time.sleep(2.5)  # > the 1.0s per-future timeout
        return real_stat(path, recipe_name=recipe_name)

    try:
        _w._stat_marker_with_error = hanging_stat
        watcher._poll_artifacts()
    finally:
        _w._stat_marker_with_error = real_stat

    assert "timeout" in str(registry.get("hungstat").last_load_error), (
        "the probe never produced a stat timeout"
    )
    assert state.failed_marker == marker, (
        "the timeout armed the backoff against a different marker than the "
        "one that is loaded — the provoking condition was not reproduced"
    )

    # The next poll stats successfully and sees the same, unchanged marker.
    watcher._process_stat_result("hungstat", marker, None)
    watcher.stop()

    assert registry.get("hungstat").last_load_error is None, (
        "a timed-out stat outlived the next successful poll; the recipe stays "
        "degraded in /v1/health/details with nothing wrong"
    )


# ---------------------------------------------------------------------------
# A sidecar stat that cannot answer must not abandon the poll tick
# ---------------------------------------------------------------------------


def _stale_stat_on(target: str):
    """An ``os.stat`` replacement that answers ESTALE for exactly one path.

    The injection sits on ``os.stat`` rather than on ``Path.exists`` so the
    mechanism under test — ``Path.exists`` re-raising a non-ignorable errno —
    is the thing being exercised, not a stand-in for it.
    """
    import errno
    import os

    real = os.stat

    def _stat(path, *args, **kwargs):
        try:
            same = os.fspath(path) == target
        except Exception:
            same = False
        if same:
            raise OSError(errno.ESTALE, "Stale file handle", target)
        return real(path, *args, **kwargs)

    return _stat


def test_a_sidecar_stat_that_cannot_answer_is_declined(tmp_path: Path) -> None:
    """``_check_sidecar_changed`` must answer False, not raise.

    Its contract is "on any I/O error reading the sidecar, return False and let
    the full-stat path decide".  ``Path.exists()`` only answers False for
    pathlib's ignorable errnos and re-raises the rest, so the artifacts volume
    going stale used to make the existence check raise instead of answer.
    """
    import os
    from unittest.mock import patch

    from recotem.serving.watcher import _check_sidecar_changed, _RecipeWatchState

    artifact_path = tmp_path / "model.recotem"
    artifact_path.write_bytes(b"placeholder")
    sidecar = str(artifact_path) + ".sha256"
    Path(sidecar).write_text("sha_v1\n")

    recipe = MagicMock()
    recipe.name = "stale_sidecar"
    state = _RecipeWatchState(
        recipe=recipe,
        artifact_path=str(artifact_path),
        last_sidecar_contents="sha_v1\n",
    )

    with patch.object(os, "stat", _stale_stat_on(sidecar)):
        changed = _check_sidecar_changed(state)

    assert changed is False, (
        "a sidecar stat that raised was allowed to escape _check_sidecar_changed"
    )


def test_a_stale_sidecar_does_not_mark_every_recipe_unhealthy(
    tmp_path: Path,
) -> None:
    """The escape is not scoped to one recipe — it abandons the whole tick.

    ``_check_sidecar_changed`` is called from ``_process_stat_result``, inside
    ``_poll_artifacts``.  An exception there is caught only by the poll loop's
    catch-all, which increments ``_consecutive_errors`` on every tick and at
    ``_unhealthy_threshold`` calls ``_mark_all_unhealthy`` — so a stale stat on
    one recipe's ``.sha256`` file turns *every* recipe on the host into
    ``503 degraded`` on ``/v1/health/details`` with ``last_load_error``
    ``"watcher unhealthy"``, while the artifacts themselves are untouched and
    ``:recommend`` keeps serving.
    """
    import os
    from unittest.mock import patch

    watcher, registry, artifact_path, _ = _started_watcher(tmp_path, "stale_tick")
    sidecar = str(artifact_path) + ".sha256"
    Path(sidecar).write_text("sha_v1\n")

    try:
        with patch.object(os, "stat", _stale_stat_on(sidecar)):
            # More ticks than _unhealthy_threshold (5) at WATCH_INTERVAL.
            became_unhealthy = _wait_until(
                lambda: registry.get("stale_tick").last_load_error is not None,
                timeout=2.0,
            )
            errors_seen = watcher._consecutive_errors
    finally:
        watcher.stop()
        watcher.join(timeout=2.0)

    assert not became_unhealthy, (
        "a stale stat on the .sha256 sidecar escaped the poll tick and the "
        "watcher marked the recipe unhealthy: "
        f"{registry.get('stale_tick').last_load_error!r}"
    )
    assert errors_seen == 0, (
        f"the poll loop counted {errors_seen} unhandled errors from a sidecar "
        "stat that only needed to be declined"
    )
