"""Recotem CLI --- Typer-based command interface.

Commands:
  init      Write a starter recipe for a local interactions CSV.
  train     Fetch data, tune hyperparameters, train, and sign an artifact.
  serve     Start the FastAPI prediction server with hot-swap.
  inspect   Read and verify an artifact header (no deserialization).
  validate  Validate a recipe file and probe data-source connectivity.
  schema    Emit the JSON Schema for the Recipe model.
  keygen    Generate a signing or API key (kid, plaintext, hash triple).

Global options:
  --version / -V   Print the version and exit (eager; no subcommand needed).

Exit codes:
  0  success
  1  unexpected / unknown error
  2  RecipeError (bad schema, env expansion, validation)
  3  DataSourceError (fetch failure, missing file, bad credentials)
  4  TrainingError (Optuna search, split, evaluation failures)
  5  ArtifactError (sign / verify / parse failure)
  6  LockContestedError (recipe lock held by another process, --fail-on-busy)
  7  HttpFetchError (SSRF guard, timeout, HTTP error during source fetch)
  8  configuration error (missing RECOTEM_SIGNING_KEYS, bad env var)
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import signal
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

import structlog
import typer

from recotem._exit_codes import (
    _EXIT_ARTIFACT,
    _EXIT_CONFIG,
    _EXIT_DATASOURCE,
    _EXIT_HTTP_FETCH,
    _EXIT_LOCK_CONTESTED,
    _EXIT_RECIPE,
    _EXIT_SUCCESS,
    _EXIT_TRAINING,
    _EXIT_UNKNOWN,
    _map_exception_to_exit,
)
from recotem._log_safe import escape_control_chars
from recotem.log_redaction import redact_text
from recotem.version import __version__

app = typer.Typer(
    name="recotem",
    help="Recipe-driven recommender training and serving.",
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    """Print the version and exit, before any subcommand is resolved.

    Eager so ``recotem --version`` works with no subcommand at all.  The
    version is the single most useful thing to establish first in a bug
    report: a ``pip install recotem`` and a working copy of this repository
    routinely differ, and every artifact header records ``recotem_version``,
    so the reader needs a way to ask the binary what it is.
    """
    if value:
        typer.echo(__version__)
        raise typer.Exit(code=_EXIT_SUCCESS)


@app.callback()
def _main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            help="Show the Recotem version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Recipe-driven recommender training and serving."""


# ---------------------------------------------------------------------------
# Exit-code helpers
# ---------------------------------------------------------------------------

# Re-export constants for backward-compat with existing tests that import from
# recotem.cli directly (e.g. ``from recotem.cli import _EXIT_HTTP_FETCH``).
# The canonical definitions live in recotem._exit_codes.
__all__ = [
    "_EXIT_SUCCESS",
    "_EXIT_UNKNOWN",
    "_EXIT_RECIPE",
    "_EXIT_DATASOURCE",
    "_EXIT_TRAINING",
    "_EXIT_ARTIFACT",
    "_EXIT_LOCK_CONTESTED",
    "_EXIT_HTTP_FETCH",
    "_EXIT_CONFIG",
    "_map_exception_to_exit",
]


def _exit(code: int, message: str | None = None) -> None:
    """Print *message* to stderr (if provided) and sys.exit with *code*.

    *message* is almost always built from an exception, and an exception that
    reports a bad configuration value quotes that value back — for
    ``RECOTEM_SIGNING_KEYS`` the quoted value IS the signing key.  This writes
    to stderr with ``typer.echo``, entirely outside the structlog chain, so
    ``redact_sensitive_keys`` never sees it; without the explicit scrub below a
    malformed-key paste printed the raw key next to a correctly redacted log
    line for the same error.
    """
    if message:
        typer.echo(redact_text(message), err=True)
    raise typer.Exit(code=code)


def _exit_on_sigterm_when_pid1() -> None:
    """Let SIGTERM stop the process when it is a container's PID 1.

    The kernel discards a signal sent to PID 1 while its action is the default,
    so ``docker stop`` waited out the grace period and then sent SIGKILL.  Every
    other process already dies on SIGTERM and is left alone.  ``os._exit``
    keeps the default's "stop now": raising instead would wait for the trial
    threads, and ``train`` would report the ``SystemExit`` as exit 1.
    """
    if (
        os.getpid() == 1
        and threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    ):
        signal.signal(signal.SIGTERM, lambda signum, _frame: os._exit(128 + signum))


# ---------------------------------------------------------------------------
# recotem init
# ---------------------------------------------------------------------------


@app.command()
def init(
    interactions: Annotated[
        Path,
        typer.Argument(
            help="Local CSV file of user-item interactions, with a header row.",
            exists=True,
            dir_okay=False,
        ),
    ],
    user_column: Annotated[
        str | None,
        typer.Option("--user-column", help="Column holding user ids."),
    ] = None,
    item_column: Annotated[
        str | None,
        typer.Option("--item-column", help="Column holding item ids."),
    ] = None,
    time_column: Annotated[
        str | None,
        typer.Option("--time-column", help="Column holding timestamps."),
    ] = None,
    output: Annotated[
        Path,
        typer.Option("--output", help="Recipe file to write (*.yaml)."),
    ] = Path("recipe.yaml"),
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing recipe file."),
    ] = False,
) -> None:
    """Write a starter recipe for a local interactions CSV."""
    _configure_logging_from_env()
    # The fetch progress events of the data source are noise here.
    logging.getLogger().setLevel(logging.WARNING)

    def _fail(code: int, message: str) -> None:
        # Messages quote file names and CSV headers, which may carry terminal
        # control sequences.
        _exit(code, escape_control_chars(message))

    # ``recotem serve`` only loads *.yaml.
    if output.suffix != ".yaml":
        _fail(_EXIT_CONFIG, f"--output must end in .yaml; got '{output}'.")
    if output.exists() and output.samefile(interactions):
        _fail(_EXIT_CONFIG, f"--output '{output}' is the input file itself.")

    try:
        from recotem.recipe.scaffold import build_starter_recipe  # noqa: PLC0415

        starter = build_starter_recipe(
            str(interactions),
            user_column=user_column,
            item_column=item_column,
            time_column=time_column,
        )
    except (MemoryError, RecursionError):
        raise
    except Exception as exc:
        _fail(_map_exception_to_exit(exc), f"Cannot write a recipe: {exc}")

    try:
        with output.open("w" if force else "x", encoding="utf-8") as f:
            f.write(starter.text)
    except FileExistsError:
        _fail(_EXIT_CONFIG, f"'{output}' already exists; pass --force to overwrite it.")
    except OSError as exc:
        _fail(_EXIT_CONFIG, f"Cannot write '{output}': {exc}")

    def _shell(path: Path) -> str:
        text = str(path)
        return shlex.quote(f"./{text}" if text.startswith("-") else text)

    time_line = "none"
    if starter.time_column is not None:
        time_line = starter.time_column
        if starter.time_unit is not None:
            time_line += f" (unit: {starter.time_unit})"
    lines = [
        f"Wrote {output} (name: {starter.name})",
        f"  user column: {starter.user_column}",
        f"  item column: {starter.item_column}",
        f"  time column: {time_line}",
        *(f"Note: {note}" for note in starter.notes),
        "",
        "Next, from this directory:",
        "  recotem keygen --type signing",
        "  export RECOTEM_SIGNING_KEYS=...  # the env_entry line keygen prints",
        f"  recotem validate {_shell(output)}",
        f"  recotem train {_shell(output)}",
        f"  recotem serve --recipes {_shell(output.parent)}",
        "",
        "Guide: https://recotem.org/2.2/guide/",
    ]
    for line in lines:
        typer.echo(escape_control_chars(line))


# ---------------------------------------------------------------------------
# recotem train
# ---------------------------------------------------------------------------


@app.command()
def train(
    recipe: Annotated[
        Path,
        typer.Argument(help="Path to the recipe YAML file.", exists=True),
    ],
    no_lock: Annotated[
        bool,
        typer.Option("--no-lock", help="Disable per-recipe file lock."),
    ] = False,
    fail_on_busy: Annotated[
        bool,
        typer.Option(
            "--fail-on-busy",
            help="Exit non-zero if the recipe lock is held instead of skipping.",
        ),
    ] = False,
    lock_timeout: Annotated[
        float,
        typer.Option(
            "--lock-timeout",
            help=(
                "Seconds to wait for the per-recipe lock before failing. "
                "0.0 = non-blocking immediate failure (default). "
                "-1 = wait indefinitely."
            ),
        ),
    ] = 0.0,
    quiet: Annotated[
        bool, typer.Option("--quiet", "-q", help="Suppress per-trial output.")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Dump per-trial params.")
    ] = False,
    dev_allow_unsigned: Annotated[
        bool,
        typer.Option(
            "--dev-allow-unsigned",
            help=(
                "Skip HMAC signing.  Requires RECOTEM_ENV=development "
                "AND --i-understand-this-loads-arbitrary-code."
            ),
        ),
    ] = False,
    i_understand_this_loads_arbitrary_code: Annotated[
        bool,
        typer.Option(
            "--i-understand-this-loads-arbitrary-code",
            help="Required companion flag for --dev-allow-unsigned.",
        ),
    ] = False,
    env_var: Annotated[
        list[str] | None,
        typer.Option(
            "--env-var",
            help="Extra KEY=VALUE pairs for recipe env expansion.",
        ),
    ] = None,
    run_id_opt: Annotated[
        str | None,
        typer.Option(
            "--run-id",
            help=(
                "Stable run identifier. Reuse the same value across "
                "invocations to resume a persistent Optuna study "
                "(requires `training.storage_path` set in the recipe). "
                "Defaults to a fresh random id."
            ),
        ),
    ] = None,
) -> None:
    """Fetch data, tune hyperparameters, train, and sign a model artifact."""
    _exit_on_sigterm_when_pid1()
    _configure_logging_from_env()

    if dev_allow_unsigned and not i_understand_this_loads_arbitrary_code:
        # Flag-pair misuse is a configuration error (CLI invocation), not a
        # recipe error — map to EXIT_CONFIG so operators can distinguish it
        # from a malformed recipe via the documented exit-code table.
        _exit(
            _EXIT_CONFIG,
            "--dev-allow-unsigned requires "
            "--i-understand-this-loads-arbitrary-code to also be passed.",
        )
    if dev_allow_unsigned:
        _check_dev_env("--dev-allow-unsigned")

    # Validate lock_timeout: -1 = indefinite wait; 0 = nonblocking; >0 = wait N seconds.
    # Any other negative value is not a recognised sentinel and would silently behave
    # as indefinite wait, which is almost certainly a caller mistake.
    if lock_timeout < 0 and lock_timeout != -1.0:
        _exit(
            _EXIT_CONFIG,
            f"--lock-timeout must be -1 (indefinite), 0 (non-blocking), or a "
            f"positive number of seconds; got {lock_timeout}.",
        )

    extra_allowed: dict[str, str] = {}
    for pair in env_var or []:
        if "=" not in pair:
            _exit(_EXIT_RECIPE, f"--env-var {pair!r} must be in KEY=VALUE format.")
        k, _, v = pair.partition("=")
        extra_allowed[k] = v

    try:
        from recotem.recipe.loader import load_recipe

        loaded_recipe = load_recipe(recipe, extra_allowed=extra_allowed or None)
    except Exception as exc:
        _exit(_map_exception_to_exit(exc), f"Recipe error: {exc}")

    if run_id_opt is not None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", run_id_opt):
            _exit(
                _EXIT_RECIPE,
                "--run-id must match [A-Za-z0-9_.-]{1,64}.",
            )
        run_id = run_id_opt
    else:
        run_id = uuid.uuid4().hex[:12]

    try:
        from recotem.training.pipeline import (
            run_training,  # type: ignore[import-untyped]
        )

        run_training(
            loaded_recipe,
            run_id=run_id,
            no_lock=no_lock,
            fail_on_busy=fail_on_busy,
            lock_timeout=lock_timeout,
            quiet=quiet,
            verbose=verbose,
            dev_allow_unsigned=dev_allow_unsigned,
        )
    except SystemExit as exc:
        # Preserve well-known recotem exit codes (0 and 2–8); normalize
        # everything else (None, arbitrary int, str) to _EXIT_UNKNOWN so
        # we never collapse a real failure to 0 or pass an unrecognised code
        # to the shell.  Literal int 0 is the only success sentinel.
        code = exc.code
        if isinstance(code, int) and code in (0, 2, 3, 4, 5, 6, 7, 8):
            raise typer.Exit(code=code) from exc
        raise typer.Exit(code=_EXIT_UNKNOWN) from exc
    except Exception as exc:
        # The canonical train_error event is emitted inside run_training so
        # library callers receive it too — we only need to map the exception
        # to the operator-visible exit code here.
        code = _map_exception_to_exit(exc)
        _exit(code, f"Training failed: {exc}")


# ---------------------------------------------------------------------------
# recotem serve
# ---------------------------------------------------------------------------


@app.command()
def serve(
    recipes: Annotated[
        Path,
        typer.Option(
            "--recipes",
            help="Directory containing *.yaml recipe files.",
            exists=True,
            file_okay=False,
            dir_okay=True,
        ),
    ],
    port: Annotated[
        int | None,
        typer.Option("--port", "-p", help="Bind port (overrides RECOTEM_PORT)."),
    ] = None,
    host: Annotated[
        str | None,
        typer.Option("--host", "-H", help="Bind host (overrides RECOTEM_HOST)."),
    ] = None,
    insecure_no_auth: Annotated[
        bool,
        typer.Option(
            "--insecure-no-auth",
            help=(
                "Disable API key authentication.  Requires "
                "RECOTEM_ENV in {development,dev,test}."
            ),
        ),
    ] = False,
    dev_allow_unsigned: Annotated[
        bool,
        typer.Option(
            "--dev-allow-unsigned",
            help=(
                "Skip HMAC verification on artifact load.  "
                "Requires RECOTEM_ENV=development AND "
                "--i-understand-this-loads-arbitrary-code."
            ),
        ),
    ] = False,
    i_understand_this_loads_arbitrary_code: Annotated[
        bool,
        typer.Option(
            "--i-understand-this-loads-arbitrary-code",
            help="Required companion flag for --dev-allow-unsigned.",
        ),
    ] = False,
) -> None:
    """Start the FastAPI prediction server with artifact hot-swap."""
    _configure_logging_from_env()

    if dev_allow_unsigned and not i_understand_this_loads_arbitrary_code:
        # Flag-pair misuse: configuration error per the exit-code table.
        _exit(
            _EXIT_CONFIG,
            "--dev-allow-unsigned requires "
            "--i-understand-this-loads-arbitrary-code to also be passed.",
        )

    try:
        from recotem.config import ConfigError, ServeConfig

        cfg = ServeConfig.from_env()
    except ConfigError as exc:
        _exit(_EXIT_CONFIG, f"Configuration error: {exc}")

    if host is not None:
        cfg.host = host
    if port is not None:
        cfg.port = port
    cfg.insecure_no_auth = insecure_no_auth
    cfg.dev_allow_unsigned = dev_allow_unsigned
    cfg.recipes_dir = str(recipes.resolve())

    try:
        from recotem.serving.app import create_app

        fastapi_app = create_app(cfg)
    except Exception as exc:
        code = _map_exception_to_exit(exc)
        _exit(code, f"Server startup failed: {exc}")

    import uvicorn

    _srv_log = structlog.get_logger(__name__)

    try:
        uvicorn.run(
            fastapi_app,
            host=cfg.host,
            port=cfg.port,
            timeout_graceful_shutdown=cfg.drain_seconds,
            log_config=None,
        )
    except KeyboardInterrupt:
        _srv_log.info("serve_terminated", reason="KeyboardInterrupt")
        raise typer.Exit(code=0) from None
    except (MemoryError, RecursionError):
        # Never collapse OOM/recursion — the operator needs the real cause to
        # size the host correctly.  Round-12 OOM-propagation policy.
        raise
    except SystemExit as exc:
        # uvicorn does NOT let bind errors reach the ``except OSError`` branch
        # below.  ``uvicorn.Server.startup`` catches the bind ``OSError``
        # itself, logs it, and calls ``sys.exit(uvicorn.config.STARTUP_FAILURE)``.
        # ``SystemExit`` derives from ``BaseException``, so it sails past both
        # ``except OSError`` and ``except Exception`` and the process would exit
        # with uvicorn's own code (3) — which collides with _EXIT_DATASOURCE and
        # breaks the documented exit-code contract.  Translate it here.
        #
        # Every ``sys.exit(STARTUP_FAILURE)`` site in uvicorn is a startup /
        # configuration failure (bind EADDRINUSE / EACCES / EADDRNOTAVAIL, unix
        # socket chmod, ASGI app or factory import, custom loop setup, lifespan
        # refusing to start, reload/workers misuse), so _EXIT_CONFIG is the
        # correct mapping for the whole sentinel rather than for bind alone.
        # We deliberately key off that single sentinel value instead of trying
        # to detect "bind specifically": the alternatives are worse.  A
        # pre-flight bind probe would be racy (TOCTOU — the port can be taken
        # between probe and uvicorn's own bind) and would still miss the
        # non-bind startup failures above; scraping uvicorn's log text would be
        # far more brittle than one integer constant.
        #
        # FRAGILITY: this depends on a uvicorn internal.  ``STARTUP_FAILURE`` is
        # not part of uvicorn's public API and could change value or move in a
        # future release; pyproject pins ``uvicorn[standard]>=0.50,<0.55``.  The
        # import is guarded and falls back to the literal 3 used across that
        # range.  ``tests/unit/test_cli.py`` asserts the constant is still 3 and
        # an integration test exercises a real bind collision end-to-end, so a
        # uvicorn change breaks the suite loudly rather than silently.
        #
        # Our own ``_exit()`` raises ``typer.Exit`` (a RuntimeError subclass,
        # NOT SystemExit), so this handler cannot re-catch and double-convert
        # the codes we raise ourselves.
        try:
            from uvicorn.config import (  # noqa: PLC0415
                STARTUP_FAILURE as _UVICORN_STARTUP_FAILURE,
            )
        except ImportError:  # pragma: no cover - uvicorn moved the constant
            _UVICORN_STARTUP_FAILURE = 3

        code = exc.code
        if code is None or code == 0:
            # Normal interpreter exit requested from inside the server.
            raise typer.Exit(code=_EXIT_SUCCESS) from exc
        if code == _UVICORN_STARTUP_FAILURE:
            _srv_log.error(
                "serve_bind_failed",
                error=f"uvicorn startup failed (exit {code})",
                host=cfg.host,
                port=cfg.port,
            )
            _exit(
                _EXIT_CONFIG,
                f"Server startup failed: uvicorn could not start on "
                f"{cfg.host}:{cfg.port} (address in use, permission denied, "
                f"address not available, or an invalid startup configuration). "
                f"See the uvicorn error above for the precise cause.",
            )
        # Any other SystemExit code originates below us and is not part of the
        # recotem contract — normalise rather than leak it to the shell.
        _srv_log.error("serve_startup_failed", error=f"SystemExit({code!r})")
        raise typer.Exit(code=_EXIT_UNKNOWN) from exc
    except OSError as exc:
        # Retained as defence in depth.  Unreachable for the standard
        # host/port bind path on uvicorn 0.50 and later (see the SystemExit branch
        # above), but the supported range is wide and a future uvicorn could
        # propagate the OSError instead of calling sys.exit; keeping this
        # branch means the contract holds either way.
        import errno as _errno  # noqa: PLC0415

        if exc.errno in (_errno.EADDRINUSE, _errno.EACCES, _errno.EADDRNOTAVAIL):
            _srv_log.error(
                "serve_bind_failed",
                error=str(exc),
                host=cfg.host,
                port=cfg.port,
                errno=exc.errno,
            )
            _exit(_EXIT_CONFIG, f"Server bind failed: {exc}")
        _srv_log.error(
            "serve_runtime_oserror",
            error=str(exc),
            errno=exc.errno,
            host=cfg.host,
            port=cfg.port,
        )
        _exit(_map_exception_to_exit(exc), f"Server runtime failure: {exc}")
    except Exception as exc:
        _srv_log.error("serve_startup_failed", error=str(exc))
        code = _map_exception_to_exit(exc)
        _exit(code, f"Server error: {exc}")


# ---------------------------------------------------------------------------
# recotem inspect
# ---------------------------------------------------------------------------


def _repair_uri(value: str) -> str:
    """Restore a double-slash URI collapsed by pathlib.Path on POSIX.

    ``pathlib.Path("s3://bucket/key")`` normalises to ``s3:/bucket/key``.
    Detect the single-slash form (``scheme:/non-slash``) and reinsert the
    missing slash so fsspec receives a valid ``scheme://…`` URI.

    Local paths (``/abs/path``, ``relative/path``) and already-correct URIs
    (``scheme://…``) are returned unchanged.

    Pattern matched: ``^[a-z][a-z0-9+.\\-]+:/[^/]``  (RFC 3986 scheme +
    exactly one slash + a non-slash character).
    """
    import re as _re

    if _re.match(r"^[a-z][a-z0-9+.\-]+:/[^/]", value):
        scheme, rest = value.split(":/", 1)
        return f"{scheme}://{rest}"
    return value


@app.command()
def inspect(
    artifact: Annotated[
        str,
        # Accepted as str (not Path) so that Typer does not collapse remote
        # URIs: pathlib.Path("s3://bucket/key") → "s3:/bucket/key" on POSIX.
        # The raw string is passed verbatim to fsspec.core.url_to_fs() after
        # applying _repair_uri() to restore any collapsed double-slash.
        # Missing-path errors are surfaced by the fsspec.open() call inside
        # this function and reported as exit 5 (ArtifactError).
        typer.Argument(help="Path or URI to the .recotem artifact file."),
    ],
    dev_allow_unsigned: Annotated[
        bool,
        typer.Option(
            "--dev-allow-unsigned",
            help=(
                "Verify against the deterministic in-memory dev signing key "
                "when RECOTEM_SIGNING_KEYS is unset.  Requires "
                "RECOTEM_ENV=development.  Useful for inspecting "
                "artifacts produced by `recotem train --dev-allow-unsigned`."
            ),
        ),
    ] = False,
) -> None:
    """Read and verify an artifact header without deserializing the payload.

    Reads the structural fields and HMAC, verifies against RECOTEM_SIGNING_KEYS,
    and prints the header JSON.  Does not invoke the deserializer — no
    ``--i-understand-this-loads-arbitrary-code`` flag is needed because
    inspect only reads the signed header, never the serialized payload.

    Requires RECOTEM_SIGNING_KEYS to be set (or --dev-allow-unsigned with
    RECOTEM_ENV=development) so that a scripted pipeline can distinguish
    verified output from unverified output.  Exits 8 (configuration error)
    when signing keys are absent and --dev-allow-unsigned is not passed, or
    when they are present but malformed.
    """
    _configure_logging_from_env()

    # Gate dev-only fallback behind RECOTEM_ENV=development immediately so
    # flag-pair validation fires before any I/O or parsing takes place.
    # Previously this check was deferred until after file read + header parse,
    # which meant a dev flag mis-use in a production environment was only
    # caught after potentially expensive I/O.
    if dev_allow_unsigned:
        _check_dev_env("--dev-allow-unsigned")

    import fsspec

    from recotem.artifact.format import (
        SIZE_CAP_MSG_MARKER,
        ArtifactError,
        parse_header_from_bytes,
    )
    from recotem.artifact.io import resolve_artifact_pointer
    from recotem.config import ConfigError, ServeConfig

    # Use max_artifact_bytes as the file read cap (matches the serving-watcher
    # protocol) and max_payload_bytes as the payload-parse cap (matches the
    # serve-side deserialization bound).  Previously both used max_payload_bytes,
    # which could reject valid artifacts larger than 512 MiB at read time even
    # though the artifact container itself is bounded by max_artifact_bytes.
    try:
        cfg = ServeConfig.from_env()
    except ConfigError as exc:
        # Same handling as `serve`: an env-var misconfiguration (e.g. lowering
        # RECOTEM_MAX_ARTIFACT_BYTES below the RECOTEM_MAX_PAYLOAD_BYTES
        # default) is exit 8 with a one-line message, not a Rich traceback.
        _exit(_EXIT_CONFIG, f"Configuration error: {exc}")
    read_cap = cfg.max_artifact_bytes
    parse_cap = cfg.max_payload_bytes
    artifact_uri = _repair_uri(artifact)
    try:
        # Bounded read so a 100 GiB file cannot OOM the CLI before the cap
        # check fires; matches the serving-watcher protocol.
        fs, resolved_path = fsspec.core.url_to_fs(artifact_uri)
        with fs.open(resolved_path, "rb") as fh:
            data = fh.read(read_cap + 1)
    except ImportError as exc:
        # A missing optional fsspec backend (gcsfs, s3fs, adlfs, …) raises
        # ImportError when url_to_fs resolves the scheme.  Surface a targeted
        # install hint so the operator can fix it without deciphering a stack trace.
        artifact_str = artifact_uri
        _SCHEME_EXTRA: dict[str, str] = {
            "gs": "gcs",
            "gcs": "gcs",
            "s3": "s3",
            "s3a": "s3",
            "az": "azure",
            "abfs": "azure",
            "abfss": "azure",
        }
        # artifact_uri has been repaired by _repair_uri, so double-slash URIs
        # are already restored.  Only match "scheme://" here.
        extra = None
        for prefix, extra_name in _SCHEME_EXTRA.items():
            if artifact_str.lower().startswith(f"{prefix}://"):
                extra = extra_name
                break
        if extra:
            hint = f"pip install recotem[{extra}]"
        else:
            hint = "pip install the required fsspec backend for your storage scheme"
        _exit(
            _EXIT_ARTIFACT,
            f"Cannot open artifact '{artifact_uri}': missing optional dependency "
            f"({type(exc).__name__}: {exc}). "
            f"Hint: {hint}",
        )
    except OSError as exc:
        _exit(_EXIT_ARTIFACT, f"Cannot read artifact '{artifact_uri}': {exc}")
    except (MemoryError, RecursionError):
        # Never collapse OOM/recursion into a "read failed" message — the
        # operator needs to see the real cause to size the host correctly.
        raise
    except Exception as exc:  # noqa: BLE001
        # fsspec backends raise SDK-specific exceptions that do not derive
        # from OSError (botocore.NoCredentialsError, gcsfs.HttpError, etc.).
        # Without this branch they would bubble up to typer's default handler
        # and surface as exit 1, breaking the documented exit-code contract.
        _exit(
            _EXIT_ARTIFACT,
            f"Cannot open artifact '{artifact_uri}' ({type(exc).__name__}): {exc}",
        )

    try:
        # Resolve pointer files written by the default ``append_sha`` versioning
        # mode so users can inspect via the recipe's output.path directly.
        data, _resolved = resolve_artifact_pointer(data, resolved_path, fs, read_cap)

        if len(data) > read_cap:
            raise ArtifactError(
                f"artifact size {len(data)} {SIZE_CAP_MSG_MARKER}{read_cap}; refusing to load"
            )

        hdr = parse_header_from_bytes(data, parse_cap)
    except (MemoryError, RecursionError):
        raise
    except Exception as exc:
        code = _map_exception_to_exit(exc)
        _exit(code, f"Artifact parse failed: {exc}")

    _inspect_log = structlog.get_logger(__name__)
    signing_keys_raw = os.environ.get("RECOTEM_SIGNING_KEYS", "").strip()
    if signing_keys_raw and dev_allow_unsigned:
        # Keys are configured; --dev-allow-unsigned has no effect here.
        _inspect_log.warning(
            "dev_allow_unsigned_ignored",
            reason="RECOTEM_SIGNING_KEYS is set; --dev-allow-unsigned is ignored",
        )
    if not signing_keys_raw and dev_allow_unsigned:
        # Same in-memory dev key as run_training / serve dev mode.
        signing_keys_raw = "dev:" + ("0" * 64)
    if signing_keys_raw:
        from recotem.artifact.signing import KeyRing, KeyRingConfigError, verify_hmac

        # Building the KeyRing is reported separately from verifying against it.
        # A malformed RECOTEM_SIGNING_KEYS never reaches verify_hmac -- no HMAC
        # is computed and the artifact is not read past its header -- so the
        # "HMAC verification failed" wording that used to cover this branch
        # announced a verification that did not happen, about an artifact that
        # is intact.  The exit code already said configuration (8, via
        # KeyRingConfigError's ConfigError base); the message contradicted it,
        # and the message is what an operator triaging a red log line reads
        # first.
        try:
            key_ring = KeyRing(signing_keys_raw)
        except (MemoryError, RecursionError):
            raise
        except KeyRingConfigError as exc:
            _exit(
                _map_exception_to_exit(exc),
                f"Cannot build the signing keyring from RECOTEM_SIGNING_KEYS: "
                f"{exc}\n"
                "  The artifact was not verified and was not modified; fix the "
                "environment variable and re-run.",
            )
        try:
            payload_bytes = data[hdr.payload_offset :]
            verify_hmac(
                key_ring,
                hdr.kid,
                hdr.kid.encode("utf-8"),
                hdr.header_data,
                payload_bytes,
                hdr.hmac_digest,
            )
            typer.echo(f"HMAC: OK  (kid={hdr.kid!r})")
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            code = _map_exception_to_exit(exc)
            _exit(code, f"HMAC verification failed: {exc}")
    else:
        # Missing signing keys without --dev-allow-unsigned is a configuration
        # error (exit 8), not an artifact error (exit 5).  CLAUDE.md documents
        # this as _EXIT_CONFIG matching the train side.
        _exit(
            _EXIT_CONFIG,
            f"Cannot verify artifact (kid={hdr.kid!r}): RECOTEM_SIGNING_KEYS is "
            "not set and --dev-allow-unsigned was not passed.\n"
            "  - Set RECOTEM_SIGNING_KEYS=<kid>:<hex64> to verify the HMAC, or\n"
            "  - Pass --dev-allow-unsigned with RECOTEM_ENV=development to skip "
            "verification in a development environment.",
        )

    try:
        header_dict = json.loads(hdr.header_data.decode("utf-8"))
    except (MemoryError, RecursionError):
        raise
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        _exit(_EXIT_ARTIFACT, f"Header JSON parse failed: {exc}")

    typer.echo(json.dumps(header_dict, indent=2))


# ---------------------------------------------------------------------------
# recotem validate
# ---------------------------------------------------------------------------


@app.command()
def validate(
    recipe: Annotated[
        Path,
        typer.Argument(help="Path to the recipe YAML file.", exists=True),
    ],
) -> None:
    """Validate a recipe file and probe data-source connectivity."""
    _configure_logging_from_env()

    try:
        from recotem.recipe.loader import load_recipe

        loaded_recipe = load_recipe(recipe)
        typer.echo(f"Recipe '{loaded_recipe.name}': schema OK")
    except Exception as exc:
        code = _map_exception_to_exit(exc)
        _exit(code, f"Recipe validation failed: {exc}")

    def _check_algorithms() -> list[str]:
        """Resolve ``training.algorithms`` exactly the way ``train`` does.

        ``train`` asks two questions of every entry -- can the alias be
        resolved to a canonical class name, and does irspack export that class
        -- but only after the dataset has been fetched, cleansed and split, so
        a typo in the YAML costs a full data pull before it surfaces.
        ``validate`` is the documented pre-flight gate, so it asks the same two
        questions here, before any source is touched, and it does so by calling
        the same two functions rather than restating the rules: the exit code
        and the message then cannot drift from what ``train`` produces.

        The check lives here and not in ``TrainingConfig``'s model validator
        (where the neighbouring ``per_algorithm_trials`` key check does live)
        because a model validator runs on *every* recipe load, including the
        loads ``recotem serve`` performs -- which would make ``serving/``
        import ``training/`` transitively, the one dependency edge the layering
        forbids.  ``per_algorithm_trials`` escapes that because it returns
        before the import whenever the optional field is unset; an unconditional
        ``algorithms`` check has no such escape.  ``cli.py`` is the module
        allowed to reach into both sub-packages, via a deferred import.
        """
        from recotem.training.algorithms import (
            get_recommender_cls,
            resolve_algorithm_name,
        )

        resolved: list[str] = []
        for alias in loaded_recipe.training.algorithms:
            class_name = resolve_algorithm_name(alias)
            get_recommender_cls(class_name)
            resolved.append(class_name)
        return resolved

    try:
        resolved_algorithms = _check_algorithms()
    except Exception as exc:
        code = _map_exception_to_exit(exc)
        _exit(code, f"Algorithm check failed: {exc}")
    typer.echo(f"Algorithms: OK ({', '.join(resolved_algorithms)})")

    # ``training.storage_path`` for the same reason as ``algorithms`` above:
    # ``train`` only reaches it in ``run_search``, which runs *after* the
    # dataset has been fetched, cleansed and split — so an unopenable study
    # backend costs a full data pull, and on a BigQuery- or SQL-backed recipe a
    # billed scan, before it surfaces.  ``validate`` is the documented
    # pre-flight gate, so it asks the same question here by calling the same
    # function, which is what keeps the message and the exit code from drifting
    # apart.  The check is a pure local import probe: no connection is opened,
    # so this stays as cheap as the other pre-source checks.
    def _check_storage_path() -> str:
        from recotem.training._storage_url import (
            describe_storage_path,
            validate_storage_path,
        )

        path = loaded_recipe.training.storage_path
        validate_storage_path(path)
        # Never echo the value itself: a study URL may carry userinfo, and
        # ``validate`` writes to stdout.  ``describe_storage_path`` returns the
        # dialect and driver only.
        return describe_storage_path(path)

    try:
        storage_desc = _check_storage_path()
    except Exception as exc:
        code = _map_exception_to_exit(exc)
        _exit(code, f"Storage path check failed: {exc}")
    typer.echo(f"Optuna storage: OK ({storage_desc})")

    @contextlib.contextmanager
    def _datasource_layer(what: str) -> Iterator[None]:
        """Report an unexpected datasource-layer failure the way ``train`` does.

        ``train`` wraps anything unrecognised coming out of the datasource path
        as ``DataSourceError(f"Data fetch failed: {exc}")`` (``pipeline.py``),
        which the CLI maps to exit 3.  ``validate`` used to map the raw
        exception instead, and a raw exception usually has no mapping — so the
        two commands reported *different exit codes for the identical failure*.
        Measured: a plugin whose ``__init__`` raises ``ImportError`` (the exact
        case ``plugin-authoring.md`` tells authors to guard against) gave
        ``train`` 3 and ``validate`` **1**.

        Exit 1 is ``_EXIT_UNKNOWN`` — "unhandled / unmapped exception" — so a
        pre-flight failure that ``train`` classifies correctly was reaching
        supervisors and CI as an internal error of ``recotem`` itself.  That is
        the drift this module's own ``_check_algorithms`` docstring warns
        about: validate must ask the same question *and get the same answer*.

        ``DataSourceError`` and every other already-mapped domain error pass
        through untouched.  ``from exc`` is load-bearing: it preserves the
        ``__cause__`` chain that ``_map_exception_to_exit`` walks for
        ``HttpFetchError``, so a plugin probe refused by the SSRF guard still
        reports 7 rather than being flattened to 3.  ``MemoryError`` and
        ``RecursionError`` propagate unwrapped, matching the OOM policy the
        rest of the codebase follows.
        """
        from recotem.datasource.base import DataSourceError

        try:
            yield
        except DataSourceError:
            raise
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            raise DataSourceError(f"{what} failed: {exc}") from exc

    def _probe_source(source_cfg: Any, where: str) -> tuple[Any, str]:
        from recotem.datasource.registry import get_source_class

        type_name = getattr(source_cfg, "type", None)
        if type_name is None:
            raise RuntimeError(f"{where} is missing the 'type' discriminator.")

        source_cls = get_source_class(type_name)
        # Instantiate the source.  Plugins defer optional-dependency
        # imports to __init__, so this catches missing extras (e.g.
        # google-cloud-bigquery) and config / Config-class mismatches.
        # We do NOT call .fetch() here — full data loads can be
        # expensive (BigQuery scans, large CSV reads).
        with _datasource_layer("DataSource construction"):
            source = source_cls(source_cfg)

        # Optional connectivity probe — plugin-authoring.md documents
        # this hook.  Built-ins implement it; third-party plugins may
        # opt in.
        probe = getattr(source, "probe", None)
        if callable(probe):
            with _datasource_layer("DataSource probe"):
                probe()
                report = getattr(source, "probe_report", None)
                lines = list(report(where)) if callable(report) else []
            typer.echo(f"DataSource: probe OK ({type_name}) [{where}]")
            for line in lines:
                typer.echo(line)
        else:
            typer.echo(
                f"DataSource: extras OK ({type_name}, no probe defined) [{where}]"
            )
        return source, str(type_name)

    def _check_schema_columns(source: Any, type_name: str, where: str) -> None:
        """Report whether the recipe's ``schema:`` columns exist in the source.

        ``train`` rejects a recipe naming a column the data does not have with
        a ``DataSourceError`` (exit 3).  ``validate`` is documented as the
        pre-flight gate for exactly that class of mistake, so it asks the same
        question wherever the source can answer it cheaply — a CSV header row,
        a Parquet footer schema.  Query-shaped sources (bigquery / sql) and
        third-party plugins cannot answer without running the query, so the
        line says the check was skipped rather than implying it passed.
        """
        from recotem.datasource.base import FetchContext

        probe_columns = getattr(source, "probe_columns", None)
        if not callable(probe_columns):
            typer.echo(
                f"Schema columns: not checked ({type_name} has no header-only "
                f"column probe; verified at train time) [{where}]"
            )
            return

        ctx = FetchContext(
            recipe_name=loaded_recipe.name,
            run_id="validate",
            extra={
                "user_column": loaded_recipe.schema_.user_column,
                "item_column": loaded_recipe.schema_.item_column,
                "time_column": loaded_recipe.schema_.time_column,
                "weight_column": loaded_recipe.schema_.weight_column,
            },
        )
        with _datasource_layer("Schema column probe"):
            has_columns = probe_columns(ctx)
        if has_columns:
            typer.echo(f"Schema columns: OK ({type_name}) [{where}]")
        else:
            typer.echo(
                f"Schema columns: not checked ({type_name} cannot list columns "
                f"without a full fetch) [{where}]"
            )

    # (source_cfg, where, is_interaction_source) triples to probe: the
    # top-level source plus any configured feature-side sources.  ``where`` is
    # carried by the *caller* (this loop), not by mutating the exception's
    # .args in place -- some exception types (e.g. pydantic_core.
    # ValidationError) implement __str__ in Rust and ignore .args entirely,
    # which would silently drop the ``where`` tag.  Building the message here
    # works for any exception type from any plugin, regardless of its __str__.
    #
    # Only the interaction source carries the ``schema:`` columns.  Feature
    # tables legitimately do not (``training/features.py`` passes an empty
    # ``ctx.extra`` for the same reason), so the flag keeps the column check
    # off them.
    sources: list[tuple[Any, str, bool]] = [(loaded_recipe.source, "source", True)]
    if loaded_recipe.features is not None:
        for side_name in ("item", "user"):
            side = getattr(loaded_recipe.features, side_name)
            if side is not None:
                sources.append((side.source, f"features.{side_name}.source", False))

    for source_cfg, where, is_interaction_source in sources:
        try:
            source, type_name = _probe_source(source_cfg, where)
        except Exception as exc:
            code = _map_exception_to_exit(exc)
            _exit(code, f"DataSource probe failed [{where}]: {exc}")

        if not is_interaction_source:
            continue
        try:
            _check_schema_columns(source, type_name, where)
        except Exception as exc:
            code = _map_exception_to_exit(exc)
            _exit(code, f"Schema column check failed [{where}]: {exc}")

    # `item_metadata:` is not a DataSource, so the loop above never saw it.
    # Left unchecked it is the one block that can be wrong in a recipe that
    # validates AND trains to a signed artifact with exit 0 -- the failure
    # first appears when `serve` starts and the recipe does not load, or,
    # worse, on a hot-swap in production, where the previous model keeps
    # serving and the only signal is /v1/health going degraded.
    #
    # This deliberately calls the SAME loader serving uses rather than a
    # cheaper header-only check. A second, independent notion of "valid
    # metadata" is exactly how validate and serve came to disagree in the
    # first place; sharing the code means they cannot. The cost is that this
    # one check does read the file, unlike the interaction-source probes above
    # -- which is why the output says so.
    if loaded_recipe.item_metadata is not None:
        meta = loaded_recipe.item_metadata
        try:
            from recotem.metadata.loader import load_item_metadata

            frame = load_item_metadata(
                meta,
                list(meta.fields),
                on_field_missing=meta.on_field_missing,
                recipe_name=loaded_recipe.name,
            )
        except Exception as exc:
            code = _map_exception_to_exit(exc)
            # `load_item_metadata` reports a missing `item_id_column` or a
            # missing `fields` entry as a bare ValueError, and its own
            # MetadataError subclasses ValueError -- neither is in the global
            # mapper, so both would land on _EXIT_UNKNOWN (1), which CLAUDE.md
            # reserves for genuinely unmapped exceptions and which supervisors
            # read as a crash.  These are ordinary structural data problems,
            # the same family as the missing-column failures the interaction
            # source reports as 3.
            #
            # Narrowed to the _EXIT_UNKNOWN case so the global mapper still
            # wins where it has an answer -- in particular an `http://`
            # metadata path whose fetch fails chains an HttpFetchError and
            # keeps exit 7, which CronJob retry logic treats as transient.
            # Mapping ValueError globally instead would be far too broad.
            if code == _EXIT_UNKNOWN and isinstance(exc, ValueError):
                code = _EXIT_DATASOURCE
            _exit(code, f"Item metadata check failed [item_metadata]: {exc}")
        typer.echo(
            f"Item metadata: OK ({meta.type}, {len(frame)} rows, "
            f"fields {sorted(meta.fields)}) [item_metadata]"
        )

    typer.echo("Validation passed.")


# ---------------------------------------------------------------------------
# recotem schema
# ---------------------------------------------------------------------------


@app.command()
def schema() -> None:
    """Emit the JSON Schema for the Recipe model (for IDE integration).

    ``Recipe.source`` is declared as ``Any`` to break the circular import
    between recipe/models.py and datasource/registry.py, so a naive
    ``Recipe.model_json_schema()`` would emit an empty ``{"title": "Source"}``
    object — useless for IDE autocompletion.  This command rebuilds the
    schema against a runtime subclass whose ``source`` field is the
    discriminated union of every registered DataSource ``Config`` (see
    ``build_source_config_union()``), so CSV / Parquet / BigQuery /
    plugin-provided sources all appear with their full field definitions.
    """
    # Configure logging first so that ``datasource_plugin_registered`` debug
    # lines emitted during plugin discovery are filtered to INFO+ and do not
    # contaminate the JSON schema written to stdout.
    _configure_logging_from_env()

    try:
        from pydantic import create_model

        from recotem.datasource.registry import build_source_config_union
        from recotem.recipe.models import FeaturesConfig, FeatureSideConfig, Recipe

        source_union = build_source_config_union()

        # ``create_model(__base__=X)`` can only override fields declared
        # directly on X — it cannot reach into a nested model's fields.  Both
        # ``FeatureSideConfig.source`` and ``Recipe.source`` are typed ``Any``
        # for the same circular-import reason (the union is built dynamically
        # from entry points), so the nesting has to be rebuilt bottom-up:
        # FeatureSideConfig first, then FeaturesConfig referencing the
        # rebuilt side config, then Recipe referencing both the top-level
        # union and the rebuilt features config.
        schema_side = create_model(
            "FeatureSideConfig",
            __base__=FeatureSideConfig,
            source=(source_union, ...),
        )
        schema_features = create_model(
            "FeaturesConfig",
            __base__=FeaturesConfig,
            item=(schema_side | None, None),
            user=(schema_side | None, None),
        )
        schema_recipe = create_model(
            "Recipe",
            __base__=Recipe,
            source=(source_union, ...),
            features=(schema_features | None, None),
        )
        # Declare the dialect explicitly: this command exists to feed editors,
        # and a JSON Schema document without ``$schema`` leaves them guessing
        # which draft's keywords apply.  Read from pydantic rather than
        # hard-coded so the emitted dialect cannot drift from the one that
        # actually generated the document.
        from pydantic.json_schema import GenerateJsonSchema

        schema_dict = {
            "$schema": GenerateJsonSchema.schema_dialect,
            **schema_recipe.model_json_schema(),
        }
        typer.echo(json.dumps(schema_dict, indent=2))
    except Exception as exc:
        code = _map_exception_to_exit(exc)
        _exit(code, f"Schema generation failed: {exc}")


# ---------------------------------------------------------------------------
# recotem keygen
# ---------------------------------------------------------------------------


@app.command()
def keygen(
    kid: Annotated[
        str | None,
        typer.Option(
            "--kid", help="Key identifier (default: auto-generated UUID prefix)."
        ),
    ] = None,
    key_type: Annotated[
        str,
        typer.Option(
            "--type",
            help="Key type: 'signing' (HMAC key) or 'api' (API key).",
        ),
    ] = "signing",
) -> None:
    """Generate a signing or API key and print the (kid, plaintext, hash) triple.

    For signing keys:  plaintext is a 64-char hex string (32 raw bytes).
                       env_entry format: RECOTEM_SIGNING_KEYS=<kid>:<hex64>
    For API keys:      plaintext is a 43-char base64url string (32 raw bytes).
                       hash format: deterministic scrypt(N=2, r=8, p=1, dklen=32,
                       salt=b"recotem.api-key.v1") of the plaintext as
                       64-char hex.  The wire prefix remains ``sha256:``
                       — it identifies the digest family / 32-byte hex
                       digest, not the construction.
                       env_entry format: RECOTEM_API_KEYS=<kid>:sha256:<hex64>
    """
    if key_type not in ("signing", "api"):
        _exit(_EXIT_CONFIG, f"--type must be 'signing' or 'api', got {key_type!r}.")

    if kid is None:
        kid = str(uuid.uuid4())[:8]

    raw_bytes = os.urandom(32)

    if key_type == "signing":
        plaintext = raw_bytes.hex()
        # Fingerprint matches KeyRing.fingerprint semantics: sha256(key_bytes)[:8].
        # Use this value to correlate with the /security.posture log line — it is
        # NOT the value that goes into RECOTEM_SIGNING_KEYS (the raw hex is).
        fingerprint = hashlib.sha256(raw_bytes).hexdigest()[:8]
        typer.echo(f"kid={kid}")
        typer.echo(f"plaintext={plaintext}")
        typer.echo(
            f"fingerprint={fingerprint}  # matches /security.posture log; NOT for config"
        )
        typer.echo(f"env_entry=RECOTEM_SIGNING_KEYS={kid}:{plaintext}")
    else:
        from recotem.serving.auth import _hash_api_key  # noqa: PLC0415

        plaintext = base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")
        hex_hash = _hash_api_key(plaintext)
        typer.echo(f"kid={kid}")
        typer.echo(f"plaintext={plaintext}")
        typer.echo(f"hash=sha256:{hex_hash}")
        typer.echo(f"env_entry=RECOTEM_API_KEYS={kid}:sha256:{hex_hash}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _configure_logging_from_env() -> None:
    """Configure structlog from RECOTEM_LOG_FORMAT (best-effort).

    Failures are silenced so that a misconfigured logging backend never
    prevents the CLI from running.  ImportError / OSError (e.g. a missing
    optional structlog renderer dependency, or a read-only log file) are
    swallowed quietly.  Any other unexpected exception is printed to stderr
    as a one-liner so operators can diagnose it without a traceback wall.
    """
    import sys  # noqa: PLC0415

    try:
        try:
            from recotem.logging import configure_logging  # noqa: PLC0415

            fmt = os.environ.get("RECOTEM_LOG_FORMAT", "auto").strip().lower()
            configure_logging(fmt)
        except (ImportError, OSError):
            # Missing optional dependency or unreadable log sink — safe to ignore.
            pass
    except Exception as exc:  # noqa: BLE001
        # Unexpected failure: surface as a single stderr line so operators can
        # diagnose it, but do not abort the CLI invocation.
        print(
            f"[recotem] log config failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )


def _check_dev_env(flag: str) -> None:
    """Exit with EXIT_CONFIG (8) if RECOTEM_ENV is not 'development'.

    Per the documented exit-code table, environment-gated flag misuse is a
    configuration error (8), not a recipe error (2).  Sibling guards in the
    code-base for "signing keys missing without --dev-allow-unsigned" exit
    with the same code, so CronJob retry logic can branch on a single value.
    """
    env = os.environ.get("RECOTEM_ENV", "").strip().lower()
    if env != "development":
        _exit(
            _EXIT_CONFIG,
            f"{flag} requires RECOTEM_ENV=development. "
            f"Current RECOTEM_ENV={os.environ.get('RECOTEM_ENV', '')!r}.",
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app()
