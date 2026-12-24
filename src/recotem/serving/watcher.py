"""ArtifactWatcher — background thread that polls recipe artifacts for changes.

Design (Watcher loop):
- Runs as a daemon thread; started once during app lifespan.
- Polls every ``watch_interval`` seconds with +-10% jitter.
- For each known recipe, stats the artifact pointer via fsspec.
- If the pointer's change-marker (ETag, or mtime/size plus — for a
  pointer-sized file — a digest of its contents) has changed, reads the entire
  artifact once into memory, computes sha256, HMAC-verifies, deserializes,
  then atomically replaces the registry entry.
- Concurrent stat() calls are bounded at 16 in-flight.
- Rescans the recipes directory each cycle: new YAML files are added; removed
  YAML files cause the entry to be dropped from the registry.
- On any failure: logs ERROR with the kid (never the key), marks
  ``last_load_error`` on the existing entry, and leaves the old model serving.
- Graceful stop: call ``stop()`` to request the thread to exit.

Integration assumptions:
- recotem.artifact.format.parse_header_from_bytes exists.
- recotem.artifact.signing.{verify_hmac, unpickle_payload, SafeUnpickler} exist.
- recotem.recipe.loader.load_recipe exists.
- recotem.metadata.loader.load_item_metadata exists.
"""

from __future__ import annotations

import errno
import hashlib
import json
import random
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import fsspec
import structlog

from recotem._artifact_identity import (
    RECIPE_NAME_MSG_PREFIX,
    check_artifact_recipe_hash,
    check_artifact_recipe_name,
)
from recotem._features import (
    FEATURE_STATE_MSG_PREFIX,
    FEATURE_VERSION_MSG_PREFIX,
    check_artifact_feature_state,
    check_artifact_feature_version,
)
from recotem._irspack_compat import (
    SKEW_MSG_PREFIX,
    check_artifact_irspack_version,
)
from recotem._log_safe import escape_control_chars
from recotem._log_safe import format_kid_for_log as _format_kid_for_log
from recotem._metrics_watcher import inc_recipes_dir_scan_failure as _inc_scan_failure
from recotem.artifact.format import SIZE_CAP_MSG_MARKER, ArtifactError
from recotem.recipe.errors import format_recipe_load_failure
from recotem.serving import metrics as _metrics
from recotem.serving._header_utils import extract_algorithms, normalize_config_digest
from recotem.serving._naming import dedup_stub_name
from recotem.serving.registry import ModelEntry, ModelRegistry

if TYPE_CHECKING:
    from recotem.artifact.signing import KeyRing
    from recotem.config import ServeConfig

logger = structlog.get_logger(__name__)

_MAX_CONCURRENT_STATS = 16

#: Start of the ``last_load_error`` written when the recipes directory cannot
#: be listed.  Recovery recognises its own annotation by it.
_SCAN_FAILED_PREFIX = "recipes-dir scan failed: "

# Sentinel used by build_initial_states to mark a recipe whose first stat
# raised an unexpected error (not just FileNotFoundError).  Distinct from
# ``None`` (file missing / not yet observed) so that the watcher's
# ``marker == state.last_marker`` fast-path is never wrongly satisfied:
# ``_STAT_ERROR_SENTINEL != None`` guarantees the recipe is retried on the
# next tick rather than silently frozen in the "unchanged" state (W-2).
_STAT_ERROR_SENTINEL = object()


# ---------------------------------------------------------------------------
# Artifact I/O helpers
# ---------------------------------------------------------------------------


def _read_artifact_bytes(path: str, max_bytes: int) -> bytes:
    """Read artifact bytes once from *path* via fsspec, resolving pointers.

    For ``versioning: append_sha`` (the documented default), ``path`` is a
    small ASCII pointer file whose contents reference the actual sha-suffixed
    artifact in the same directory.  We delegate to
    ``resolve_artifact_pointer`` so the rest of the serving layer always
    sees real artifact bytes regardless of the writer's versioning mode.

    Raises
    ------
    ArtifactError
        If the file cannot be opened or exceeds *max_bytes*.
    """
    from recotem.artifact.io import resolve_artifact_pointer

    try:
        fs, fpath = fsspec.core.url_to_fs(path)
        with fs.open(fpath, "rb") as fh:
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ArtifactError(
                f"artifact at '{path}' {SIZE_CAP_MSG_MARKER}{max_bytes}; refusing load"
            )
        # If `data` is a pointer file, resolve it transparently.
        # `resolve_artifact_pointer` enforces its own size cap on the resolved
        # artifact and raises ArtifactError if the target is missing.
        resolved_data, _resolved_path = resolve_artifact_pointer(
            data, fpath, fs, max_bytes
        )
        return resolved_data
    except ArtifactError:
        raise
    except (MemoryError, RecursionError):
        raise
    except Exception as exc:
        raise ArtifactError(f"cannot read artifact '{path}': {exc}") from exc


#: Upper bound on the size of a watched file whose *contents* are folded into
#: the change marker.  Mirrors the pointer cap in
#: ``recotem.artifact.io.resolve_artifact_pointer``: nothing larger can be a
#: pointer, and no real artifact is anywhere near this small (the signed
#: container's header JSON alone is bigger), so this read never touches an
#: artifact payload — at worst it reads a few hundred bytes of a truncated file.
_POINTER_PROBE_MAX_BYTES = 512


def _pointer_content_digest(
    fs: fsspec.AbstractFileSystem, fpath: str, size: Any
) -> str | None:
    """Return a digest of *fpath*'s contents when it is small enough to be a pointer.

    Under ``versioning: append_sha`` — the documented default — the path the
    watcher polls is not the artifact but a pointer file whose whole content is
    ``<stem>.<sha8>.recotem``.  ``sha8`` is always 8 hex characters, so every
    pointer for a given stem has the *same size*: the size half of the
    ``(mtime, size)`` marker can never discriminate between two of them, and
    change detection collapses onto mtime alone.  A rewrite that does not
    advance the mtime — a coarse-granularity filesystem, or mtime-preserving
    deploy tooling such as ``rsync -t`` / ``cp -p`` / a snapshot restore — is
    then missed permanently and silently.

    Folding the pointer's contents into the marker closes that gap for the cost
    of one 512-byte-capped read per poll, and only for files that are
    pointer-sized.  Files larger than :data:`_POINTER_PROBE_MAX_BYTES` (every real
    artifact, which is what ``versioning: always_overwrite`` puts at this path)
    return ``None`` and keep the previous ``(mtime, size)`` behaviour — hashing
    those on every tick would mean re-reading up to ``max_artifact_bytes`` per
    recipe per poll, which is exactly what the watcher's design avoids.

    Returns ``None`` when the file is too large, when the size is unusable, or
    when the read fails (a pointer deleted between ``info()`` and ``open()``, a
    permission error).  ``None`` degrades the marker to what it was before this
    check existed; it never fabricates a change.
    """
    try:
        size_bytes = int(size)
    except (TypeError, ValueError):
        return None
    if size_bytes < 0 or size_bytes > _POINTER_PROBE_MAX_BYTES:
        return None
    try:
        with fs.open(fpath, "rb") as fh:
            return _sha256_bytes(fh.read(_POINTER_PROBE_MAX_BYTES))
    except Exception:
        return None


def _stat_marker(path: str, recipe_name: str = "<unknown>") -> Any:
    """Return an opaque change-marker for *path*.

    For local filesystem: ``(mtime, size, content_digest)``, where
    ``content_digest`` is filled in only for pointer-sized files
    (see :func:`_pointer_content_digest`) and is ``None`` otherwise.
    For object stores: ETag or VersionId from fsspec info.

    Returns ``None`` when the file does not exist (``FileNotFoundError``).
    For all other errors (S3 throttle, IAM revoke, DNS failure, fsspec
    import errors) logs a structured ``artifact_stat_failed`` warning,
    increments ``recotem_artifact_stat_failures_total``, and still returns
    ``None`` so the watcher loop can continue.  Repeated failures keep
    emitting WARN — no rate-limiting at this level.
    """
    marker, _err = _stat_marker_with_error(path, recipe_name=recipe_name)
    return marker


def _stat_marker_with_error(
    path: str, recipe_name: str = "<unknown>"
) -> tuple[Any, str | None]:
    """Return ``(marker, error_class)`` for *path*.

    Identical to :func:`_stat_marker` but also returns the exception class
    name when a non-FileNotFoundError occurs, so callers can surface a more
    descriptive error in ``/health`` (distinguishing missing-file from
    network/IAM failure — M-9).

    Returns:
        ``(marker, None)``   — success; marker is the opaque change token.
        ``(None, None)``     — file not found (normal, no error to surface).
        ``(None, cls_name)`` — unexpected error; cls_name is the exc class.
    """
    try:
        fs, fpath = fsspec.core.url_to_fs(path)
        info = fs.info(fpath)
        etag = info.get("ETag") or info.get("etag") or info.get("VersionId")
        if etag:
            return etag, None
        mtime = info.get("mtime") or info.get("LastModified")
        size = info.get("size") or info.get("Size") or 0
        # An append_sha pointer's size is a constant, so (mtime, size) alone
        # cannot tell two pointers apart.  Fold the contents in for files small
        # enough to be a pointer; larger paths keep the (mtime, size) marker.
        return (mtime, size, _pointer_content_digest(fs, fpath, size)), None
    except FileNotFoundError:
        return None, None
    except Exception as exc:
        error_class = type(exc).__name__
        logger.warning(
            "artifact_stat_failed",
            recipe=recipe_name,
            error_class=error_class,
            error=str(exc),
        )
        _metrics.inc_artifact_stat_failure(recipe_name)
        return None, error_class


#: Upper bound on the per-recipe retry backoff for a load that keeps failing
#: on the same bytes.  The backoff doubles from one poll interval; capping at
#: five minutes keeps recovery bounded (an operator who fixes the artifact
#: waits at most this long even when the marker does not change) while cutting
#: the re-read rate for a permanently broken artifact by ~60x at the default
#: 5s interval.
_MAX_LOAD_RETRY_BACKOFF_SECONDS: float = 300.0


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Per-recipe watcher state
# ---------------------------------------------------------------------------


@dataclass
class _RecipeWatchState:
    """Internal state the watcher maintains per recipe."""

    #: The recipe **as it is on disk now**, refreshed by every rescan that
    #: re-parses the YAML.  ``None`` only for a YAML-parse-failure stub, which
    #: never parsed at all.
    #:
    #: This used to be the body parsed at process start and was never
    #: refreshed outside the two YAML-error-recovery branches below, so for a
    #: recipe that always parsed cleanly it stayed the startup body for the
    #: life of the process.  It was read as a proxy for "the body the serving
    #: model was built from", which it is only until the first hot-swap: edit
    #: a recipe and retrain, and the startup body is neither the body on disk
    #: nor the body the new artifact was trained from.  The watcher cannot
    #: reconstruct the trained-from body -- it holds only its ``recipe_hash``
    #: -- so the body on disk is the only one it can name, and it is the one
    #: ``app.py`` already uses on the startup load path.  Keeping the two
    #: paths on the same body is what makes the hot-swap path and a restart
    #: produce the same entry.
    recipe: Any  # Recipe
    #: Where the artifact for this recipe currently lives, i.e.
    #: ``recipe.output.path``.  Kept as a separate field rather than read
    #: through ``recipe`` because a re-point has to drop everything the
    #: watcher remembers about the previous file; see ``_repoint_artifact``.
    artifact_path: str
    last_marker: Any = None
    last_sha256: str = ""
    #: Last-known contents of the ``.sha256`` sidecar pointer file.
    #: ``None`` means we have not yet read the sidecar (or it does not exist).
    last_sidecar_contents: str | None = None
    #: Most recent stat-error class name, or ``None`` when the last stat
    #: succeeded.  Used by OBS-1 to demote repeated identical errors from
    #: WARNING to DEBUG so log aggregation is not flooded during an outage.
    _last_stat_error_class: str | None = None
    #: Signature of the most recent load/parse failure, or ``None`` when the
    #: last attempt succeeded.  Same purpose as ``_last_stat_error_class`` but
    #: for the read / build / rescan-parse paths, which retry every tick
    #: because a failed load never advances ``last_marker``.
    _last_failure_signature: str | None = None
    #: The change-marker the last *failed* load attempt was made against, and
    #: the ``time.monotonic()`` deadline before which that same marker must
    #: not be re-read.  A failed load deliberately does not advance
    #: ``last_marker`` so that a transient fault recovers on its own, but the
    #: retry re-downloads the whole artifact every tick — measured at 12 full
    #: reads of a 14.85 MB artifact in 60s against an S3 endpoint, ~180 MB/min
    #: sustained for as long as the artifact stays broken.  These two fields
    #: hold an exponential backoff over *identical* bytes only: a marker that
    #: differs from ``failed_marker`` (the operator replaced the artifact) is
    #: always read immediately.
    failed_marker: Any = None
    consecutive_load_failures: int = 0
    retry_not_before: float = 0.0
    #: Marker the in-flight ``_load_recipe`` call is reading for; promoted to
    #: ``failed_marker`` if that call fails.
    last_attempted_marker: Any = None
    #: Set to True after the first TypeError from artifact_path + ".sha256"
    #: so subsequent polls skip the sidecar check rather than flooding logs
    #: with the same warning on every poll cycle (M7).  Cleared by
    #: ``_scan_recipes_dir`` whenever the recipe YAML is re-parsed, so a
    #: changed configuration gets a fresh evaluation (C4).
    sidecar_unsupported: bool = False
    #: Counter for consecutive transient OSErrors on sidecar reads.  After
    #: 3 consecutive non-ENOENT OSErrors the watcher sets ``sidecar_unsupported``
    #: and skips sidecar checks until the recipe YAML is re-parsed, so a
    #: persistently unreadable sidecar cannot drive a reload every tick (m7).
    sidecar_io_error_count: int = 0
    #: True while the outstanding ``last_load_error`` on this recipe's registry
    #: entry is the one the rescan-parse path wrote.  Set where that path calls
    #: ``set_load_error``; cleared once the YAML parses again.  The flag exists
    #: so recovery clears *only* the rescan-parse error: ``last_load_error`` is
    #: shared with the artifact-load paths (``_record_load_failure``), and a
    #: successful YAML reparse says nothing about a broken artifact, so blanket
    #: clearing would hide a genuine load failure from ``/v1/health/details``.
    yaml_rescan_error: bool = False
    #: True while the outstanding ``last_load_error`` came from the *stat* side
    #: — the file was missing, the stat raised, or the stat future timed out —
    #: rather than from reading or building the artifact.  A stat failure says
    #: nothing about the bytes, so a later successful stat on the unchanged
    #: marker is proof enough that it has passed and the error may be retracted.
    #: A *load* failure is not retractable that way: the marker being unchanged
    #: means the same bytes are still there, so it stays until a read proves
    #: otherwise.  See ``_retract_stale_error``.
    stat_error_outstanding: bool = False


# ---------------------------------------------------------------------------
# ArtifactWatcher
# ---------------------------------------------------------------------------


class ArtifactWatcher(threading.Thread):
    """Background thread that hot-swaps models when artifacts change.

    Parameters
    ----------
    registry:
        The shared ModelRegistry.
    recipes_dir:
        Path to the directory containing *.yaml recipe files.
    serve_config:
        Loaded ServeConfig.
    key_ring:
        The KeyRing used to verify artifacts.  None when dev_allow_unsigned.
    initial_states:
        Mapping of recipe name to _RecipeWatchState capturing the marker
        and sha256 from the initial load.
    """

    #: Number of consecutive unhandled poll-loop exceptions before the watcher
    #: marks every known recipe as unhealthy.  Configurable for testing.
    _UNHEALTHY_THRESHOLD: int = 5

    def __init__(
        self,
        registry: ModelRegistry,
        recipes_dir: Path,
        serve_config: ServeConfig,
        key_ring: KeyRing | None,
        initial_states: dict[str, _RecipeWatchState] | None = None,
        *,
        unhealthy_threshold: int = 5,
    ) -> None:
        super().__init__(name="artifact-watcher", daemon=True)
        self._registry = registry
        self._recipes_dir = recipes_dir
        self._config = serve_config
        self._key_ring = key_ring
        self._stop_event = threading.Event()
        self._states: dict[str, _RecipeWatchState] = dict(initial_states or {})
        self._consecutive_errors: int = 0
        self._unhealthy_threshold: int = unhealthy_threshold
        # Per-recipe counter for consecutive post-HMAC deserialization failures.
        # Reset to 0 on success; triggers a distinct log event at threshold.
        self._post_hmac_failure_streak: dict[str, int] = {}
        self._executor: ThreadPoolExecutor = ThreadPoolExecutor(
            max_workers=_MAX_CONCURRENT_STATS,
            thread_name_prefix="artifact-stat",
        )
        # Maps each recipe YAML path to the recipe.name parsed from it.
        # recipe.name is authoritative and may differ from the file stem when
        # the YAML declares an explicit ``name:`` field.  Initialized empty;
        # populated by _scan_recipes_dir as YAML files are successfully parsed
        # (including pre-existing recipes from initial_states on the first
        # post-startup scan tick).  Until the first successful parse for a
        # given path, the parse-error fallback in _scan_recipes_dir falls back
        # to yaml_file.stem as a best-effort recipe name.
        self._yaml_path_to_name: dict[Path, str] = {}
        # Per-YAML mtime cache: maps Path → (mtime_float, Recipe) so that
        # _scan_recipes_dir can skip calling load_recipe() on files whose mtime
        # has not changed since the last successful parse (W-7).
        self._yaml_mtime_cache: dict[Path, tuple[float, Any]] = {}
        # Which file owns each recipe name, and the duplicates already warned
        # about.
        self._name_owner: dict[str, Path] = {}
        self._skipped_duplicates: set[Path] = set()
        # The last_load_error each entry carried before a recipes-dir scan
        # failure overwrote it, put back once the directory is readable again.
        self._errors_before_scan_failure: dict[str, str | None] = {}

    # ------------------------------------------------------------------
    # Public setup helpers (called by app.py before watcher.start())
    # ------------------------------------------------------------------

    def preseed_yaml_path(self, yaml_path: Path, stub_name: str) -> None:
        """Pre-register a yaml_path → stub_name mapping before the watcher starts.

        Called by app.py for each YAML-parse-failed stub so that:
        1. The first rescan can look up the stub_name for this file.
        2. The rescan error-handler finds the name in current_names and calls
           set_load_error on the stub entry rather than silently discarding the
           failure.

        A matching ``_RecipeWatchState`` is registered too.  ``_scan_recipes_dir``
        derives ``current_names`` from ``_states``, not from the registry, so a
        name that exists only in ``_yaml_path_to_name`` fails the
        ``existing_name in current_names`` test on the very first rescan: the
        file is then treated as brand-new and ``_register_yaml_failure_stub``
        mints a *second*, de-duplicated entry (``broken`` → ``broken_1``) for the
        same file.  Seeding ``_states`` here keeps one file to one entry, and
        also puts the name inside the ``gone`` eviction set so the stub is
        dropped once the file is fixed or deleted.

        Parameters
        ----------
        yaml_path:
            Absolute Path to the recipe YAML file that failed to parse at startup.
        stub_name:
            The stub name chosen by app.py (usually yaml_path.stem, de-duped).
        """
        self._yaml_path_to_name[yaml_path] = stub_name
        # recipe=None / artifact_path="": the YAML never parsed, so no output
        # path is known.  _poll_artifacts skips states with no artifact path.
        self._states.setdefault(
            stub_name, _RecipeWatchState(recipe=None, artifact_path="")
        )

    def stop(self) -> None:
        """Signal the watcher thread to exit and cancel any pending futures.

        Sets the stop event so the run() loop exits on its next iteration,
        then immediately shuts down the executor with ``cancel_futures=True``
        (Python 3.9+) so queued-but-not-started tasks are discarded and no
        new submissions are accepted.  In-flight calls (e.g. a hung
        ``fs.info()`` on an unreachable S3) are NOT interrupted — OS-level
        I/O is non-interruptible — but no *new* work is queued, and the
        process can exit once its daemon thread is collected by the OS.

        This method is idempotent: calling it multiple times is safe.
        """
        self._stop_event.set()
        # cancel_futures=True (Python 3.9+) discards work not yet started,
        # preventing a K8s pod from blocking at shutdown on a queued stat()
        # against an unreachable object store (W-3).  ``wait=False`` means we
        # do not block here; the run() finally block's ``shutdown(wait=True)``
        # will block (briefly) until actually-running futures complete, but by
        # then the stop_event has already broken the poll loop so no new
        # futures are submitted.
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except RuntimeError:
            # Executor was already shut down — idempotent.
            pass

    # ------------------------------------------------------------------
    # Thread main loop
    # ------------------------------------------------------------------

    def run(self) -> None:
        logger.info("artifact_watcher_started", interval=self._config.watch_interval)
        try:
            while not self._stop_event.is_set():
                jitter = self._config.watch_interval * 0.1 * (random.random() * 2 - 1)
                sleep_secs = max(0.1, self._config.watch_interval + jitter)
                if self._stop_event.wait(sleep_secs):
                    break

                try:
                    self._scan_recipes_dir()
                    self._poll_artifacts()
                    # Successful poll — reset consecutive-error counter and clear
                    # any "watcher unhealthy" errors that were set by
                    # _mark_all_unhealthy.  Entries whose last_load_error was set
                    # for other reasons (e.g. real artifact load failure) must NOT
                    # be cleared here — only the sentinel value written by
                    # _mark_all_unhealthy is eligible for auto-recovery.
                    if self._consecutive_errors >= self._unhealthy_threshold:
                        self._clear_watcher_unhealthy_errors()
                    self._consecutive_errors = 0
                except (MemoryError, RecursionError):
                    raise  # Daemon thread dying is preferable to silent OOM loops
                except Exception:
                    self._consecutive_errors += 1
                    _metrics.inc_watcher_unhandled_error()
                    logger.exception(
                        "artifact_watcher_unhandled_error",
                        consecutive_errors=self._consecutive_errors,
                        threshold=self._unhealthy_threshold,
                    )
                    if self._consecutive_errors >= self._unhealthy_threshold:
                        self._mark_all_unhealthy()
        finally:
            try:
                self._executor.shutdown(wait=True)
            except RuntimeError:
                # Already shut down via stop() — safe to ignore.
                pass
            logger.info("artifact_watcher_stopped")

    def _mark_all_unhealthy(self) -> None:
        """Mark every known recipe as unhealthy after repeated poll failures.

        Called when ``_consecutive_errors`` reaches ``_unhealthy_threshold``.
        Sets ``last_load_error`` on every registry entry so ``/health`` and
        callers can detect that the watcher itself is unable to poll.  The
        stale models are *not* dropped — they keep serving while degraded.
        """
        logger.error(
            "artifact_watcher_unhealthy",
            consecutive_errors=self._consecutive_errors,
            threshold=self._unhealthy_threshold,
            message="watcher has failed repeatedly; marking all recipes unhealthy",
        )
        for name in list(self._states.keys()):
            self._registry.set_load_error(name, "watcher unhealthy")

    _WATCHER_UNHEALTHY_SENTINEL = "watcher unhealthy"

    def _clear_watcher_unhealthy_errors(self) -> None:
        """Clear watcher-set unhealthy errors on entries that are still loaded.

        Called when the poll loop recovers after a streak of consecutive errors
        that caused _mark_all_unhealthy() to run.  Only the sentinel error
        string ("watcher unhealthy") written by that method is eligible for
        auto-recovery.  Entries whose last_load_error was set for other
        reasons (e.g. real artifact load or HMAC failure) are not touched so
        operators see the original failure reason rather than a stale sentinel.

        Entries with loaded=False are also left alone — a truly failed load
        requires a new successful artifact load to recover, not a watcher-loop
        health event.
        """
        logger.info(
            "artifact_watcher_recovery",
            message="watcher recovered; clearing watcher_unhealthy errors on loaded entries",
        )
        for name in list(self._states.keys()):
            entry = self._registry.get(name)
            if entry is None:
                continue
            # Only clear the specific sentinel value; leave genuine load errors.
            # Note: do NOT gate on entry.loaded — a stub (loaded=False) that
            # had the watcher-unhealthy sentinel written should also be cleared
            # so /health recovers accurately after the watcher recovers.
            if entry.last_load_error == self._WATCHER_UNHEALTHY_SENTINEL:
                self._registry.set_load_error(name, None)

    # ------------------------------------------------------------------
    # Directory rescan
    # ------------------------------------------------------------------

    def _register_yaml_failure_stub(self, yaml_file: Path, error: Exception) -> None:
        """Register a stub ModelEntry for a brand-new YAML file that failed to parse.

        Called from _scan_recipes_dir when a YAML file has never been seen before
        (not in _yaml_path_to_name) and its parse fails.  Inserts a stub entry
        with loaded=False so /health surfaces the broken YAML, mirrors the startup
        behaviour in app.py.

        After registration the stub_name is tracked in _states (with a sentinel
        artifact_path) and _yaml_path_to_name so that:
        - The next scan knows the name for this yaml_file.
        - If the file is later fixed, the stub is evicted via the normal gone/found
          path in _scan_recipes_dir.

        Parameters
        ----------
        yaml_file:
            The YAML file that failed to parse.
        error:
            The exception raised by load_recipe().
        """
        stub_name = dedup_stub_name(
            yaml_file.stem,
            lambda n: n in self._states or self._registry.get(n) is not None,
        )

        error_msg = format_recipe_load_failure(error, path=yaml_file)
        stub = ModelEntry(
            name=stub_name,
            recommender=None,
            header={},
            kid="",
            metadata_df=None,
            last_load_error=error_msg,
            artifact_path="",
            loaded=False,
            skipped=True,
        )
        self._registry.replace(stub_name, stub)
        _metrics.inc_artifact_load_failure(stub_name, reason="yaml")
        _metrics.set_model_loaded(stub_name, False)

        # Create a minimal _RecipeWatchState using a sentinel recipe object.
        # artifact_path stays empty because the YAML never parsed, so no
        # output path is known; _poll_artifacts skips such states entirely.
        stub_state = _RecipeWatchState(recipe=None, artifact_path="")
        # Record the failure signature now: the warning below already reports
        # this parse error, and from the next tick onwards the same file takes
        # the "existing recipe" branch, which would otherwise repeat it.
        stub_state._last_failure_signature = f"rescan:{type(error).__name__}:{error}"
        self._states[stub_name] = stub_state
        self._yaml_path_to_name[yaml_file] = stub_name

        # ``category`` distinguishes a syntax error from a schema violation in
        # the structured log; the event name is left alone because operators
        # alert on it.
        logger.warning(
            "recipe_yaml_parse_failed_on_rescan_new_file",
            file=yaml_file.name,
            name=stub_name,
            category=getattr(error, "category", "unknown"),
            error=str(error),
        )

    def _scan_recipes_dir(self) -> None:
        """Detect added/removed YAML files and update the registry."""
        try:
            yaml_files = sorted(
                f
                for f in self._recipes_dir.iterdir()
                if f.is_file() and f.suffix == ".yaml"
            )
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            error_class = type(exc).__name__
            # Upgrade to ERROR — a PermissionError here may indicate that
            # someone tampered with directory permissions (security-relevant).
            logger.error(
                "recipes_dir_scan_error",
                error=str(exc),
                error_class=error_class,
            )
            # Surface to ops via the neutral scan-failure counter.
            _inc_scan_failure(f"dir_iter_{error_class}")
            # Immediately mark every known recipe's load error so /health
            # surfaces the scan failure right away rather than waiting for
            # _unhealthy_threshold ticks (W-6).
            scan_error_msg = f"{_SCAN_FAILED_PREFIX}{exc}"
            for _name in list(self._states.keys()):
                entry = self._registry.get(_name)
                error = None if entry is None else entry.last_load_error
                if not (error or "").startswith(_SCAN_FAILED_PREFIX):
                    self._errors_before_scan_failure[_name] = error
                self._registry.set_load_error(_name, scan_error_msg)
                # W2: also bump the artifact-load-failure counter per recipe
                # so Prometheus alerts on dir-scan failures can be expressed
                # in terms of this counter rather than the neutral scan counter.
                _metrics.inc_artifact_load_failure(_name, reason="dir_scan")
            return

        self._retract_scan_errors()
        current_names = set(self._states.keys())
        found_names: set[str] = set()

        for yaml_file in yaml_files:
            try:
                import os

                from recotem.recipe.loader import load_recipe

                # W-7: skip re-parsing YAML files whose mtime has not changed
                # since the last successful parse, avoiding repeated disk reads
                # and Pydantic validation on every poll tick.
                try:
                    current_mtime = os.stat(yaml_file).st_mtime
                except OSError:
                    current_mtime = None

                cached = self._yaml_mtime_cache.get(yaml_file)
                if (
                    cached is not None
                    and current_mtime is not None
                    and cached[0] == current_mtime
                ):
                    recipe = cached[1]
                    reparsed = False
                else:
                    recipe = load_recipe(yaml_file, recipes_root=self._recipes_dir)
                    reparsed = True
                    if current_mtime is not None:
                        self._yaml_mtime_cache[yaml_file] = (current_mtime, recipe)
            except Exception as exc:
                # YAML parse/load failed on rescan.  Distinguish "transient
                # error on an existing recipe" from "brand-new YAML that has
                # never been loaded" to uphold the availability contract:
                # a transient parse error must NOT evict the currently-loaded
                # model (M-2).
                #
                # Strategy: use _yaml_path_to_name to look up the recipe name
                # that was previously parsed from this exact file (M-6).
                # Falling back to yaml_file.stem is retained for YAML files
                # that have never been successfully parsed (first-ever load
                # error), where the stem is the only available candidate.
                error_class = type(exc).__name__
                existing_name = self._yaml_path_to_name.get(yaml_file)
                if existing_name is None:
                    # Never successfully parsed before; use stem as fallback.
                    existing_name = (
                        yaml_file.stem if yaml_file.stem in current_names else None
                    )
                if existing_name is not None and existing_name in current_names:
                    # Keep the entry in found_names → it won't be deleted.
                    found_names.add(existing_name)
                    # Name the file in the health error too: for a parse
                    # failure the entry key is a fabricated file stem, so the
                    # filename is the only identifier that leads an operator
                    # back to the actual cause.
                    self._registry.set_load_error(
                        existing_name,
                        format_recipe_load_failure(
                            exc, path=yaml_file, context="on rescan"
                        ),
                    )
                    # Remember that *we* own the outstanding error so a later
                    # successful reparse can clear it without also clearing an
                    # artifact-load failure it knows nothing about.
                    existing_watch_state = self._states.get(existing_name)
                    if existing_watch_state is not None:
                        existing_watch_state.yaml_rescan_error = True
                    _metrics.inc_recipe_rescan_error(existing_name)
                    # An unfixed file fails identically on every tick and is
                    # already visible in /v1/health/details; log the transition
                    # only.  ``file=`` names the offending file so the operator
                    # has the actionable identifier, not just the stub name.
                    _fields = {
                        "file": yaml_file.name,
                        "recipe": existing_name,
                        "error": str(exc),
                    }
                    if self._failure_is_new(
                        existing_name, f"rescan:{error_class}:{exc}"
                    ):
                        logger.warning("recipe_rescan_load_error", **_fields)
                    else:
                        logger.debug("recipe_rescan_load_error_repeated", **_fields)
                else:
                    # Brand-new YAML that has never been parsed.  Register a
                    # stub entry so /health surfaces the broken YAML immediately,
                    # matching the startup behaviour (I-9).
                    self._register_yaml_failure_stub(yaml_file, exc)
                    stub_name = self._yaml_path_to_name.get(yaml_file)
                    if stub_name is not None:
                        found_names.add(stub_name)
                    logger.warning(
                        "recipe_rescan_load_error",
                        file=yaml_file.name,
                        error=str(exc),
                    )
                # Always increment the neutral scan-failure counter regardless
                # of whether the recipe was previously registered.  This gives
                # operators a reliable signal that per-recipe load errors are
                # occurring, even for brand-new YAML files that have not yet
                # entered the registry (M-6).
                _inc_scan_failure(error_class)
                continue

            found_names.add(recipe.name)

            # One file owns a name.  A second file declaring it is skipped, as
            # ``load_recipes_directory_lenient`` does at startup: otherwise a
            # copied recipe rewrites the served recipe's body and output.path.
            owner = self._name_owner.get(recipe.name)
            if owner not in (None, yaml_file) and self._still_declares(
                owner, recipe.name, yaml_files
            ):
                if yaml_file not in self._skipped_duplicates:
                    self._skipped_duplicates.add(yaml_file)
                    logger.warning(
                        "recipe_duplicate_name_skipped",
                        name=recipe.name,
                        file=yaml_file.name,
                    )
                continue
            self._name_owner[recipe.name] = yaml_file
            self._skipped_duplicates.discard(yaml_file)

            # Always keep the path→name map current so that a later parse
            # failure on this file uses the authoritative name rather than
            # the file stem (M-6).  This is a cheap dict update on each scan.
            self._yaml_path_to_name[yaml_file] = recipe.name

            if recipe.name not in self._states:
                logger.info("recipe_discovered", name=recipe.name)
                artifact_path = recipe.output.path
                state = _RecipeWatchState(recipe=recipe, artifact_path=artifact_path)
                self._states[recipe.name] = state
                # Track the yaml_path → recipe.name mapping so future rescan
                # error handling is not forced to rely on file stem (M-6).
                self._yaml_path_to_name[yaml_file] = recipe.name
                # Insert a stub entry BEFORE attempting the load so that if
                # the load fails, _record_load_failure → set_load_error finds
                # a registered entry and the failure is visible in /health.
                stub = ModelEntry(
                    name=recipe.name,
                    recommender=None,
                    header={},
                    kid="",
                    metadata_df=None,
                    last_load_error=None,
                    artifact_path=artifact_path,
                    loaded=False,
                )
                self._registry.replace(recipe.name, stub)
                # Do NOT call _load_recipe here (M-1): loading is a blocking
                # network I/O + deserialization operation that stalls the
                # watcher loop for slow object-store artifacts.  The stub has
                # last_marker=None so the next _poll_artifacts tick detects
                # marker-change and loads via the normal bounded-thread-pool
                # path.
                # next poll tick picks up new recipes via the marker-change
                # path (was synchronous; deadlock-prone for slow
                # object-store loads)
            else:
                # Recipe was already known.  If it was previously a YAML-failure
                # stub (artifact_path=""), update the state now that the YAML
                # parsed successfully so _poll_artifacts uses the correct path.
                existing_state = self._states[recipe.name]
                # The YAML parsed, so this is the recipe as it is on disk now.
                # Adopt it regardless of which recovery branch below does or
                # does not fire.  Without this the watcher keeps the body read
                # at process start: the drift comparison is wrong in both
                # directions (it warns after a retrain that made the two agree,
                # and stays silent when an edit made them disagree), and the
                # ``item_metadata`` table ``_build_entry`` joins against is the
                # one the startup body named, so a repointed metadata path plus
                # a retrain serves the new model on the old table with nothing
                # warning -- the hashes legitimately agree.
                existing_state.recipe = recipe
                if reparsed:
                    # C4: the recipe changed, so anything latched against the
                    # previous configuration gets a fresh evaluation.  The
                    # sidecar path is ``artifact_path + ".sha256"`` and
                    # ``artifact_path`` is ``output.path``, so an edit can move
                    # the sidecar out from under a latch set on the old one.
                    # This is the re-parse the latch's own comment asks about;
                    # it used to be looked for in ``_check_sidecar_changed``
                    # through ``getattr(recipe, "_yaml_path", None)``, an
                    # attribute ``Recipe`` does not define and, with
                    # ``extra="forbid"`` and no private attributes, cannot
                    # carry -- so the flag was never cleared and the sidecar
                    # backstop stayed off for the life of the process.
                    existing_state.sidecar_unsupported = False
                    existing_state.sidecar_io_error_count = 0
                if not existing_state.artifact_path and recipe.output.path:
                    logger.info(
                        "recipe_yaml_failure_recovered",
                        name=recipe.name,
                    )
                    existing_state.artifact_path = recipe.output.path
                    # Reset last_marker so the next tick triggers a fresh load.
                    existing_state.last_marker = None
                elif existing_state.yaml_rescan_error:
                    # An *already-loaded* recipe whose YAML broke and has now
                    # been repaired.  The stub branch above never fires for it
                    # (artifact_path was never cleared — the M-2 contract keeps
                    # the model serving through a parse error), so without this
                    # branch the rescan-parse error written on every broken tick
                    # is never retracted and /v1/health/details reports 503 for
                    # the life of the process.
                    logger.info(
                        "recipe_yaml_failure_recovered",
                        name=recipe.name,
                    )
                    # Safe because yaml_rescan_error says the outstanding error
                    # is the one *this* path wrote; an artifact-load failure
                    # never sets the flag and so is never cleared here.
                    self._registry.set_load_error(recipe.name, None)
                    # The corrected body is already adopted above; take the
                    # output path it derives so the repair takes effect.
                    existing_state.artifact_path = recipe.output.path
                    # Reset last_marker so the next tick reloads.  As in the
                    # discovery branch above, the load itself stays on the
                    # _poll_artifacts thread pool rather than blocking the
                    # scan (M-1).
                    existing_state.last_marker = None
                elif existing_state.artifact_path != recipe.output.path:
                    # Neither recovery branch fired, so this is a healthy
                    # recipe whose ``output.path`` was edited under the running
                    # watcher.  Follow it: ``output.path`` is where ``train``
                    # writes, and a watcher that keeps polling the path it read
                    # at discovery ignores the edit for the life of the process
                    # with nothing to show for it -- the drift warning is
                    # emitted from the load path, and no load ever happens at
                    # the new location.
                    self._repoint_artifact(
                        recipe.name, existing_state, recipe.output.path
                    )
                existing_state.yaml_rescan_error = False

        for gone in current_names - found_names:
            logger.info("recipe_removed", name=gone)
            self._registry.remove(gone)
            _metrics.set_model_loaded(gone, False)
            del self._states[gone]
            # Clean up the yaml_path → name mapping for removed recipes (M-6).
            stale_paths = [p for p, n in self._yaml_path_to_name.items() if n == gone]
            for p in stale_paths:
                del self._yaml_path_to_name[p]
                # Also evict the mtime cache entry so a re-added YAML with the
                # same path is fully re-parsed (W-7).
                self._yaml_mtime_cache.pop(p, None)

        # Path-based eviction: drop any cached entry whose Path was not seen
        # in this scan.  Without this step the mtime cache leaks slowly when
        # ConfigMap projections rotate via symlink swap (``..data`` →
        # ``..2026_05_xxx_data``) — each rescan produces a fresh Path object
        # for the same recipe, the recipe.name stays in ``found_names`` so
        # the ``gone`` branch above never fires, and old keys accumulate
        # indefinitely.  Eviction here is bounded by current_yaml_files set
        # membership so it does not regress the M-6 invariant that
        # ``_yaml_path_to_name`` outlives a transient parse error on a
        # still-present file (those paths are in ``current_yaml_files``).
        current_yaml_files = set(yaml_files)
        self._skipped_duplicates &= current_yaml_files
        stale_path_keys = [
            p for p in self._yaml_path_to_name if p not in current_yaml_files
        ]
        for p in stale_path_keys:
            self._yaml_path_to_name.pop(p, None)
            self._yaml_mtime_cache.pop(p, None)
        stale_mtime_keys = [
            p for p in self._yaml_mtime_cache if p not in current_yaml_files
        ]
        for p in stale_mtime_keys:
            self._yaml_mtime_cache.pop(p, None)

        if found_names != current_names:
            _metrics.set_active_recipes(self._registry.loaded_count())

    def _retract_scan_errors(self) -> None:
        """Undo the scan-failure annotations after a scan that succeeded.

        Nothing else would: an unchanged recipe and artifact take the fast
        paths, so only the next artifact load replaced the entry.
        """
        for name, previous in self._errors_before_scan_failure.items():
            entry = self._registry.get(name)
            if entry is not None and (entry.last_load_error or "").startswith(
                _SCAN_FAILED_PREFIX
            ):
                self._registry.set_load_error(name, previous)
        self._errors_before_scan_failure.clear()

    def _still_declares(self, owner: Path, name: str, yaml_files: list[Path]) -> bool:
        """Whether *owner* is still present and still the file for *name*.

        A file that does not parse keeps its name, so a half-written edit does
        not hand the served recipe to a duplicate.
        """
        from recotem.recipe.loader import load_recipe

        if owner not in yaml_files:
            return False
        try:
            cached = self._yaml_mtime_cache.get(owner)
            if cached is not None and cached[0] == owner.stat().st_mtime:
                return cached[1].name == name
            return load_recipe(owner, recipes_root=self._recipes_dir).name == name
        except (MemoryError, RecursionError):
            raise
        except Exception:
            return True

    def _repoint_artifact(
        self, name: str, state: _RecipeWatchState, new_path: str
    ) -> None:
        """Follow an edited ``output.path`` to the file it now names.

        Everything the watcher remembers about this recipe's artifact -- the
        change marker, the payload digest, the ``.sha256`` sidecar contents,
        the load backoff and the repeat-suppression signatures -- describes the
        *previous* file and says nothing at all about the new one, so all of it
        is dropped here rather than carried across.  Leaving ``last_sha256``
        behind in particular would let a new path holding byte-identical
        content take the "unchanged bytes" short-circuit in ``_load_recipe``
        and never rebuild the entry, so the served entry would keep naming the
        old path.

        The model currently in the registry is deliberately left serving.  When
        the new path does not exist yet -- the ordinary case, an operator who
        edited the recipe and has not retrained -- the next poll records
        "artifact missing or unreadable" against the entry and
        ``/v1/health/details`` degrades, which is the same M-2 contract every
        other missing artifact gets.  The entry's own ``artifact_path`` keeps
        naming the file it was last loaded from, which is what that field
        documents; the ``recipe_output_path_changed`` line below is what ties
        the two together in a log.
        """
        logger.info(
            "recipe_output_path_changed",
            name=name,
            previous_path=str(state.artifact_path),
            path=str(new_path),
        )
        state.artifact_path = new_path
        state.last_marker = None
        state.last_sha256 = ""
        state.last_sidecar_contents = None
        state.sidecar_io_error_count = 0
        state.sidecar_unsupported = False
        state._last_stat_error_class = None
        state._last_failure_signature = None
        state.stat_error_outstanding = False
        self._clear_load_backoff(state)

    # ------------------------------------------------------------------
    # Artifact polling
    # ------------------------------------------------------------------

    def _poll_artifacts(self) -> None:
        """Check all known recipes for artifact changes (bounded at 16 concurrent)."""
        import concurrent.futures

        # Skip YAML-parse-failure stubs: their YAML never parsed, so no
        # output path is known.  An empty path is NOT a missing file —
        # ``fsspec.core.url_to_fs("")`` resolves to the process working
        # directory, whose ``info()`` succeeds, so the marker never settles
        # and every tick re-read it only to fail with ``IsADirectoryError``
        # (POSIX raises EISDIR, not ENOENT, for an empty path).  That named
        # an unrelated directory in the log and buried the real cause — the
        # parse error already recorded on the stub entry.
        names = [n for n, s in self._states.items() if s.artifact_path]
        if not names:
            return

        # Per-future timeout: never longer than the poll interval so a single
        # hung stat() (e.g. S3 TCP blackhole) cannot block the entire tick
        # beyond one watch interval.  Minimum 1s to avoid over-aggressive
        # cancellation in fast test environments (W-4).
        _per_future_timeout = max(1.0, min(self._config.watch_interval, 30.0))

        def _check(name: str) -> tuple[str, Any, str | None]:
            state = self._states[name]
            marker, error_class = _stat_marker_with_error(
                state.artifact_path, recipe_name=name
            )
            return name, marker, error_class

        futures = {self._executor.submit(_check, n): n for n in names}

        # Use concurrent.futures.wait with FIRST_COMPLETED + per-iteration
        # timeout so that a single hung stat() (e.g. S3 TCP blackhole) cannot
        # block the tick for longer than _per_future_timeout seconds.
        # as_completed() blocks until a future is done before yielding; using
        # wait(FIRST_COMPLETED, timeout=...) lets us time-cap each wait and
        # mark still-pending futures as timed-out (W-4).
        pending = set(futures.keys())
        while pending:
            # Respect stop_event before waiting for any future (W-4).
            if self._stop_event.is_set():
                for f in pending:
                    f.cancel()
                break

            done, pending = concurrent.futures.wait(
                pending,
                timeout=_per_future_timeout,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )

            # Process all futures that finished in this window.
            for fut in done:
                try:
                    name, marker, stat_error_class = fut.result()
                except Exception as exc:
                    _failed_recipe = futures[fut]
                    logger.warning(
                        "artifact_stat_error",
                        recipe_name=_failed_recipe,
                        error=str(exc),
                        exc_type=type(exc).__name__,
                    )
                    _metrics.inc_artifact_stat_failure(_failed_recipe)
                    continue

                self._process_stat_result(name, marker, stat_error_class)

            # Any futures still pending after the wait timeout have hung
            # (e.g. blocked inside fs.info() on a non-responsive object store).
            # Mark them as timed-out and remove them from the pending set so
            # the loop can exit.
            if not done and pending:
                for fut in pending:
                    _failed_recipe = futures[fut]
                    logger.warning(
                        "artifact_stat_timeout",
                        recipe_name=_failed_recipe,
                        timeout=_per_future_timeout,
                    )
                    _inc_scan_failure("stat_timeout")
                    self._record_load_failure(
                        _failed_recipe,
                        f"stat timeout after {_per_future_timeout:.0f}s",
                        reason="timeout",
                        # A timed-out stat says nothing about the bytes; the
                        # next stat that answers in time retracts it.
                        stat_class=True,
                    )
                    fut.cancel()
                pending = set()
                break

    def _process_stat_result(
        self,
        name: str,
        marker: Any,
        stat_error_class: str | None,
    ) -> None:
        """Handle a completed stat result for *name* (called from _poll_artifacts).

        Encapsulates the "missing / error / changed / unchanged" decision tree
        that was previously inline in the as_completed loop.
        """
        state = self._states.get(name)
        if state is None:
            return

        if marker is None:
            # Artifact file is missing or stat failed.  Record the
            # failure unconditionally so /health reflects the problem.
            # The stale model (if any) stays in memory and keeps serving
            # — we do NOT flip loaded=False — so hot-swap resumes when
            # the file reappears.  Only emit the log on the first
            # transition to avoid log spam on repeated missing polls.
            #
            # Distinguish a genuinely missing file from a network/IAM
            # failure (M-9): when stat_error_class is set, the error
            # message includes the class name so /health can surface
            # "stat failed: ClientError(403)" vs "artifact missing".
            #
            # OBS-1: the first occurrence of a given error class emits
            # WARNING; subsequent identical errors are demoted to DEBUG
            # to avoid flooding log aggregation during sustained outages.
            entry = self._registry.get(name)
            if stat_error_class is not None:
                error_msg = f"stat failed: {stat_error_class}"
                if state._last_stat_error_class == stat_error_class:
                    logger.debug(
                        "artifact_stat_failed_repeated",
                        recipe=name,
                        error_class=stat_error_class,
                    )
                else:
                    # First occurrence (or changed error class) — already
                    # logged at WARNING inside _stat_marker_with_error;
                    # update state so the next occurrence is demoted.
                    state._last_stat_error_class = stat_error_class
            else:
                # stat_error_class is None → file genuinely missing.
                # Reset the error-class tracker (file was accessible before).
                state._last_stat_error_class = None
                error_msg = "artifact missing or unreadable"
                if entry is not None and entry.last_load_error is None:
                    logger.warning("artifact_disappeared", name=name)
            self._registry.set_load_error(name, error_msg)
            state.stat_error_outstanding = True
            _metrics.inc_artifact_load_failure(name, reason="read")
            return

        # Successful stat — clear the error-class tracker (OBS-1).
        state._last_stat_error_class = None

        if marker == state.last_marker:
            # Fast path: the change marker is unchanged.  For a pointer-sized
            # path that includes a digest of the pointer's contents, so a
            # rewrite that did not advance the mtime has already been caught
            # above and does not reach here.  For append_sha
            # artifacts we additionally check the cheap ``.sha256``
            # sidecar pointer file so the watcher can skip the full
            # artifact stat on the *resolved* target when neither the
            # pointer file nor the sidecar have changed (P-4).
            #
            # Always record the most-recently seen marker so that on
            # object stores with unstable ETags, a successful stat that
            # compares equal is still acknowledged.  Without this, a
            # watcher that receives a transiently different ETag on one
            # poll and then returns to the original ETag on the next
            # poll would re-trigger a full reload unnecessarily.
            state.last_marker = marker
            # Retract an outstanding error the marker has just disproved.
            # ``last_marker`` only ever advances on a successful load, so
            # reaching here means the file is once again the artifact in
            # memory.  Two faults end that way and neither reaches the load
            # path that would otherwise clear the annotation:
            #
            #   * a transient stat failure (S3 throttle, NFS stale handle, PVC
            #     remount, a path briefly absent) — the stat that just
            #     succeeded is the whole of what it claimed was wrong; and
            #   * a broken artifact rolled back with an mtime-preserving copy
            #     (``cp -p``, ``rsync -t``, a snapshot restore), which puts the
            #     original marker back.
            #
            # A load failure recorded against *this* marker is excluded: the
            # sidecar path can trigger a read without the marker moving, and
            # there the same marker really does still mean the same broken
            # bytes.
            if state.stat_error_outstanding or (
                state.failed_marker is not None and state.failed_marker != marker
            ):
                self._retract_stale_error(name, state, reason="marker_restored")
            sidecar_changed = _check_sidecar_changed(state)
            if not sidecar_changed:
                return
            # Sidecar changed — fall through to full reload below.
            # If the full read subsequently fails, _load_recipe already
            # calls _record_load_failure (per-recipe) so /health reflects
            # the problem.  Do NOT call _inc_scan_failure here — that feeds
            # the watcher-global consecutive-error counter and a single
            # misbehaving recipe must not mark all others unhealthy (W-5).
            self._load_recipe(name, state, force=False, marker=marker)
            return

        if self._load_is_backing_off(name, state, marker):
            return
        self._load_recipe(name, state, force=False, marker=marker)

    # ------------------------------------------------------------------
    # Load / verify / replace
    # ------------------------------------------------------------------

    def _load_recipe(
        self,
        name: str,
        state: _RecipeWatchState,
        *,
        force: bool,
        marker: Any = None,
    ) -> None:
        """Read, verify, deserialize, and atomically replace the entry for *name*.

        *marker* is the change-marker that triggered this load (from the
        polling pre-stat).  Reusing it avoids a second stat() round-trip
        per cycle — important on object stores where stat is a network call.
        """
        artifact_path = state.artifact_path
        max_bytes = self._config.max_artifact_bytes
        # Remember which bytes this attempt is for so a failure can back off
        # against that exact marker and a replacement is still read at once.
        state.last_attempted_marker = marker

        try:
            data = _read_artifact_bytes(artifact_path, max_bytes)
        except ArtifactError as exc:
            self._log_read_failure(name, artifact_path, exc)
            self._record_load_failure(name, f"read failed: {exc}", reason="read")
            return
        except Exception as exc:
            self._log_read_failure(name, artifact_path, exc)
            self._record_load_failure(
                name, f"unexpected read error: {exc}", reason="unexpected"
            )
            return

        sha256 = _sha256_bytes(data)

        if not force and sha256 == state.last_sha256:
            if marker is not None:
                state.last_marker = marker
            self._clear_load_backoff(state)
            # These bytes hash to the artifact that is already serving, so
            # whatever the last failure was — a broken artifact that has since
            # been rolled back, a transient read error — it is over, and the
            # entry in memory is the artifact on disk.  Retract the annotation:
            # this short-circuit returns before ``_build_entry``, so the
            # successful-load path below never runs and nothing else would.
            self._retract_stale_error(name, state, reason="bytes_unchanged")
            return

        try:
            entry = self._build_entry(name, state.recipe, data, artifact_path)
        except ArtifactError as exc:
            kid_log, kid_reason = _extract_kid_safe(data)
            if kid_reason is not None:
                logger.warning(
                    "kid_extraction_failed",
                    name=name,
                    reason=kid_reason,
                    kid=kid_log,
                )
            # Classify the failure step from the error message prefix so the
            # recotem_artifact_load_failures_total counter can be partitioned
            # by reason (read/parse/hmac/header_json/deserialize/metadata).
            _err_str = str(exc)
            reason = _classify_artifact_error(_err_str)
            if reason == "deserialize":
                streak = self._post_hmac_failure_streak.get(name, 0) + 1
                self._post_hmac_failure_streak[name] = streak
                logger.error(
                    "artifact_post_hmac_deserialize_failed",
                    name=name,
                    error=_err_str,
                )
                if streak >= 3:
                    logger.error(
                        "artifact_repeated_post_hmac_failure",
                        name=name,
                        count=streak,
                    )
            else:
                # Non-deserialization ArtifactError — reset streak (different
                # failure class; the deserialization path is not involved).
                self._post_hmac_failure_streak.pop(name, None)
            _fields = {
                "name": name,
                "kid": kid_log,
                "error": _err_str,
                "reason": reason,
            }
            if self._failure_is_new(name, f"load:{reason}:{_err_str}"):
                logger.error("artifact_load_failed", **_fields)
            else:
                logger.debug("artifact_load_failed_repeated", **_fields)
            self._record_load_failure(name, _err_str, reason=reason)
            return
        except (MemoryError, RecursionError):
            # Never swallow OOM / stack-exhaustion in a long-running thread:
            # silently retrying every poll cycle drives the process to the
            # OOM killer with no observable symptom.  Re-raise so the
            # outer poll loop's exception handler logs and counts it.
            raise
        except Exception as exc:
            logger.exception(
                "artifact_load_unexpected_error",
                name=name,
                exc_type=type(exc).__name__,
                error=str(exc),
            )
            # Reset the deserialize-streak — an unrelated exception must not
            # continue accumulating a streak that was tracking a different
            # failure class (M9).
            self._post_hmac_failure_streak.pop(name, None)
            self._record_load_failure(
                name, f"{type(exc).__name__}: {exc}", reason="unexpected"
            )
            return

        new_marker = (
            marker
            if marker is not None
            else _stat_marker(artifact_path, recipe_name=name)
        )
        # Use replace_with_marker to atomically insert the new entry AND set
        # its _loaded_marker in a single lock acquisition.  A two-step
        # replace() + update_loaded_marker() would allow readers iterating
        # list() between the two ops to see a fresh recommender with a stale
        # _loaded_marker (TOCTOU window).
        self._registry.replace_with_marker(name, entry, (new_marker, sha256))
        state.last_sha256 = sha256
        state.last_marker = new_marker
        self._clear_load_backoff(state)
        # The fresh entry carries last_load_error=None, so any outstanding
        # stat-side annotation is gone with it.
        state.stat_error_outstanding = False
        # Reset post-HMAC deserialization failure streak on successful load.
        self._post_hmac_failure_streak.pop(name, None)
        # Clear the repeat-suppression signature so the next failure — even an
        # identical one — is logged at ERROR again rather than swallowed.
        state._last_failure_signature = None
        _metrics.set_model_loaded(name, True)
        _metrics.record_swap(name, ok=True)
        _metrics.set_active_recipes(self._registry.loaded_count())
        logger.info(
            "artifact_hot_swapped",
            name=name,
            kid=_format_kid_for_log(entry.kid),
            trained_at=escape_control_chars(str(entry.trained_at)),
        )

    def _build_entry(
        self,
        name: str,
        recipe: Any,
        data: bytes,
        artifact_path: str,
    ) -> ModelEntry:
        """Parse, verify, deserialize data and return a fresh ModelEntry.

        *recipe* is the recipe as it is on disk: it decides ``item_metadata``
        and everything else that reaches the entry, and it is the body compared
        against the artifact's ``recipe_hash`` for the drift warning.  Both
        callers pass a freshly-parsed body -- ``app.py`` because it has just
        read the directory, the watcher because ``_scan_recipes_dir`` refreshes
        ``state.recipe`` on every re-parse -- so a hot-swap and a restart build
        the same entry from the same bytes.
        """
        from recotem.artifact.format import parse_header_from_bytes
        from recotem.artifact.signing import unpickle_payload, verify_hmac

        # Use the payload-specific cap for parse_header_from_bytes so
        # serve-side deserialization is bounded by max_payload_bytes (not
        # max_artifact_bytes). This separates the outer container size cap from
        # the deserialization cap.
        max_payload_bytes = self._config.max_payload_bytes
        hdr = parse_header_from_bytes(data, max_payload_bytes)

        payload_bytes = data[hdr.payload_offset :]

        if self._key_ring is not None:
            kid_bytes = hdr.kid.encode("utf-8")
            header_json_bytes = hdr.header_data
            verify_hmac(
                self._key_ring,
                hdr.kid,
                kid_bytes,
                header_json_bytes,
                payload_bytes,
                hdr.hmac_digest,
            )
        else:
            logger.warning(
                "artifact_hmac_skipped_dev_allow_unsigned",
                name=name,
                kid=_format_kid_for_log(hdr.kid),
            )

        # Decode header JSON BEFORE deserializing the payload so a corrupt
        # header surfaces as a clear header-decode error rather than as a
        # downstream "ran out of input" on an empty/truncated payload.
        try:
            header_dict: dict[str, Any] = json.loads(hdr.header_data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ArtifactError(f"header JSON decode failed: {exc}") from exc

        # Bind the artifact to the recipe it is being loaded for before any
        # other gate: an artifact trained for a different recipe is wrong no
        # matter what the rest of the header says, and the check needs only
        # the dict already in hand — no payload, no version lookup.
        check_artifact_recipe_name(header_dict, name=name)
        # Mirrored from the startup path deliberately: an artifact that
        # arrives by hot-swap after a recipe edit is the same staleness,
        # and a check wired into only one of the two load paths is the
        # divergence #270 had to correct.
        check_artifact_recipe_hash(header_dict, recipe=recipe, name=name)

        # Preflight the irspack version before deserializing: a skewed artifact
        # fails inside the C++ __setstate__ with an error that names neither
        # the recipe nor the remedy.
        check_artifact_irspack_version(header_dict, name=name)

        # Preflight the feature-encoder state version for the same reason: an
        # unknown shape would otherwise be silently mis-encoded rather than
        # refused, and the failure would surface as wrong recommendations,
        # not an exception.
        check_artifact_feature_version(header_dict, name=name)

        recommender = unpickle_payload(payload_bytes)

        # Reconcile the header's feature descriptor with the state the payload
        # actually carries -- only possible once the payload is decoded, so it
        # cannot fold into the header-only gate above.
        check_artifact_feature_state(header_dict, recommender, name=name)

        metadata_df = None
        metadata_index = None
        if recipe.item_metadata is not None:
            try:
                metadata_df = _load_metadata(recipe, name)
                from recotem.metadata.loader import build_metadata_index

                deny_set: frozenset[str] = frozenset(
                    s.lower() for s in (self._config.metadata_field_deny or [])
                )
                _recipe_name = name

                def _on_row_error() -> None:
                    _metrics.inc_metadata_index_build_error(_recipe_name)

                metadata_index = build_metadata_index(
                    metadata_df, deny_set, on_row_error=_on_row_error
                )
            except (MemoryError, RecursionError):
                raise
            except ArtifactError as exc:
                raise ArtifactError(f"metadata load failed: {exc}") from exc
            except Exception as exc:
                raise ArtifactError(f"metadata load failed: {exc}") from exc

        return ModelEntry(
            name=name,
            recommender=recommender,
            header=header_dict,
            kid=hdr.kid,
            metadata_df=metadata_df,
            metadata_index=metadata_index,
            last_load_error=None,
            artifact_path=artifact_path,
            loaded_at_unix=_time.time(),
            config_digest=normalize_config_digest(header_dict.get("config_digest"))
            or "",
            algorithms=extract_algorithms(header_dict),
            on_unknown_user=recipe.on_unknown_user,
        )

    def _log_read_failure(self, name: str, artifact_path: str, exc: Exception) -> None:
        """Emit ``artifact_read_failed``; demote an unchanged repeat to DEBUG."""
        _fields = {
            "name": name,
            "path": str(artifact_path),
            "error": str(exc),
            "exc_type": type(exc).__name__,
        }
        if self._failure_is_new(name, f"read:{type(exc).__name__}:{exc}"):
            logger.error("artifact_read_failed", **_fields)
        else:
            logger.debug("artifact_read_failed_repeated", **_fields)

    def _failure_is_new(self, name: str, signature: str) -> bool:
        """Return True when *signature* differs from the last failure for *name*.

        A failure that persists is retried on every tick — a failed load never
        advances ``last_marker`` — so the same line would otherwise be emitted
        at ERROR roughly 17k times a day at the default 5s interval.  The
        condition is already visible in ``/v1/health/details``, so log it once
        on transition and stay quiet until something changes.  A genuinely
        different failure has a different signature and logs immediately.
        Same treatment OBS-1 gives repeated ``artifact_stat_failed``.
        """
        state = self._states.get(name)
        if state is None:
            return True
        if state._last_failure_signature == signature:
            return False
        state._last_failure_signature = signature
        return True

    def _retract_stale_error(
        self, name: str, state: _RecipeWatchState, *, reason: str
    ) -> None:
        """Clear a ``last_load_error`` the watcher has since proved obsolete.

        ``last_load_error`` used to be written by every failure path and
        cleared by exactly one: a *successful* load, which replaces the whole
        entry.  Both of the watcher's "nothing to do" fast paths return before
        that, so a recipe whose fault had passed kept reporting the fault:

        * a transient stat failure, then a successful stat on the same marker —
          the poll never reaches the load path at all; and
        * a broken artifact rolled back to the bytes already in memory — the
          load path is reached but short-circuits on the sha256 comparison.

        In both cases ``/v1/health/details`` answered 503 ``degraded`` for the
        life of the process while ``/v1/recipes/{name}:recommend`` served
        normally, and the only remedies were writing a *different* artifact or
        restarting.

        Two outstanding errors are deliberately left alone.  ``yaml_rescan_error``
        marks a recipe whose YAML stopped parsing: nothing about the artifact
        speaks to that, and only a successful reparse may retract it (the same
        asymmetry that flag already documents in the other direction).  The
        ``_mark_all_unhealthy`` sentinel has its own recovery path
        (``_clear_watcher_unhealthy_errors``) keyed to the poll-loop error
        streak, so retracting it here would race that bookkeeping.
        """
        if state.yaml_rescan_error:
            return
        entry = self._registry.get(name)
        if entry is None or entry.last_load_error is None:
            return
        if entry.last_load_error == self._WATCHER_UNHEALTHY_SENTINEL:
            return
        previous = entry.last_load_error
        self._registry.set_load_error(name, None)
        state.stat_error_outstanding = False
        # Disarm, so a retraction fires once per fault rather than on every
        # tick for as long as the marker stays put.  Without this the fast
        # path's ``failed_marker != marker`` test keeps holding, and an error
        # some other path re-writes each tick -- a recipes-dir scan failure,
        # say -- would be cleared each tick too, flapping /v1/health/details
        # instead of reporting it.  The backoff this drops is moot here: the
        # marker that failed is no longer the one on disk.
        self._clear_load_backoff(state)
        # Let the next failure log at ERROR again even if it is identical.
        state._last_failure_signature = None
        logger.info(
            "artifact_load_error_cleared",
            name=name,
            reason=reason,
            previous_error=previous[:200],
        )

    def _mark_error(self, name: str, error: str) -> None:
        """Mark last_load_error on the existing registry entry (if any).

        Goes through ``ModelRegistry.set_load_error`` so the mutation is
        serialised under the registry's lock — readers calling
        ``health_snapshot()`` see a consistent (loaded, error) pair.

        ``set_load_error`` returns False when no entry is registered under
        *name*.  This should be unreachable in normal operation because the
        watcher inserts a stub entry before any load attempt, but log it as
        a warning and increment a counter when it does happen so we can
        detect ordering bugs in future refactors (W1).
        """
        ok = self._registry.set_load_error(name, error)
        if not ok:
            logger.warning(
                "set_load_error_no_entry",
                name=name,
                error=error,
            )
            _metrics.inc_watcher_state_divergence()

    def _load_is_backing_off(self, name: str, state: Any, marker: Any) -> bool:
        """Return True when *marker* is the one that just failed and is cooling.

        A failed load does not advance ``last_marker`` — deliberately, so a
        transient fault heals without operator action.  The cost is that the
        next tick re-reads the artifact in full, and for a fault that is *not*
        transient (a kid that is not in the key ring, an irspack version skew,
        a truncated object) that repeats for as long as the artifact stays
        broken.  ``https://recotem.org/2.2/docs/operations.html`` describes exactly that steady state as
        survivable — "a skewed artifact sits harmless in a running fleet" — so
        it can persist for days, at one full object-store GET per tick.

        Backing off only while the bytes are *identical* keeps both properties:
        a replaced artifact has a different marker and is read at once, and a
        genuinely transient fault still retries, just on a widening interval
        rather than every tick.
        """
        if marker is None or marker != state.failed_marker:
            return False
        if _time.monotonic() >= state.retry_not_before:
            return False
        logger.debug(
            "artifact_load_retry_backoff",
            recipe=name,
            consecutive_failures=state.consecutive_load_failures,
            seconds_remaining=round(state.retry_not_before - _time.monotonic(), 1),
        )
        return True

    def _arm_load_backoff(self, name: str) -> None:
        """Widen the retry interval after a load failed on the current bytes.

        Reached from ``_record_load_failure``, which runs inside the poll
        loop's per-recipe path.  The backoff is an optimisation over an
        already-correct retry, so arming it is best-effort: an exception
        escaping here would reach the loop's global handler and count against
        the consecutive-error budget that marks *every* recipe unhealthy
        (W-5), turning one broken artifact into a fleet-wide outage to save
        some bandwidth.  If anything about the state or the interval is not
        what this expects, leave the backoff unarmed — the watcher then simply
        retries on the next tick exactly as it did before.
        """
        state = self._states.get(name)
        if state is None:
            return
        try:
            state.failed_marker = state.last_attempted_marker
            failures = int(state.consecutive_load_failures) + 1
            state.consecutive_load_failures = failures
            interval = float(self._config.watch_interval)
            delay = min(
                interval * (2 ** (failures - 1)),
                _MAX_LOAD_RETRY_BACKOFF_SECONDS,
            )
            state.retry_not_before = _time.monotonic() + delay
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            logger.debug(
                "artifact_load_backoff_not_armed",
                recipe=name,
                error_class=type(exc).__name__,
            )

    def _clear_load_backoff(self, state: Any) -> None:
        """Forget the backoff after a successful load."""
        state.failed_marker = None
        state.consecutive_load_failures = 0
        state.retry_not_before = 0.0

    def _record_load_failure(
        self,
        name: str,
        error: str,
        reason: str = "unexpected",
        *,
        stat_class: bool = False,
    ) -> None:
        """Mark the entry's load error and increment the failure metrics.

        *reason* labels the failure step for ``recotem_artifact_load_failures_total``.

        *stat_class* says the failure came from the stat side rather than from
        the bytes, so a later successful stat on an unchanged marker may
        retract it — see ``_RecipeWatchState.stat_error_outstanding``.
        """
        state = self._states.get(name)
        if state is not None:
            state.stat_error_outstanding = stat_class
        self._mark_error(name, error)
        _metrics.inc_artifact_load_failure(name, reason=reason)
        _metrics.record_swap(name, ok=False)
        self._arm_load_backoff(name)


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

# _format_kid_for_log is imported from recotem._log_safe at the top of this
# module (OBS-3) so that both artifact/signing.py and serving/watcher.py use
# the same sanitisation logic without either sub-package importing the other.
# The _KID_LOG_MAX_LEN constant is kept here as a local alias for any tests
# or internal code that reference it directly.
_KID_LOG_MAX_LEN: int = 64


def _classify_artifact_error(err_msg: str) -> str:
    """Map an ``ArtifactError`` message to the load-failure reason label.

    The reason label is used as a Prometheus metric label on
    ``recotem_artifact_load_failures_total`` so operators can distinguish
    bad-signature, corrupt-payload, missing-metadata, and similar failure
    modes for alerting (e.g. an HMAC spike is a security signal; a metadata
    spike is a data-pipeline signal). Classification is deliberately
    message-prefix based to match the stable wording chosen at each
    ArtifactError raise site in ``artifact/format.py`` and
    ``artifact/signing.py``.
    """
    lower = err_msg.lower()
    # First because it is the cheapest gate and the most specific condition:
    # the artifact says outright which recipe it belongs to, so no other
    # branch can legitimately claim this message.
    if lower.startswith(RECIPE_NAME_MSG_PREFIX.lower()):
        return "recipe_name"
    # Must precede the "parse" branch below: the skew message contains the
    # word "version", which that branch's catch-all would otherwise claim.
    # `.lower()` on the prefix so a future capitalisation of SKEW_MSG_PREFIX
    # cannot silently drop the message through to that catch-all.
    if lower.startswith(SKEW_MSG_PREFIX.lower()):
        return "version_skew"
    # Same reasoning as the skew branch immediately above: the feature-version
    # gate's message also contains "version", so it must be classified before
    # the catch-all below or it silently collapses into "parse".
    if lower.startswith(FEATURE_VERSION_MSG_PREFIX.lower()):
        return "feature_version"
    # Same ordering constraint again: a header/payload disagreement about the
    # encoder state's version also puts "version" in the message.
    if lower.startswith(FEATURE_STATE_MSG_PREFIX.lower()):
        return "feature_state"
    if lower.startswith("deserialization failed:"):
        return "deserialize"
    if lower.startswith("metadata load failed:"):
        return "metadata"
    if lower.startswith("header json"):
        return "header_json"
    # Must precede the "parse" branch below, whose `"version" in lower`
    # catch-all would otherwise claim a message naming a `.recotem` path that
    # happens to contain "version".  Every size-cap refusal -- the payload cap
    # in `artifact/format.py` and the artifact cap at all four of its raise
    # sites -- carries this marker; "exceeds maximum" (header_len) deliberately
    # does not, so it stays `parse`.
    if SIZE_CAP_MSG_MARKER in lower:
        return "size_cap"
    if "hmac verification failed" in lower or "unknown kid" in lower:
        return "hmac"
    if (
        "artifact too short" in lower
        or "magic" in lower
        or "reserved bytes" in lower
        or "kid is not valid" in lower
        or "header json is not valid" in lower
        or "header_len" in lower
        or "version" in lower
    ):
        return "parse"
    logger.warning(
        "artifact_error_unclassified",
        message=err_msg[:200],
    )
    return "unexpected"


def _extract_kid_safe(data: bytes) -> tuple[str, str | None]:
    """Best-effort extraction of kid from raw artifact bytes.

    Returns ``(kid_log_str, failure_reason)`` where:

    - On success: ``(sanitised_kid, None)`` — *sanitised_kid* is already
      processed through ``_format_kid_for_log`` (length-capped, non-printables
      hex-escaped).
    - On structural failure: ``("<extract_failed>", reason)`` — the sentinel
      is a fixed string that makes it impossible to collide with a valid UTF-8
      kid; any ``KeyRing`` lookup will reject it immediately.

    *reason* is one of ``"too_short"``, ``"kid_len_out_of_range"``,
    ``"truncated"``, or ``"decode_error"``.

    Catches only structural / encoding errors (``IndexError``,
    ``UnicodeDecodeError``, ``ValueError``) that indicate a corrupt or
    truncated artifact.  Programming bugs (``AttributeError``,
    ``ImportError``, etc.) are allowed to propagate so the caller's existing
    ``artifact_load_unexpected_error`` handler can surface them.
    """
    from recotem.artifact.format import FIXED_PREFIX_SIZE, MAX_KID_LEN

    _UNPARSEABLE_SENTINEL = "<extract_failed>"

    try:
        if len(data) < FIXED_PREFIX_SIZE:
            return _UNPARSEABLE_SENTINEL, "too_short"
        kid_len = data[FIXED_PREFIX_SIZE - 1]
        if kid_len < 1 or kid_len > MAX_KID_LEN:
            return _UNPARSEABLE_SENTINEL, "kid_len_out_of_range"
        if len(data) < FIXED_PREFIX_SIZE + kid_len:
            return _UNPARSEABLE_SENTINEL, "truncated"
        raw_kid = data[FIXED_PREFIX_SIZE : FIXED_PREFIX_SIZE + kid_len]
        return _format_kid_for_log(raw_kid), None
    except (IndexError, UnicodeDecodeError, ValueError):
        return _UNPARSEABLE_SENTINEL, "decode_error"


def _check_sidecar_changed(state: _RecipeWatchState) -> bool:
    """Return ``True`` when the ``.sha256`` sidecar pointer has changed.

    For ``versioning: append_sha`` artifacts the recipe's ``output.path`` is
    a small ASCII pointer file.  A ``.sha256`` sidecar (``<output_path>.sha256``)
    may be written alongside it by external tooling that manages artifact
    versions; the sidecar's contents summarise which sha-suffixed artifact is
    current.  When the sidecar exists and its contents are unchanged, the
    watcher can skip the full artifact stat/read entirely (P-4 pointer-only
    poll optimisation).

    Behaviour
    ---------
    - If no ``.sha256`` sidecar exists next to the artifact path, returns
      ``False`` (caller falls back to full-stat comparison).
    - If the sidecar exists and its contents are identical to
      ``state.last_sidecar_contents``, returns ``False`` (skip full read).
    - If the sidecar exists and its contents differ (or have not yet been
      read), updates ``state.last_sidecar_contents`` and returns ``True``
      (proceed with full reload).
    - On any I/O error reading the sidecar, returns ``False`` (conservative:
      let the full-stat path decide).

    Parameters
    ----------
    state:
        The per-recipe watcher state.  ``last_sidecar_contents`` is updated
        in-place when the sidecar changes.

    Returns
    -------
    bool
        ``True`` if the sidecar changed and a full reload should be triggered.
        ``False`` if unchanged or absent (let the outer marker comparison decide).
    """
    artifact_path = state.artifact_path

    # Short-circuit: a previous poll already determined that the sidecar is
    # unusable for this path.  The flag is cleared in ``_scan_recipes_dir``
    # when the recipe YAML is re-parsed (C4) -- that is the watcher's own
    # record of "the configuration changed", and it is where the sidecar path
    # itself can move, since the path is derived from ``output.path``.
    if state.sidecar_unsupported:
        return False

    # Only meaningful for local-FS paths where we can form a sibling sidecar.
    # For remote URIs (s3://, gs://) this is a no-op; the marker comparison
    # (ETag / mtime) is already cheap enough.
    try:
        sidecar_path = Path(artifact_path + ".sha256")
    except TypeError as exc:
        logger.warning(
            "sidecar_path_type_error",
            path=str(artifact_path),
            exc_type=type(exc).__name__,
        )
        state.sidecar_unsupported = True
        return False

    try:
        sidecar_present = sidecar_path.exists()
    except OSError as exc:
        # ``Path.exists()`` answers False only for pathlib's ignorable errnos
        # (ENOENT / ENOTDIR / EBADF / ELOOP) and *re-raises* every other one,
        # so a stale NFS handle or a PVC remount on the artifacts volume makes
        # this line raise rather than answer.  The escape is not scoped to this
        # recipe: the caller is inside ``_poll_artifacts``, so the whole tick is
        # abandoned, ``_consecutive_errors`` climbs on every tick, and at
        # ``_unhealthy_threshold`` ``_mark_all_unhealthy`` marks *every* recipe
        # "watcher unhealthy" — over a sidecar that says nothing about any of
        # them.  An unanswerable question is not a "sidecar changed" answer;
        # decline it, which is what this function already documents for every
        # other sidecar I/O error and what the sibling ``exists()`` in
        # ``build_initial_states`` already does.
        logger.warning(
            "sidecar_stat_failed",
            path=str(artifact_path),
            exc_type=type(exc).__name__,
        )
        return False

    if not sidecar_present:
        state.sidecar_io_error_count = 0
        return False

    try:
        sidecar_contents = sidecar_path.read_text(encoding="utf-8")
        state.sidecar_io_error_count = 0
    except OSError as exc:
        # Can't read the sidecar — be conservative and let the full stat run.
        # Distinguish ENOENT (sidecar was deleted between exists() and read_text)
        # from other OS errors (permission denied, I/O error) so operators can
        # diagnose misconfigured file permissions without reading raw tracebacks.
        if exc.errno == errno.ENOENT:
            # W3: if the sidecar was present on the previous poll
            # (last_sidecar_contents is not None), emit a one-time WARNING so
            # operators can detect tooling that is removing sidecar files.
            if state.last_sidecar_contents is not None:
                logger.warning(
                    "sidecar_disappeared",
                    path=str(sidecar_path),
                )
                state.last_sidecar_contents = None
            else:
                logger.debug(
                    "sidecar_read_failed",
                    path=str(sidecar_path),
                    error_class=type(exc).__name__,
                    reason="ENOENT",
                )
            # ENOENT: sidecar deleted between exists() and read_text — treat as
            # absent (no change signal); let the full-stat path decide.
            state.sidecar_io_error_count = 0
            return False
        else:
            state.sidecar_io_error_count += 1
            logger.warning(
                "sidecar_read_failed",
                path=str(sidecar_path),
                error_class=type(exc).__name__,
                errno=exc.errno,
            )
            if state.sidecar_io_error_count >= 3:
                # After 3 consecutive non-ENOENT errors, stop triggering full
                # reloads on every tick to avoid a reload storm from a
                # persistently unreadable sidecar (m7).  The flag is cleared on
                # the next re-parse of the recipe YAML (C4, in
                # ``_scan_recipes_dir``).
                state.sidecar_unsupported = True
                state.sidecar_io_error_count = 0
                logger.warning(
                    "sidecar_io_errors_suppressed",
                    path=str(sidecar_path),
                )
                return False
            # Non-ENOENT OSError (e.g. PermissionError, I/O error): trigger a
            # reload so that if the main artifact read also fails, _record_load_failure
            # surfaces the problem in /health (I-10).
            return True

    if sidecar_contents == state.last_sidecar_contents:
        # Sidecar unchanged — the artifact itself has not changed.
        logger.debug(
            "pointer_unchanged_skip_read",
            recipe=state.recipe.name if hasattr(state.recipe, "name") else "<unknown>",
            sidecar=str(sidecar_path),
        )
        return False

    # Sidecar changed — signal to the caller that a reload is needed.
    state.last_sidecar_contents = sidecar_contents
    return True


def _load_metadata(recipe: Any, recipe_name: str) -> Any:
    """Load item metadata; raises on any failure so the caller can mark the
    model as not-loaded.

    Silent fallback to ``None`` is intentionally avoided: a recipe that
    declares ``item_metadata`` but cannot load it is misconfigured, and
    masking the failure as ``loaded=True`` with no metadata leaves
    ``/health`` blind to the problem.
    """
    from recotem.metadata.loader import load_item_metadata

    return load_item_metadata(
        recipe.item_metadata,
        recipe.item_metadata.fields,
        on_field_missing=recipe.item_metadata.on_field_missing,
    )


# ---------------------------------------------------------------------------
# Factory helper used by app.py
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Public re-exports
# ---------------------------------------------------------------------------
#
# The functions below are intentionally referenced by ``serving/app.py`` for
# the startup load path.  Expose them under public names so the module
# boundary is no longer a leading-underscore handshake — leaving them
# private was a soft contract that broke quietly when the watcher internals
# moved during refactors.  The original ``_``-prefixed names remain for
# legacy callers (existing unit tests bind to them directly).

read_artifact_bytes = _read_artifact_bytes
stat_marker = _stat_marker
sha256_bytes = _sha256_bytes
load_metadata = _load_metadata


__all__ = [
    "ArtifactWatcher",
    "build_initial_states",
    "read_artifact_bytes",
    "stat_marker",
    "sha256_bytes",
    "load_metadata",
]


def build_initial_states(
    recipes: list[Any],
    loaded_entries: dict[str, ModelEntry],
) -> dict[str, _RecipeWatchState]:
    """Build initial watcher states from entries already loaded at startup.

    Captures the current marker and sha256 so the watcher does not
    unnecessarily re-load artifacts that are already in the registry.

    Parameters
    ----------
    recipes:
        All recipes loaded from the recipes directory.
    loaded_entries:
        Mapping of recipe name to ModelEntry for recipes successfully loaded.
    """
    states: dict[str, _RecipeWatchState] = {}
    for recipe in recipes:
        artifact_path = recipe.output.path
        state = _RecipeWatchState(recipe=recipe, artifact_path=artifact_path)
        if recipe.name in loaded_entries:
            marker, stat_error = _stat_marker_with_error(
                artifact_path, recipe_name=recipe.name
            )
            if stat_error is not None:
                # A real stat failure (not just file-missing): use the sentinel
                # so that on the next poll tick ``marker != state.last_marker``
                # is guaranteed, forcing a reload attempt rather than silently
                # treating the recipe as "unchanged" (W-2).
                state.last_marker = _STAT_ERROR_SENTINEL
            else:
                state.last_marker = marker
            entry = loaded_entries[recipe.name]
            loaded_marker = entry._loaded_marker
            state.last_sha256 = loaded_marker[1] if loaded_marker[1] else ""
            # W-8: Pre-populate last_sidecar_contents so the first poll tick
            # does not treat an unchanged sidecar as "newly changed" and
            # trigger a redundant full reload.
            try:
                sidecar_path = Path(artifact_path + ".sha256")
                if sidecar_path.exists():
                    state.last_sidecar_contents = sidecar_path.read_text(
                        encoding="utf-8"
                    )
            except TypeError as exc:
                logger.warning(
                    "sidecar_path_type_error",
                    path=str(artifact_path),
                    exc_type=type(exc).__name__,
                )
            except OSError as exc:
                if not isinstance(exc, FileNotFoundError):
                    logger.warning(
                        "sidecar_read_failed",
                        path=str(artifact_path),
                        exc_type=type(exc).__name__,
                    )
        states[recipe.name] = state
    return states
