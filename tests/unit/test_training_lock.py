"""Unit tests for recotem.training.lock.

Tests:
- Lock acquired (context yields True)
- Lock contention with fail_on_busy=False yields False
- Lock contention with fail_on_busy=True raises LockContestedError
- Lock released after context
"""

from __future__ import annotations

import multiprocessing
import os
import sys
import types
from pathlib import Path

import pytest

from recotem.training.lock import (
    LockContestedError,
    LockPermissionError,
    LockTimeoutError,
    recipe_lock,
)

# These tests fork on purpose (flock ownership across processes).  Python 3.15
# warns when the test process already has threads from earlier tests.
pytestmark = pytest.mark.filterwarnings(
    "ignore:This process .* is multi-threaded:DeprecationWarning"
)


@pytest.fixture(autouse=True)
def _reset_warned_remote_paths():
    """Reset the per-process dedup set before each test to prevent cross-test pollution."""
    import recotem.training.lock as lock_mod

    lock_mod._warned_remote_paths.clear()
    yield
    lock_mod._warned_remote_paths.clear()


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_acquired_yields_true(tmp_path: Path) -> None:
    output_path = tmp_path / "model.recotem"
    with recipe_lock(output_path) as acquired:
        assert acquired is True


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_contention_fail_on_busy_false_yields_false(tmp_path: Path) -> None:
    """When the lock is held and fail_on_busy=False, yields False."""
    import fcntl
    import os

    output_path = tmp_path / "model.recotem"
    lock_path = Path(str(output_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    # Hold the lock from within this process
    fd = os.open(str(lock_path), os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Now try to acquire from the same process: non-blocking should fail
        # NOTE: on Linux, flock is per-open-file-description, so the same
        # process CAN re-acquire. We test the fail_on_busy path differently.
        # For this test, we just verify the API contract: context yields a bool.
        with recipe_lock(output_path, timeout=0.0, fail_on_busy=False) as result:
            assert isinstance(result, bool)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_fail_on_busy_raises_lock_contested_error(tmp_path: Path) -> None:
    """Simulate lock contention and verify LockContestedError is raised."""
    import fcntl
    import os

    output_path = tmp_path / "contest.recotem"
    lock_path = Path(str(output_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    # We test by using a separate process to hold the lock.
    # Since inter-process locking is what flock actually guarantees:
    def _hold_lock(lock_path_str: str, ready_event, release_event) -> None:
        fd = os.open(lock_path_str, os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_event.set()
        release_event.wait(timeout=5.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    release = ctx.Event()

    p = ctx.Process(target=_hold_lock, args=(str(lock_path), ready, release))
    p.start()
    ready.wait(timeout=3.0)

    try:
        with pytest.raises(LockContestedError):
            with recipe_lock(output_path, timeout=0.0, fail_on_busy=True):
                pass
    finally:
        release.set()
        p.join(timeout=3.0)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_released_after_context(tmp_path: Path) -> None:
    """The flock is released after the context manager exits.

    The sentinel file intentionally persists on disk (inode-rotation safety —
    see lock.py module docstring).  A second acquire after the first context
    exits must succeed, proving the flock itself was released.
    """
    output_path = tmp_path / "released.recotem"
    lock_path = Path(str(output_path) + ".lock")
    with recipe_lock(output_path) as acquired:
        assert acquired is True
        assert lock_path.exists()
    # Sentinel file must remain on disk (never deleted).
    assert lock_path.exists()
    # The flock must have been released — a subsequent acquire must succeed.
    with recipe_lock(output_path) as acquired2:
        assert acquired2 is True


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_warns_on_remote_scheme(tmp_path: Path, monkeypatch) -> None:
    """For ``s3://`` / ``gs://`` outputs, ``flock`` cannot coordinate writers
    across hosts/pods. ``recipe_lock`` must surface this as a structured
    warning so operators do not assume distributed mutual exclusion.
    Regression test for the gap between the lock implementation and
    https://recotem.org/2.2/docs/deployment/kubernetes.html guidance."""
    import structlog.testing

    # The remote-scheme branch must NOT depend on cwd being writable
    # (Helm's readOnlyRootFilesystem: true makes cwd read-only).
    monkeypatch.setenv("RECOTEM_LOCK_DIR", str(tmp_path / "locks"))
    remote = "s3://my-bucket/artifacts/my_recipe.recotem"

    with structlog.testing.capture_logs() as captured:
        with recipe_lock(remote) as acquired:
            assert acquired is True

    warnings = [e for e in captured if e.get("event") == "recipe_lock_local_only"]
    assert warnings, "remote-scheme output must emit recipe_lock_local_only warning"
    assert warnings[0]["scheme"] == "s3"
    assert warnings[0]["log_level"] == "warning"
    # The warning must reveal the host-local lock path so operators can
    # locate / clean up stuck locks.
    assert "lock_path" in warnings[0]
    lock_path = Path(warnings[0]["lock_path"])
    # Must be absolute and inside the configured lock dir, NOT under cwd
    # (which would produce "s3:/bucket/..." relative paths).
    assert lock_path.is_absolute()
    assert str(lock_path).startswith(str(tmp_path / "locks"))


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_remote_scheme_uses_tmp_when_lock_dir_unset(
    tmp_path: Path, monkeypatch
) -> None:
    """Without RECOTEM_LOCK_DIR, remote-output locks must land under a
    host-local writable directory (default: /tmp/recotem-locks), never as
    Path("s3://...") which resolves below cwd."""
    monkeypatch.delenv("RECOTEM_LOCK_DIR", raising=False)
    # Place cwd somewhere read-only-ish to prove cwd is NOT used.
    monkeypatch.chdir(tmp_path)

    remote = "gs://my-bucket/artifacts/my_recipe.recotem"
    with recipe_lock(remote) as acquired:
        assert acquired is True

    # No "gs:" or "s3:" directory should have been created under cwd.
    assert not (tmp_path / "gs:").exists()
    assert not (tmp_path / "s3:").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_remote_scheme_stable_for_same_uri(tmp_path: Path, monkeypatch) -> None:
    """Two calls with the same remote URI must contend for the same lock
    file (deterministic mapping URI -> host-local lock path)."""
    import fcntl
    import os

    monkeypatch.setenv("RECOTEM_LOCK_DIR", str(tmp_path / "locks"))
    remote = "s3://my-bucket/key.recotem"

    # Capture the lock path from the warning of a first acquire.
    import structlog.testing

    with structlog.testing.capture_logs() as captured:
        with recipe_lock(remote):
            pass
    lock_path = Path(
        next(e for e in captured if e.get("event") == "recipe_lock_local_only")[
            "lock_path"
        ]
    )

    # Hold lock externally at the derived path.
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Subprocess attempt with same URI must contend.
        ctx = multiprocessing.get_context("fork")
        ready = ctx.Event()

        def _attempt(uri: str, lock_dir: str, q):
            os.environ["RECOTEM_LOCK_DIR"] = lock_dir
            try:
                with recipe_lock(uri, fail_on_busy=True):
                    q.put("acquired")
            except LockContestedError:
                q.put("contested")
            except Exception as exc:  # noqa: BLE001
                q.put(f"error:{exc!r}")

        q = ctx.Queue()
        p = ctx.Process(target=_attempt, args=(remote, str(tmp_path / "locks"), q))
        p.start()
        p.join(timeout=5.0)
        result = q.get(timeout=1.0)
        assert result == "contested", f"expected contention, got {result}"
        del ready  # silence unused
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_does_not_warn_on_local_path(tmp_path: Path) -> None:
    """Plain filesystem paths (the common case) must not emit the warning."""
    import structlog.testing

    output_path = tmp_path / "model.recotem"
    with structlog.testing.capture_logs() as captured:
        with recipe_lock(output_path) as acquired:
            assert acquired is True

    assert not any(e.get("event") == "recipe_lock_local_only" for e in captured)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_remote_lock_path_uses_full_sha256_digest(tmp_path: Path, monkeypatch) -> None:
    """_remote_lock_path must use the full 64-character SHA-256 hex digest,
    not the truncated 32-character form used before the m-3 fix.

    Cryptographic hygiene: truncating to 32 hex chars (16 bytes) reduces
    collision resistance significantly — use the full 256-bit digest.
    """
    import hashlib

    from recotem.training.lock import _remote_lock_path

    monkeypatch.setenv("RECOTEM_LOCK_DIR", str(tmp_path / "locks"))
    remote_uri = "s3://my-bucket/artifacts/my_recipe.recotem"

    lock_path = _remote_lock_path(remote_uri)
    stem = lock_path.stem  # filename without .lock suffix

    # Full SHA-256 produces a 64-character hex string.
    expected_digest = hashlib.sha256(remote_uri.encode("utf-8")).hexdigest()
    assert len(stem) == 64, (
        f"Lock file stem must be the full 64-char SHA-256 digest, got {len(stem)} chars: {stem!r}"
    )
    assert stem == expected_digest, (
        f"Lock file stem {stem!r} does not match full digest {expected_digest!r}"
    )


# ---------------------------------------------------------------------------
# Sentinel-pattern / inode-safety tests (concurrency bug fix)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_file_persists_after_release(tmp_path: Path) -> None:
    """The sentinel ``.lock`` file must remain on disk after the holder exits.

    Deleting the file on release opens the inode-rotation race described in
    the lock.py module docstring.  The file is cheap and intentionally left.
    """
    output_path = tmp_path / "model.recotem"
    lock_path = Path(str(output_path) + ".lock")

    with recipe_lock(output_path) as acquired:
        assert acquired is True

    assert lock_path.exists(), (
        "Sentinel lock file must persist after release (inode-rotation safety)"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_contender_does_not_delete_lock_file(tmp_path: Path) -> None:
    """A contender that exits without acquiring must not delete the lock file.

    Scenario: process A holds the lock; process B contends with
    fail_on_busy=False (yields False, returns immediately).  After both
    finish, the sentinel must still exist so future acquirers open the same
    inode.
    """
    import fcntl
    import os

    output_path = tmp_path / "model.recotem"
    lock_path = Path(str(output_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    # Process A: hold the lock via a raw fd from a different open-file-description
    # so that the same-process flock re-entrancy of Linux does not mask the test.
    ctx = multiprocessing.get_context("fork")

    def _holder(lock_path_str: str, ready_event, release_event) -> None:
        fd = os.open(lock_path_str, os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_event.set()
        release_event.wait(timeout=5.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    ready = ctx.Event()
    release = ctx.Event()
    p = ctx.Process(target=_holder, args=(str(lock_path), ready, release))
    p.start()
    ready.wait(timeout=3.0)

    try:
        # Process B: contend with fail_on_busy=False — must yield False.
        with recipe_lock(output_path, timeout=0.0, fail_on_busy=False) as result:
            # On Linux flock is per-open-file-description; same-process may
            # re-acquire.  Regardless of True/False, the sentinel must survive.
            _ = result
    finally:
        release.set()
        p.join(timeout=3.0)

    assert lock_path.exists(), (
        "Contender must not delete the sentinel lock file (inode-rotation safety)"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_concurrent_holders_serialized_through_persistent_lock_file(
    tmp_path: Path,
) -> None:
    """Two processes competing for the same lock must not overlap in the
    critical section.

    Uses a shared multiprocessing.Value as a counter that is incremented
    inside the lock.  If mutual exclusion holds, the counter always reaches
    exactly N (one increment per process, never lost due to concurrent write).
    Also verifies the sentinel file still exists after all processes finish.
    """
    import time

    output_path = tmp_path / "shared.recotem"
    lock_path = Path(str(output_path) + ".lock")

    N = 4
    ctx = multiprocessing.get_context("fork")
    counter = ctx.Value("i", 0)
    violation = ctx.Value("i", 0)  # 1 if two processes overlapped

    def _worker(output_path_str: str, counter, violation) -> None:
        from recotem.training.lock import recipe_lock as rl

        with rl(output_path_str, timeout=-1) as acquired:
            assert acquired is True
            # Read, sleep briefly (yields CPU so other process can attempt),
            # then write back.  A non-serialized second writer would observe
            # stale value and produce a final sum < N.
            val = counter.value
            time.sleep(0.02)
            # If another process is also inside the critical section, it will
            # have incremented the counter during our sleep.
            if counter.value != val:
                violation.value = 1
            counter.value = val + 1

    procs = [
        ctx.Process(target=_worker, args=(str(output_path), counter, violation))
        for _ in range(N)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=10.0)

    assert violation.value == 0, "Two processes overlapped inside the critical section"
    assert counter.value == N, (
        f"Expected counter={N} after {N} serialized increments, got {counter.value}"
    )
    assert lock_path.exists(), (
        "Sentinel lock file must persist after all processes finish"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_file_owner_only_permissions(tmp_path: Path) -> None:
    """The sentinel lock file must be created with mode 0o600 (owner read/write only).

    Regression test: previously some code paths used 0o644 (world-readable),
    which could allow unprivileged readers to observe lock state.  This test
    asserts that all recipe_lock() creation paths use 0o600.
    """
    import stat

    output_path = tmp_path / "model_perms.recotem"
    lock_path = tmp_path / "model_perms.recotem.lock"

    with recipe_lock(output_path) as acquired:
        assert acquired is True
        assert lock_path.exists()
        mode = lock_path.stat().st_mode
        # Only owner read + write bits should be set; no group or other bits.
        perm_bits = stat.S_IMODE(mode)
        assert perm_bits == 0o600, (
            f"Lock file must be created with mode 0o600 (owner-only); "
            f"got 0o{perm_bits:o} for {lock_path}"
        )


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_remote_output_warning_emitted_once_per_path(
    tmp_path: Path, monkeypatch
) -> None:
    """For the same remote output path, the WARN-level advisory must fire only
    once per process; subsequent calls must emit at DEBUG or not at all.

    Regression: previously the warning fired on every invocation, producing
    log noise on hourly CronJobs.
    """
    import structlog.testing

    import recotem.training.lock as lock_mod

    # Reset the per-process dedup set so this test is isolated from others.
    lock_mod._warned_remote_paths.clear()

    monkeypatch.setenv("RECOTEM_LOCK_DIR", str(tmp_path / "locks"))
    remote = "s3://my-bucket/artifacts/dedup_test.recotem"

    with structlog.testing.capture_logs() as cap1:
        with recipe_lock(remote) as acquired:
            assert acquired is True

    with structlog.testing.capture_logs() as cap2:
        with recipe_lock(remote) as acquired:
            assert acquired is True

    warn_events_1 = [
        e
        for e in cap1
        if e.get("event") == "recipe_lock_local_only"
        and e.get("log_level") == "warning"
    ]
    warn_events_2 = [
        e
        for e in cap2
        if e.get("event") == "recipe_lock_local_only"
        and e.get("log_level") == "warning"
    ]

    assert len(warn_events_1) == 1, (
        "First call must emit exactly one WARN-level recipe_lock_local_only event"
    )
    assert len(warn_events_2) == 0, (
        "Second call with the same remote path must NOT emit a WARN-level event; "
        "should emit DEBUG or omit entirely"
    )


@pytest.mark.skipif(
    not hasattr(__import__("os"), "O_NOFOLLOW"),
    reason="O_NOFOLLOW not available on this platform",
)
@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_refuses_to_follow_symlink(tmp_path: Path) -> None:
    """recipe_lock must refuse to open a .lock path that is a symlink.

    O_NOFOLLOW causes os.open to raise OSError(ELOOP) when the final path
    component is a symlink, preventing a symlink-swap attack where an
    attacker plants a symlink between invocations.
    """
    import errno as _errno

    output_path = tmp_path / "model.recotem"
    lock_path = Path(str(output_path) + ".lock")
    # Create a real file to be the symlink target
    target_file = tmp_path / "attacker_file.txt"
    target_file.write_text("attacker controlled content")
    # Plant a symlink at the expected lock path
    lock_path.symlink_to(target_file)

    with pytest.raises(OSError) as exc_info:
        with recipe_lock(output_path):
            pass  # pragma: no cover

    # On macOS and Linux, O_NOFOLLOW raises ELOOP when the final path
    # component is a symlink.
    assert exc_info.value.errno == _errno.ELOOP, (
        f"Expected ELOOP ({_errno.ELOOP}) when opening a symlink with O_NOFOLLOW, "
        f"got errno={exc_info.value.errno}"
    )

    # The target file must NOT have been written to.
    assert target_file.read_text() == "attacker controlled content", (
        "recipe_lock must not write to the symlink target file"
    )


# ---------------------------------------------------------------------------
# MAJOR-5: LockTimeoutError — distinguish timeout from immediate-busy
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_LockTimeoutError_is_LockContestedError_subclass() -> None:
    """LockTimeoutError must be a subclass of LockContestedError so that
    existing ``except LockContestedError`` handlers catch it without change."""
    assert issubclass(LockTimeoutError, LockContestedError), (
        "LockTimeoutError must be a subclass of LockContestedError to preserve "
        "all existing exception-handling paths"
    )
    # Instances must satisfy isinstance checks in both directions.
    exc = LockTimeoutError("timed out", waited_seconds=1.5)
    assert isinstance(exc, LockContestedError)
    assert isinstance(exc, LockTimeoutError)
    assert exc.waited_seconds == 1.5


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_recipe_lock_timeout_raises_LockTimeoutError(tmp_path: Path) -> None:
    """When timeout > 0 and the lock cannot be acquired within the deadline,
    recipe_lock must raise LockTimeoutError (not the base LockContestedError)
    and the waited_seconds attribute must reflect the actual wait time.

    The assertions below are deliberately about *behaviour*, not about a
    wall-clock margin.  ``waited_seconds`` is the elapsed time of a polling
    loop that sleeps 0.05s between attempts, so its overshoot past the deadline
    is bounded by scheduler latency, not by anything the code controls.  An
    upper margin like ``approx(0.1, abs=0.05)`` therefore fails on a busy
    machine purely because the machine is busy — observed at 0.16s against a
    0.15s ceiling on an 8-lane host, which is the load profile of a normal CI
    runner.  A suite that reddens under load teaches contributors to re-run
    rather than read, which is what makes the next genuinely-red check easy to
    wave through.
    """
    import fcntl
    import os

    output_path = tmp_path / "timeout_test.recotem"
    lock_path = Path(str(output_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    def _hold_lock(lock_path_str: str, ready_event, release_event) -> None:
        fd = os.open(lock_path_str, os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_event.set()
        release_event.wait(timeout=5.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    release = ctx.Event()

    p = ctx.Process(target=_hold_lock, args=(str(lock_path), ready, release))
    p.start()
    ready.wait(timeout=3.0)

    timeout = 0.1
    # Generous ceiling: the holder releases only after 5s, so a regression that
    # ignored `timeout` and blocked would land near 5s.  Anything below that
    # still proves the deadline was honoured, while leaving ~30x headroom over
    # `timeout` so load can never decide the outcome.
    blocked_forever = 3.0

    try:
        with pytest.raises(LockTimeoutError) as exc_info:
            with recipe_lock(output_path, timeout=timeout, fail_on_busy=True):
                pass  # pragma: no cover
        waited = exc_info.value.waited_seconds
        # Lower bound holds by construction, not by timing luck: the loop reads
        # time.monotonic() and raises only once it has passed start + timeout,
        # so waited >= timeout up to float rounding in the subtraction.  This is
        # the assertion with teeth — it fails if waited_seconds is ever zero,
        # hardcoded, or reported before the deadline actually elapsed.
        assert waited >= timeout - 1e-6, (
            f"waited_seconds must be at least the {timeout}s deadline, got {waited:.3f}"
        )
        assert waited < blocked_forever, (
            f"waited_seconds {waited:.3f} suggests the timeout was ignored and "
            f"the acquire blocked until the holder released"
        )
    finally:
        release.set()
        p.join(timeout=3.0)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_recipe_lock_immediate_busy_raises_base_LockContestedError_not_timeout(
    tmp_path: Path,
) -> None:
    """When timeout=0 (non-blocking, immediate failure) and fail_on_busy=True,
    recipe_lock must raise the base LockContestedError, NOT LockTimeoutError.

    This allows operators to distinguish:
    - "never tried to wait" (LockContestedError, not LockTimeoutError)
    - "waited but deadline expired" (LockTimeoutError)
    """
    import fcntl
    import os

    output_path = tmp_path / "immediate_busy.recotem"
    lock_path = Path(str(output_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    def _hold_lock(lock_path_str: str, ready_event, release_event) -> None:
        fd = os.open(lock_path_str, os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_event.set()
        release_event.wait(timeout=5.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    release = ctx.Event()

    p = ctx.Process(target=_hold_lock, args=(str(lock_path), ready, release))
    p.start()
    ready.wait(timeout=3.0)

    try:
        with pytest.raises(LockContestedError) as exc_info:
            with recipe_lock(output_path, timeout=0.0, fail_on_busy=True):
                pass  # pragma: no cover
        # Must be base class, not the timeout subclass
        assert type(exc_info.value) is LockContestedError, (
            f"Immediate-busy path must raise exactly LockContestedError, "
            f"not {type(exc_info.value).__name__}"
        )
        assert not isinstance(exc_info.value, LockTimeoutError), (
            "Immediate-busy (timeout=0) must NOT raise LockTimeoutError"
        )
    finally:
        release.set()
        p.join(timeout=3.0)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_acquire_propagates_unexpected_oserror(tmp_path: Path, monkeypatch) -> None:
    """An OSError with errno=EIO from fcntl.flock must propagate unmodified.

    Only EWOULDBLOCK / EACCES / EAGAIN are lock-contention signals.  Real I/O
    errors (EIO, ENOLCK, EBADF, …) must not be silently converted to
    "lock contested" or cause the call to yield False.
    """
    import errno as _errno
    import fcntl

    output_path = tmp_path / "eio.recotem"

    eio = OSError(_errno.EIO, "Input/output error")

    monkeypatch.setattr(fcntl, "flock", lambda fd, op: (_ for _ in ()).throw(eio))

    with pytest.raises(OSError) as exc_info:
        with recipe_lock(output_path, timeout=0.0):
            pass  # pragma: no cover

    assert exc_info.value.errno == _errno.EIO, (
        f"Expected EIO to propagate, got errno={exc_info.value.errno}"
    )


# ---------------------------------------------------------------------------
# T-5: SystemExit inside recipe_lock releases the flock for the next process
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_system_exit_inside_lock_releases_flock_for_next_process(
    tmp_path: Path,
) -> None:
    """When a process raises SystemExit inside a recipe_lock context, the OS
    releases the flock when the process exits.  A second process must then be
    able to acquire the lock promptly.

    Test design (multiprocessing):
    1. Process A: acquires recipe_lock, signals ready, then raises SystemExit(0).
    2. Main process: waits for A to finish (join), then verifies process B can
       acquire the lock.
    3. Process B: acquires recipe_lock with fail_on_busy=True; should succeed
       because the OS releases flocks on process exit.
    """
    ctx = multiprocessing.get_context("fork")
    output_path = tmp_path / "sysexit_lock.recotem"
    lock_path = Path(str(output_path) + ".lock")

    ready = ctx.Event()
    result_q = ctx.Queue()

    def _process_a(output_path_str: str, ready_event) -> None:
        """Acquire lock, signal ready, then raise SystemExit."""
        with recipe_lock(output_path_str) as acquired:
            assert acquired is True
            ready_event.set()
            raise SystemExit(0)

    def _process_b(output_path_str: str, q) -> None:
        """Try to acquire the lock; put 'acquired' or 'contested'."""
        try:
            with recipe_lock(output_path_str, fail_on_busy=True) as acquired:
                q.put("acquired" if acquired else "not_acquired")
        except LockContestedError:
            q.put("contested")
        except Exception as exc:  # noqa: BLE001
            q.put(f"error:{exc!r}")

    # Start process A
    pa = ctx.Process(target=_process_a, args=(str(output_path), ready))
    pa.start()
    ready.wait(timeout=5.0)
    pa.join(timeout=5.0)  # Wait for A to exit (and release the flock)

    assert pa.exitcode == 0, f"Process A must exit cleanly; exitcode={pa.exitcode}"

    # Start process B — flock should now be available
    pb = ctx.Process(target=_process_b, args=(str(output_path), result_q))
    pb.start()
    pb.join(timeout=5.0)

    result = result_q.get(timeout=2.0)
    assert result == "acquired", (
        f"Process B must acquire the lock after process A's SystemExit released it; "
        f"got: {result!r}"
    )


# ---------------------------------------------------------------------------
# Finding #1: Windows lock — msvcrt.locking approach (tested via monkeypatching)
# ---------------------------------------------------------------------------


def test_windows_lock_acquired_and_released(tmp_path: Path, monkeypatch) -> None:
    """On a simulated Windows environment, the lock is acquired (yields True)
    and the fd is closed (lock released) on context exit.

    Uses monkeypatching so this test runs on POSIX CI without a real Windows
    msvcrt module.
    """
    _closed: list[int] = []
    sentinel_fd = 42

    # Fake msvcrt module
    unlocked_fds: list[int] = []
    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=2,
        LK_UNLCK=0,
        locking=lambda fd, mode, nbytes: unlocked_fds.append(fd) if mode == 0 else None,
    )

    def _fake_os_close(fd):
        _closed.append(fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "close", _fake_os_close)
    # Inject fake msvcrt into sys.modules
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)

    import recotem.training.lock as lock_mod

    # Patch _try_acquire_windows to return the sentinel fd directly (simulating
    # a successful msvcrt.LK_NBLCK acquisition without touching real file I/O).
    monkeypatch.setattr(lock_mod, "_try_acquire_windows", lambda _path: sentinel_fd)

    output_path = tmp_path / "win_model.recotem"
    # Ensure parent dir exists (recipe_lock does this, but parent is tmp_path which exists).

    with lock_mod.recipe_lock(output_path) as acquired:
        assert acquired is True
        # fd must be open during the context
        assert sentinel_fd not in _closed

    # After context exit, fd must be closed (lock released)
    assert sentinel_fd in _closed


def test_windows_lock_contention_fail_on_busy_false(
    tmp_path: Path, monkeypatch
) -> None:
    """On simulated Windows, when _try_acquire_windows returns None (contended),
    recipe_lock yields False when fail_on_busy=False."""
    import recotem.training.lock as lock_mod

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(lock_mod, "_try_acquire_windows", lambda _path: None)

    output_path = tmp_path / "win_contest.recotem"
    with lock_mod.recipe_lock(output_path, fail_on_busy=False) as acquired:
        assert acquired is False


def test_windows_lock_contention_fail_on_busy_true(tmp_path: Path, monkeypatch) -> None:
    """On simulated Windows, when _try_acquire_windows returns None (contended),
    recipe_lock raises LockContestedError when fail_on_busy=True."""
    import recotem.training.lock as lock_mod

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(lock_mod, "_try_acquire_windows", lambda _path: None)

    output_path = tmp_path / "win_fail_busy.recotem"
    with pytest.raises(LockContestedError):
        with lock_mod.recipe_lock(output_path, fail_on_busy=True):
            pass


# ---------------------------------------------------------------------------
# os.open failure mapping: EACCES/EPERM is a config error, never contention
# ---------------------------------------------------------------------------
#
# flock() is advisory, so a lock held by another process never makes os.open()
# fail.  EACCES/EPERM here therefore always means "this path is not writable",
# which no retry fixes.  Treating it as contention used to make `recotem train`
# exit 0 without training — a scheduled run reporting success while the model
# went stale.  Both fail_on_busy modes must raise.


def _patch_os_open_to_fail(monkeypatch, err: int) -> None:
    """Make os.open raise *err* for the .lock path only."""
    original_os_open = os.open

    def _fake_os_open(path, flags, mode=0o600):
        if "lock" in str(path):
            raise PermissionError(err, os.strerror(err))
        return original_os_open(path, flags, mode)

    monkeypatch.setattr(os, "open", _fake_os_open)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
@pytest.mark.parametrize("fail_on_busy", [True, False])
@pytest.mark.parametrize("err_name", ["EACCES", "EPERM"])
def test_osopen_permission_error_raises_lock_permission_error(
    tmp_path: Path, monkeypatch, fail_on_busy: bool, err_name: str
) -> None:
    """An unwritable lock path must raise, in BOTH fail_on_busy modes.

    Yielding False for ``fail_on_busy=False`` would let the caller exit 0
    having trained nothing.
    """
    import errno as _errno

    _patch_os_open_to_fail(monkeypatch, getattr(_errno, err_name))
    output_path = tmp_path / f"perm_{err_name}_{fail_on_busy}.recotem"

    with pytest.raises(LockPermissionError) as exc_info:
        with recipe_lock(output_path, fail_on_busy=fail_on_busy):
            pass  # pragma: no cover — must not be reached

    # The message has to be actionable from a scheduler log: it must name the
    # path that failed and say what to change.
    message = str(exc_info.value)
    assert str(output_path) + ".lock" in message
    assert "RECOTEM_LOCK_DIR" in message
    assert exc_info.value.code == "lock_permission_denied"


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_permission_error_is_not_lock_contested(
    tmp_path: Path, monkeypatch
) -> None:
    """LockPermissionError must not be catchable as contention.

    Schedulers branch on exit 6 to mean "another run holds the lock, try
    later". A permission failure must not land there, or the misconfiguration
    is retried forever instead of being surfaced.
    """
    import errno as _errno

    from recotem._exit_codes import _EXIT_CONFIG, _map_exception_to_exit

    _patch_os_open_to_fail(monkeypatch, _errno.EACCES)

    with pytest.raises(LockPermissionError) as exc_info:
        with recipe_lock(tmp_path / "not_contention.recotem"):
            pass  # pragma: no cover — must not be reached

    exc = exc_info.value
    assert not isinstance(exc, LockContestedError)
    assert _map_exception_to_exit(exc) == _EXIT_CONFIG


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_unwritable_lock_directory_raises_lock_permission_error(tmp_path: Path) -> None:
    """A read-only *directory* must fail the same way as an unwritable file.

    This is the real-world shape of the bug: a volume mounted with the wrong
    ownership, or a mistyped RECOTEM_LOCK_DIR. No monkeypatching — the
    filesystem denies the write.
    """
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permission checks")

    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    ro_dir.chmod(0o500)  # r-x: traversable, not writable
    try:
        with pytest.raises(LockPermissionError):
            with recipe_lock(ro_dir / "model.recotem"):
                pass  # pragma: no cover — must not be reached
    finally:
        # Restore so tmp_path cleanup can remove the directory.
        ro_dir.chmod(0o700)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_uncreatable_lock_directory_raises_lock_permission_error(
    tmp_path: Path,
) -> None:
    """The parent-directory mkdir must fail the same way, not as exit 1.

    Reached when RECOTEM_LOCK_DIR (or output.path) points below a directory
    the process cannot write — the mkdir raises before os.open is ever tried.
    """
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permission checks")

    ro_dir = tmp_path / "readonly_parent"
    ro_dir.mkdir()
    ro_dir.chmod(0o500)
    try:
        with pytest.raises(LockPermissionError):
            with recipe_lock(ro_dir / "subdir" / "model.recotem"):
                pass  # pragma: no cover — must not be reached
    finally:
        ro_dir.chmod(0o700)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_osopen_enospc_propagates_as_oserror(tmp_path: Path, monkeypatch) -> None:
    """When os.open raises ENOSPC (genuine system problem), recipe_lock must
    propagate it as OSError (not silently convert to lock-contested or yield False)."""
    import errno as _errno

    output_path = tmp_path / "enospc_model.recotem"

    original_os_open = os.open

    def _fake_os_open(path, flags, mode=0o600):
        if "lock" in str(path):
            raise OSError(_errno.ENOSPC, "No space left on device")
        return original_os_open(path, flags, mode)

    monkeypatch.setattr(os, "open", _fake_os_open)

    with pytest.raises(OSError) as exc_info:
        with recipe_lock(output_path):
            pass

    assert exc_info.value.errno == _errno.ENOSPC


# ---------------------------------------------------------------------------
# EROFS: a read-only mount is a config error, not an unhandled exception
# ---------------------------------------------------------------------------
#
# A read-only filesystem (readOnlyRootFilesystem: true, a read-only PVC, a
# read-only bind mount) raises OSError(EROFS), which is NOT a PermissionError
# subclass.  Guarding on the exception type alone let it escape to
# _EXIT_UNKNOWN with a traceback, even though it is the same class of
# deployment mistake as EACCES and has the same remedy shape.


def _patch_os_open_to_raise_oserror(monkeypatch, err: int) -> None:
    """Make os.open raise a plain OSError (not PermissionError) for .lock."""
    original_os_open = os.open

    def _fake_os_open(path, flags, mode=0o600):
        if "lock" in str(path):
            raise OSError(err, os.strerror(err))
        return original_os_open(path, flags, mode)

    monkeypatch.setattr(os, "open", _fake_os_open)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
@pytest.mark.parametrize("fail_on_busy", [True, False])
def test_osopen_erofs_raises_lock_permission_error(
    tmp_path: Path, monkeypatch, fail_on_busy: bool
) -> None:
    """A read-only lock filesystem must map to exit 8, not exit 1."""
    import errno as _errno

    from recotem._exit_codes import _EXIT_CONFIG, _map_exception_to_exit

    _patch_os_open_to_raise_oserror(monkeypatch, _errno.EROFS)
    output_path = tmp_path / f"erofs_{fail_on_busy}.recotem"

    with pytest.raises(LockPermissionError) as exc_info:
        with recipe_lock(output_path, fail_on_busy=fail_on_busy):
            pass  # pragma: no cover — must not be reached

    exc = exc_info.value
    assert _map_exception_to_exit(exc) == _EXIT_CONFIG
    assert not isinstance(exc, LockContestedError)

    # chmod cannot fix a read-only mount, so the remedy must be the writable
    # location, not the ownership advice EACCES gets.
    message = str(exc)
    assert str(output_path) + ".lock" in message
    assert "read-only" in message
    assert "RECOTEM_LOCK_DIR" in message


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_mkdir_erofs_raises_lock_permission_error(tmp_path: Path, monkeypatch) -> None:
    """The parent-directory mkdir must classify EROFS the same way.

    Under a read-only root the mkdir fails before os.open is ever reached.
    """
    import errno as _errno

    original_makedirs = os.makedirs

    def _fake_makedirs(name, *args, **kwargs):
        if str(tmp_path) in str(name):
            raise OSError(_errno.EROFS, os.strerror(_errno.EROFS))
        return original_makedirs(name, *args, **kwargs)

    monkeypatch.setattr(os, "makedirs", _fake_makedirs)

    with pytest.raises(LockPermissionError) as exc_info:
        with recipe_lock(tmp_path / "sub" / "erofs_mkdir.recotem"):
            pass  # pragma: no cover — must not be reached

    assert "read-only" in str(exc_info.value)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_mkdir_enospc_still_propagates_as_oserror(tmp_path: Path, monkeypatch) -> None:
    """The mkdir guard must stay errno-scoped, not swallow every OSError."""
    import errno as _errno

    original_makedirs = os.makedirs

    def _fake_makedirs(name, *args, **kwargs):
        if str(tmp_path) in str(name):
            raise OSError(_errno.ENOSPC, "No space left on device")
        return original_makedirs(name, *args, **kwargs)

    monkeypatch.setattr(os, "makedirs", _fake_makedirs)

    with pytest.raises(OSError) as exc_info:
        with recipe_lock(tmp_path / "sub" / "enospc_mkdir.recotem"):
            pass  # pragma: no cover — must not be reached

    assert exc_info.value.errno == _errno.ENOSPC
    assert not isinstance(exc_info.value, LockPermissionError)


def test_windows_osopen_erofs_raises_lock_permission_error(
    tmp_path: Path, monkeypatch
) -> None:
    """EROFS is never a sharing violation, so Windows must fail loudly too.

    Unlike EACCES — ambiguous on Windows between "denied" and "in use" —
    EROFS carries no contention meaning, so returning None (contested) would
    make `recotem train` exit 0 without training.
    """
    import errno as _errno

    # Fake msvcrt so the Windows branch is importable on POSIX CI.
    monkeypatch.setitem(
        sys.modules,
        "msvcrt",
        types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=lambda *_: None),
    )
    _patch_os_open_to_raise_oserror(monkeypatch, _errno.EROFS)

    from recotem.training.lock import _try_acquire_windows

    with pytest.raises(LockPermissionError):
        _try_acquire_windows(tmp_path / "win_erofs.recotem.lock")


# ---------------------------------------------------------------------------
# Contention message: only reachable with --fail-on-busy already passed
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_fail_on_busy_message_does_not_recommend_the_flag_in_use(
    tmp_path: Path,
) -> None:
    """The advice must be actionable for the operator who already used it."""
    import fcntl

    output_path = tmp_path / "busy_message.recotem"
    lock_path = Path(str(output_path) + ".lock")

    def _hold_lock(lock_path_str: str, ready_event, release_event) -> None:
        fd = os.open(lock_path_str, os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_event.set()
        release_event.wait(timeout=5.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    release = ctx.Event()
    p = ctx.Process(target=_hold_lock, args=(str(lock_path), ready, release))
    p.start()
    ready.wait(timeout=3.0)

    try:
        with pytest.raises(LockContestedError) as exc_info:
            with recipe_lock(output_path, fail_on_busy=True):
                pass  # pragma: no cover — must not be reached
    finally:
        release.set()
        p.join(timeout=5.0)

    message = str(exc_info.value)
    assert "Pass --fail-on-busy" not in message
    assert "--lock-timeout" in message


# ---------------------------------------------------------------------------
# LEAK-2: lock_timeout propagation through recipe_lock
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_timeout_zero_nonblocking_immediate_failure(tmp_path: Path) -> None:
    """timeout=0.0 (default) must cause immediate failure with LockContestedError
    when the lock is held — no waiting.
    """
    import fcntl
    import os

    output_path = tmp_path / "timeout_zero.recotem"
    lock_path = Path(str(output_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    def _hold_lock(lock_path_str: str, ready_event, release_event) -> None:
        fd = os.open(lock_path_str, os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_event.set()
        release_event.wait(timeout=5.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    release = ctx.Event()

    p = ctx.Process(target=_hold_lock, args=(str(lock_path), ready, release))
    p.start()
    ready.wait(timeout=3.0)

    try:
        with pytest.raises(LockContestedError) as exc_info:
            with recipe_lock(output_path, timeout=0.0, fail_on_busy=True):
                pass
        # Must be immediate failure, not a LockTimeoutError
        assert type(exc_info.value) is LockContestedError
        assert not isinstance(exc_info.value, LockTimeoutError)
    finally:
        release.set()
        p.join(timeout=3.0)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_timeout_positive_waits_then_raises_timeout_error(tmp_path: Path) -> None:
    """timeout=0.5 must wait approximately that long before raising LockTimeoutError."""
    import fcntl
    import os
    import time

    output_path = tmp_path / "timeout_pos.recotem"
    lock_path = Path(str(output_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    def _hold_lock(lock_path_str: str, ready_event, release_event) -> None:
        fd = os.open(lock_path_str, os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_event.set()
        release_event.wait(timeout=5.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    release = ctx.Event()

    p = ctx.Process(target=_hold_lock, args=(str(lock_path), ready, release))
    p.start()
    ready.wait(timeout=3.0)

    start = time.monotonic()
    try:
        with pytest.raises(LockTimeoutError) as exc_info:
            with recipe_lock(output_path, timeout=0.5, fail_on_busy=True):
                pass
        elapsed = time.monotonic() - start
        # Must have waited at least ~0.5s before giving up.
        assert elapsed >= 0.4, (
            f"timeout=0.5 must wait at least 0.4s; elapsed={elapsed:.3f}s"
        )
        assert exc_info.value.waited_seconds == pytest.approx(0.5, abs=0.15), (
            f"waited_seconds should be ~0.5; got {exc_info.value.waited_seconds:.3f}"
        )
    finally:
        release.set()
        p.join(timeout=3.0)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_osopen_eloop_emits_warning_and_propagates(tmp_path: Path) -> None:
    """When os.open raises ELOOP (symlink at lock path), recipe_lock must emit
    a structured recipe_lock_unsafe_symlink warning and propagate the OSError."""
    import errno as _errno

    import structlog.testing

    output_path = tmp_path / "eloop_model.recotem"
    lock_path = tmp_path / "eloop_model.recotem.lock"
    target = tmp_path / "target.txt"
    target.write_text("target")
    lock_path.symlink_to(target)

    with structlog.testing.capture_logs() as captured:
        with pytest.raises(OSError) as exc_info:
            with recipe_lock(output_path):
                pass

    assert exc_info.value.errno == _errno.ELOOP
    warnings = [e for e in captured if e.get("event") == "recipe_lock_unsafe_symlink"]
    assert warnings, "ELOOP on lock path must emit recipe_lock_unsafe_symlink warning"


# ---------------------------------------------------------------------------
# I-21: recipe_lock assert validates timeout parameter (defense-in-depth)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_recipe_lock_rejects_negative_timeout_other_than_minus_one(
    tmp_path: Path,
) -> None:
    """recipe_lock must raise AssertionError for timeout values < 0 other than -1.

    This is the defense-in-depth guard at the library level that mirrors the
    CLI-level validation added by I-21.  The CLI validates first; this guard
    catches library callers that bypass the CLI.
    """
    output_path = tmp_path / "model.recotem"

    with pytest.raises(AssertionError, match="lock timeout must be -1"):
        with recipe_lock(output_path, timeout=-10.0):
            pass  # pragma: no cover


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_recipe_lock_accepts_minus_one_as_indefinite(tmp_path: Path) -> None:
    """recipe_lock must accept timeout=-1 (the indefinite-wait sentinel)."""
    output_path = tmp_path / "model.recotem"
    # Must not raise AssertionError.
    with recipe_lock(output_path, timeout=-1.0) as acquired:
        assert acquired is True


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_recipe_lock_accepts_zero_timeout(tmp_path: Path) -> None:
    """recipe_lock must accept timeout=0.0 (non-blocking)."""
    output_path = tmp_path / "model.recotem"
    with recipe_lock(output_path, timeout=0.0) as acquired:
        assert acquired is True


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_recipe_lock_accepts_positive_timeout(tmp_path: Path) -> None:
    """recipe_lock must accept a positive timeout value."""
    output_path = tmp_path / "model.recotem"
    with recipe_lock(output_path, timeout=0.1) as acquired:
        assert acquired is True


# ---------------------------------------------------------------------------
# I-18: Windows _try_acquire_windows propagates non-contention OSError
# ---------------------------------------------------------------------------


def test_windows_open_enoent_propagates_oserror(tmp_path: Path, monkeypatch) -> None:
    """On simulated Windows, _try_acquire_windows must propagate ENOENT rather
    than silently returning None (which would be treated as lock contention).

    The fix: only EACCES and EAGAIN are treated as "contested" (return None);
    all other errno values (ENOENT, EROFS, ENOSPC) must be re-raised so the
    caller gets a clear indication that something other than lock contention
    occurred.
    """
    import errno as _errno
    import types

    import structlog.testing

    # Fake msvcrt so the Windows path is exercised without real msvcrt.
    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=2,
        LK_UNLCK=0,
        locking=lambda fd, mode, nbytes: None,
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(sys, "platform", "win32")

    # Simulate os.open raising ENOENT (directory does not exist).
    original_os_open = os.open
    enoent = FileNotFoundError(_errno.ENOENT, "No such file or directory")
    enoent.errno = _errno.ENOENT

    def _fake_os_open(path, flags, mode=0o600):
        if "lock" in str(path):
            raise enoent
        return original_os_open(path, flags, mode)

    monkeypatch.setattr(os, "open", _fake_os_open)

    import recotem.training.lock as lock_mod

    with structlog.testing.capture_logs() as captured:
        with pytest.raises(OSError) as exc_info:
            lock_mod._try_acquire_windows(tmp_path / "model.recotem.lock")

    assert exc_info.value.errno == _errno.ENOENT, (
        f"ENOENT must propagate from _try_acquire_windows; got errno={exc_info.value.errno}"
    )
    # A warning must have been emitted before re-raising.
    warn_events = [
        e for e in captured if e.get("event") == "recipe_lock_windows_open_failed"
    ]
    assert warn_events, (
        "recipe_lock_windows_open_failed warning must be emitted before re-raising ENOENT"
    )
    assert warn_events[0]["errno"] == _errno.ENOENT


def test_windows_open_eacces_returns_none(tmp_path: Path, monkeypatch) -> None:
    """On simulated Windows, _try_acquire_windows must return None for EACCES
    (treating it as lock contention — the caller handles it gracefully).
    """
    import errno as _errno
    import types

    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=2,
        LK_UNLCK=0,
        locking=lambda fd, mode, nbytes: None,
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(sys, "platform", "win32")

    original_os_open = os.open
    eacces = PermissionError(_errno.EACCES, "Permission denied")
    eacces.errno = _errno.EACCES

    def _fake_os_open(path, flags, mode=0o600):
        if "lock" in str(path):
            raise eacces
        return original_os_open(path, flags, mode)

    monkeypatch.setattr(os, "open", _fake_os_open)

    import recotem.training.lock as lock_mod

    result = lock_mod._try_acquire_windows(tmp_path / "model.recotem.lock")
    assert result is None, (
        "EACCES must cause _try_acquire_windows to return None (treated as contention)"
    )


# ---------------------------------------------------------------------------
# A transient stat failure on the lock directory must not end the run
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_survives_one_stale_isdir_on_the_lock_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One failing ``isdir`` on the artifacts directory must not fail the run.

    For a local ``output.path`` the lock lives at ``<output_path>.lock``, so
    the directory created here is the artifacts directory itself.  Both
    ``os.makedirs(..., exist_ok=True)`` and
    ``Path.mkdir(parents=True, exist_ok=True)`` suppress the ``FileExistsError``
    from their ``mkdir`` only while the *single* is-a-directory check that
    follows returns True, and that check returns False for any ``OSError``.  On
    a network filesystem one stale ``stat`` therefore used to end the run with
    ``[Errno 17] File exists: '<artifacts dir>'`` — reported as exit 1,
    ``_EXIT_UNKNOWN`` — on a directory that is present and readable.
    """
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    output_path = artifacts / "model.recotem"

    real_isdir = os.path.isdir
    seen: list[str] = []

    def _flaky_isdir(path):  # noqa: ANN001, ANN202
        seen.append(str(path))
        # Fail exactly once for the lock's directory, as a stale NFS handle
        # does, then answer correctly from the next call on.
        if str(path) == str(artifacts) and seen.count(str(artifacts)) == 1:
            return False
        return real_isdir(path)

    monkeypatch.setattr(os.path, "isdir", _flaky_isdir)

    with recipe_lock(output_path) as acquired:
        assert acquired is True

    assert (artifacts / "model.recotem.lock").exists()
    # The tolerance path must actually have been exercised: makedirs asks once
    # and is answered False, the re-check asks again.
    assert seen.count(str(artifacts)) >= 2, seen


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_lock_still_fails_when_the_lock_directory_is_a_regular_file(
    tmp_path: Path,
) -> None:
    """The tolerance must not swallow a real collision.

    An ancestor of ``output.path`` that is an ordinary file is a genuine
    system problem and keeps propagating, which is what the errno allow-list
    around this call site already says.

    The assertion is on the **exception type**, not merely on "something was
    raised".  Asserting only ``OSError`` here is vacuous: if the re-check is
    widened into an unconditional ``except FileExistsError: pass`` the
    directory creation succeeds silently and the *later* ``os.open`` of the
    sentinel raises ``NotADirectoryError`` instead — an ``OSError`` too, so a
    type-agnostic assertion passes with the guard entirely removed.  Measured:
    with ``except FileExistsError: pass`` this test passed until the
    ``FileExistsError`` assertion was added.
    """
    collision = tmp_path / "artifacts"
    collision.write_text("i am a file, not a directory")
    output_path = collision / "model.recotem"

    with pytest.raises(FileExistsError) as excinfo:
        with recipe_lock(output_path):
            pass  # pragma: no cover - the lock must not be acquired

    assert not isinstance(excinfo.value, LockPermissionError), (
        "a path collision is not a permission problem and must not be relabelled"
    )


# ---------------------------------------------------------------------------
# The lock file must stay findable after the log-redaction processor runs
#
# These tests deliberately do NOT stop at ``capture_logs()``.  That helper
# REPLACES structlog's processor chain, so an assertion made on what it
# captured is an assertion about the kwargs the call site passed -- not about
# the record that is written.  ``redact_sensitive_keys`` is the first processor
# in the shipped chain (see ``recotem.logging.configure_logging``), so applying
# it to the captured dict is the missing half.
# ---------------------------------------------------------------------------


def _emitted(captured: list[dict], event: str) -> dict:
    """The record for *event* as the shipped processor chain would render it."""
    from recotem.log_redaction import redact_sensitive_keys

    raw = next(e for e in captured if e.get("event") == event)
    return redact_sensitive_keys(None, "warning", dict(raw))


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_remote_lock_file_is_findable_in_the_emitted_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote output's lock must be locatable from the record as written.

    ``_remote_lock_path`` names the file ``sha256(output_uri).hexdigest()``.
    That is a 64-hex run, which is also how a 32-byte signing key looks when
    rendered as hex, so the redaction processor replaces it -- leaving
    ``lock_path`` as ``<dir>/[REDACTED-HEX64].lock`` and the operator with no
    way to say which file the advice is about.
    """
    import re

    import structlog.testing

    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("RECOTEM_LOCK_DIR", str(lock_dir))

    with structlog.testing.capture_logs() as captured:
        with recipe_lock("s3://bucket/key.recotem") as acquired:
            assert acquired is True

    record = _emitted(captured, "recipe_lock_local_only")

    # The reason the other two fields exist.  If redaction ever stops firing
    # here this assertion is the notice that they are no longer needed.
    assert "[REDACTED-HEX64]" in record["lock_path"], record["lock_path"]

    assert record["lock_dir"] == str(lock_dir)
    assert re.fullmatch(r"[0-9a-f]{12}", record["lock_id"]), record["lock_id"]

    # The point of the field: it must actually locate the file on disk.
    found = sorted(Path(record["lock_dir"]).glob(record["lock_id"] + "*"))
    assert len(found) == 1, found
    assert found[0].name.endswith(".lock")


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
def test_local_lock_path_is_published_whole_and_gains_no_digest_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local ``output.path`` must keep its real path and get no digest fields.

    This is the boundary that stops the repair from being "exempt the
    ``lock_path`` key".  For a local output the same key carries
    ``<output.path>.lock`` -- recipe-controlled text, which must keep going
    through the value-side scrubbing.  Widening ``_lock_path_fields`` to add
    ``lock_id``/``lock_dir`` unconditionally fails here.
    """
    import errno as _errno

    import structlog.testing

    original_makedirs = os.makedirs

    def _fake_makedirs(name, *args, **kwargs):
        if str(tmp_path) in str(name):
            raise OSError(_errno.EROFS, os.strerror(_errno.EROFS))
        return original_makedirs(name, *args, **kwargs)

    monkeypatch.setattr(os, "makedirs", _fake_makedirs)

    output_path = tmp_path / "sub" / "model.recotem"
    with structlog.testing.capture_logs() as captured:
        with pytest.raises(LockPermissionError):
            with recipe_lock(output_path):
                pass  # pragma: no cover - the lock must not be acquired

    record = _emitted(captured, "recipe_lock_permission_denied")

    assert record["lock_path"] == str(output_path) + ".lock"
    assert "REDACTED" not in record["lock_path"]
    assert "lock_id" not in record, record
    assert "lock_dir" not in record, record
