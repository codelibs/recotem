"""FastAPI application factory for the Recotem serving layer.

``create_app(serve_config)`` is the single entry point.  It:
1. Validates security posture flags.
2. Emits the canonical ``security.posture`` log line.
3. Loads all recipes from ``serve_config.recipes_dir``.
4. Attempts initial artifact load for each recipe.
5. Builds the ``ModelRegistry``.
6. Registers FastAPI middlewares (TrustedHost, CORS).
7. Registers routes (via ``make_router`` mounted at ``/v1``).
8. Wires the app lifespan to start the ``ArtifactWatcher`` and stop it
   gracefully on shutdown.

Notes:
- ``serve_config.recipes_dir`` is injected by the CLI before calling this
  function (it is not an env var).
- The ``KeyRing`` is built here from ``serve_config.signing_keys_raw``.  If
  that string is empty and ``dev_allow_unsigned`` is False, startup fails.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import structlog
import structlog.contextvars
from fastapi import FastAPI, Request
from fastapi.exceptions import HTTPException, RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from recotem._artifact_identity import (
    check_artifact_recipe_hash,
    check_artifact_recipe_name,
)
from recotem._features import (
    check_artifact_feature_state,
    check_artifact_feature_version,
)
from recotem._irspack_compat import check_artifact_irspack_version
from recotem._log_safe import escape_control_chars
from recotem.artifact.format import (
    SIZE_CAP_MSG_MARKER,
    ArtifactError,
    parse_header_from_bytes,
)
from recotem.artifact.signing import KeyRing, unpickle_payload, verify_hmac
from recotem.config import ConfigError, ServeConfig, get_max_body_bytes
from recotem.recipe.errors import format_recipe_load_failure
from recotem.recipe.loader import load_recipes_directory_lenient
from recotem.serving import metrics as _metrics
from recotem.serving._header_utils import extract_algorithms, normalize_config_digest
from recotem.serving._naming import dedup_stub_name
from recotem.serving.registry import ModelEntry, ModelRegistry
from recotem.serving.routes import make_router
from recotem.serving.watcher import (
    ArtifactWatcher,
    build_initial_states,
    load_metadata,
    read_artifact_bytes,
    sha256_bytes,
    stat_marker,
)
from recotem.version import __version__

logger = structlog.get_logger(__name__)

# Allowed characters and length for echoing a client-supplied X-Request-ID.
# 128 chars matches common tracing-vendor IDs (e.g. W3C traceparent excluding
# hyphens, Datadog dd-trace UUIDs).
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")

# Pattern matching v1 inference verbs on the request path.  Used by the
# RequestValidationError handler to record a ``validation_error`` metric for
# the appropriate (recipe, verb) tuple when 422 is returned for a malformed
# inference body. The name character class must mirror the recipe-name
# regex in ``recotem.recipe.models`` so a YAML recipe whose name starts with
# ``_`` or ``-`` still produces (recipe, verb)-labelled validation_error
# metrics rather than falling through to the unlabelled path.
_V1_VERB_PATH_RE = re.compile(
    r"^/v1/recipes/(?P<name>[A-Za-z0-9_-]{1,64}):"
    r"(?P<verb>recommend|recommend-related|batch-recommend|batch-recommend-related)$"
)

# Default ``detail`` strings used by the HTTPException handler when callers
# raise ``HTTPException(detail={...})`` with a dict that omits a ``detail``
# key.  Keeps the response body well-formed (every error body has a string
# ``detail`` field) even if a handler forgets to set one.
_DEFAULT_DETAIL_FOR: dict[int, str] = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    422: "Unprocessable Entity",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


# ---------------------------------------------------------------------------
# Request-ID middleware
# ---------------------------------------------------------------------------


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Attach a request-scoped ID to every response.

    - Reads ``X-Request-ID`` from the incoming request.  If the value passes
      the allow-list (``[A-Za-z0-9_-]``, 1–128 chars) it is echoed back
      verbatim; otherwise a server-generated 12-hex-char ID is used.
    - Binds ``request_id`` into structlog's context-var store so all log
      records emitted during the request carry the ID automatically.
    - Writes ``X-Request-ID`` onto the response regardless of status code,
      including 404/503 responses raised via ``HTTPException``.
    - Stores the resolved ID on ``request.state.request_id`` so handlers that
      need explicit access can read it without re-parsing the header.
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        raw = request.headers.get("x-request-id", "")
        if _REQUEST_ID_RE.match(raw):
            request_id = raw
        else:
            request_id = uuid.uuid4().hex[:12]

        request.state.request_id = request_id
        structlog.contextvars.bind_contextvars(request_id=request_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            structlog.contextvars.unbind_contextvars("request_id")


# ---------------------------------------------------------------------------
# Request-body size cap middleware
# ---------------------------------------------------------------------------


async def _noop_receive() -> Message:  # pragma: no cover - Response never calls it
    return {"type": "http.request", "body": b"", "more_body": False}


class BodySizeLimitMiddleware:
    """Pure ASGI middleware capping the REQUEST body at ``max_body_bytes``.

    Starlette buffers and JSON-parses the whole request body before pydantic
    validation runs, so without this an authenticated client can make the
    process allocate a multi-GB body. Enforced at two points:

    - A declared ``Content-Length`` above the cap is rejected outright, before
      any body byte is read.
    - Bodies with no ``Content-Length`` (chunked / streamed) are counted as
      they arrive by wrapping ``receive``; the cap fires the moment the running
      total crosses it, so omitting the header cannot bypass the limit.

    Only REQUEST bodies are bounded: the ``send`` side is untouched on the
    normal path, so streaming large RESPONSES is unaffected. Written as a pure
    ASGI middleware (not ``BaseHTTPMiddleware``) because the running-count guard
    needs to wrap ``receive`` itself.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = _declared_content_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            await self._send_too_large(scope, send)
            return

        received = 0
        overflowed = False
        response_started = False

        async def rcv() -> Message:
            nonlocal received, overflowed
            if overflowed:
                # Already over the cap: stop draining the oversized stream and
                # tell the inner app the client is gone so it unwinds.
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    overflowed = True
                    return {"type": "http.disconnect"}
            return message

        async def snd(message: Message) -> None:
            nonlocal response_started
            if overflowed:
                # We own the response once the cap is breached; swallow whatever
                # the inner app emits and reply 413 exactly once.
                if not response_started:
                    response_started = True
                    await self._send_too_large(scope, send)
                return
            await send(message)

        try:
            await self.app(scope, rcv, snd)
        except (MemoryError, RecursionError):
            # Never absorbed, even on the overflow path. These say the process
            # is in a bad state, not that our injected disconnect unwound the
            # inner app, and turning one into a tidy 413 would hide a fault the
            # operator must see. Re-raising them ahead of the broad clause below
            # is what every other broad handler in this package does.
            raise
        except Exception:
            # The inner app may raise ClientDisconnect (or similar) because we
            # injected http.disconnect after the cap was hit. That is a
            # consequence of our own guard, not a real error, so absorb it and
            # emit the 413. Anything raised without an overflow is a genuine
            # error and must propagate.
            if not overflowed:
                raise
        if overflowed and not response_started:
            response_started = True
            await self._send_too_large(scope, send)

    async def _send_too_large(self, scope: Scope, send: Send) -> None:
        response = JSONResponse(
            status_code=413,
            content={
                "detail": (
                    "Request body exceeds the "
                    f"{self.max_body_bytes}-byte limit (RECOTEM_MAX_BODY_BYTES)"
                ),
                "code": "PAYLOAD_TOO_LARGE",
            },
        )
        await response(scope, _noop_receive, send)


def _declared_content_length(scope: Scope) -> int | None:
    """Return the request's ``Content-Length`` as an int, or None if absent/bad."""
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------


def create_app(serve_config: ServeConfig) -> FastAPI:
    """Create and configure the FastAPI application.

    Parameters
    ----------
    serve_config:
        Fully populated ServeConfig.  The caller (CLI serve command) must
        have set ``serve_config.recipes_dir`` before calling this function.

    Returns
    -------
    FastAPI
        Configured application, ready for uvicorn.

    Raises
    ------
    ConfigError
        If security posture rules are violated or signing keys are missing
        and dev_allow_unsigned is False.
    """
    # 1. Validate unsafe flags.
    try:
        serve_config.validate_insecure_flags()
    except Exception:
        # Emit security.posture before propagating so SIEM rules fire even
        # when the flag validation rejects the configuration.
        _emit_security_posture(serve_config, None)
        raise

    # 2. Enforce host binding based on auth posture.
    serve_config.apply_auth_posture()

    # 3. Build KeyRing (or None for dev-unsigned path).
    # Always emit security.posture even when key-ring construction fails so
    # SIEM rules that look for the posture event still fire and operators see
    # the status in the log before the ConfigError propagates.
    _key_ring_build_exc: Exception | None = None
    key_ring: KeyRing | None = None
    _key_ring_status: str | None = None
    try:
        key_ring = _build_key_ring(serve_config)
    except Exception as _exc:
        _key_ring_build_exc = _exc
        # Distinguish "keys not configured" (missing) from "keys provided but
        # construction failed" (construction_failed).  The former is a routine
        # operator configuration omission; the latter is a programming error or
        # corrupt key material that warrants a different alert.
        if not serve_config.signing_keys_raw and not serve_config.dev_allow_unsigned:
            _key_ring_status = "missing"
        else:
            _key_ring_status = "construction_failed"
            logger.exception(
                "signing_key_construction_failed",
                error=str(_exc),
            )

    # 4. Emit security.posture log line (always, even on key-ring failure).
    _emit_security_posture(serve_config, key_ring, key_ring_status=_key_ring_status)

    if _key_ring_build_exc is not None:
        raise _key_ring_build_exc

    # 5. Load recipes directory.
    recipes_dir_str: str = serve_config.recipes_dir
    if not recipes_dir_str:
        raise ValueError(
            "serve_config.recipes_dir must be set before calling create_app()"
        )
    recipes_dir = Path(recipes_dir_str).resolve()

    # Use lenient loader so a single broken YAML does not abort serve startup.
    # Failed files are inserted as stubs (loaded=False) so /health surfaces them.
    lenient_results = load_recipes_directory_lenient(recipes_dir)

    # Separate successfully-parsed recipes from YAML-parse failures.
    recipes = []
    yaml_failed_stubs: list[ModelEntry] = []
    # Maps stub_name → yaml_path for preseed_yaml_path calls after watcher init.
    yaml_failed_stub_paths: dict[str, Path] = {}
    _yaml_names_seen: dict[str, str] = {}  # name → filename for duplicate tracking

    for yaml_path, recipe, exc in lenient_results:
        if recipe is None:
            # Recipe unusable — insert stub keyed by file stem so /health
            # surfaces the problem.  File stem is the only available identifier
            # (recipe.name is unknown).
            stem = yaml_path.stem
            # Guard against duplicate stems in edge cases (two files whose stems
            # collide after the recipe name cannot be read).
            stub_name = dedup_stub_name(stem, lambda n: n in _yaml_names_seen)
            _yaml_names_seen[stub_name] = yaml_path.name
            yaml_failed_stub_paths[stub_name] = yaml_path
            # ``category`` distinguishes a syntax error from a schema
            # violation in the structured log; the event name is left alone
            # because operators alert on it.
            logger.warning(
                "recipe_yaml_parse_failed_at_startup",
                file=yaml_path.name,
                name=stub_name,
                category=getattr(exc, "category", "unknown"),
                error=str(exc),
            )
            yaml_failed_stubs.append(
                ModelEntry(
                    name=stub_name,
                    recommender=None,
                    header={},
                    kid="",
                    metadata_df=None,
                    last_load_error=format_recipe_load_failure(exc, path=yaml_path),
                    artifact_path="",
                    loaded=False,
                    skipped=True,
                )
            )
        else:
            _yaml_names_seen[recipe.name] = yaml_path.name
            recipes.append(recipe)

    # 6. Build registry and attempt initial artifact loads.
    #
    # Spec contract: every recipe found on disk must appear in /health.
    # On successful load we insert a fully populated ModelEntry; on failure
    # we still insert a stub (loaded=False, last_load_error=<reason>) so
    # /health returns degraded and operators can see which recipes are not
    # serving.  The v1 inference endpoints check ``entry.loaded`` and return
    # 503 for stubs.
    #
    # Loads are parallelised via a ThreadPoolExecutor so startup time is
    # bounded by the slowest single artifact rather than the sum of all
    # artifact load times.  Parallelism is configurable via
    # RECOTEM_STARTUP_PARALLELISM (clamped [1, 32]; default min(N, 8)).
    registry = ModelRegistry()
    loaded_entries: dict[str, ModelEntry] = {}

    # Register YAML-parse-failed stubs first so they appear in /health.
    for stub in yaml_failed_stubs:
        registry.replace(stub.name, stub)
        _metrics.inc_artifact_load_failure(stub.name, reason="yaml")
        _metrics.set_model_loaded(stub.name, False)

    n_recipes = len(recipes)
    if serve_config.startup_parallelism <= 0:
        # Sentinel: derive default from recipe count, capped at 8.
        max_workers = min(n_recipes, 8) if n_recipes > 0 else 1
    else:
        max_workers = serve_config.startup_parallelism

    _startup_t0 = time.perf_counter()

    n_yaml_failed = len(yaml_failed_stubs)
    if n_recipes == 0:
        if n_yaml_failed == 0:
            # No recipe file at all was found.  This is a delivery mistake --
            # a ConfigMap whose keys are not ``*.yaml``, an objectStore sync
            # container that exited 0 having copied nothing, an empty PVC --
            # and it is otherwise invisible: every request answers 404 while
            # nothing in the log says why.  ``/v1/health/ready`` answers 503
            # for the same reason, which keeps the pod out of the Service.
            logger.warning(
                "recipes_directory_empty",
                recipes_dir=str(recipes_dir),
                detail=(
                    "no *.yaml recipe files found; serve has nothing to "
                    "register and will report unready"
                ),
            )
        # Nothing to load; emit the summary immediately.
        logger.info(
            "startup_artifact_load_complete",
            total_recipes=n_yaml_failed,
            succeeded=0,
            failed=n_yaml_failed,
            wall_seconds=0.0,
            max_workers=max_workers,
        )
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_recipe = {
                executor.submit(
                    _try_load_artifact, recipe, key_ring, serve_config
                ): recipe
                for recipe in recipes
            }
            # executor.shutdown(wait=True) is called on __exit__; we consume
            # results as they complete so we can register entries promptly
            # even if one recipe is slow.
            for future in as_completed(future_to_recipe):
                recipe = future_to_recipe[future]
                # _try_load_artifact never raises (it catches internally and
                # returns a stub), but guard defensively.
                try:
                    entry, load_reason = future.result()
                except Exception as exc:  # pragma: no cover — defensive only
                    logger.error(
                        "recipe_load_future_error",
                        name=recipe.name,
                        error=str(exc),
                        exc_info=True,
                    )
                    _metrics.inc_artifact_load_failure(recipe.name, reason="unexpected")
                    entry = _failed_entry(recipe, f"unexpected error: {exc}")
                    load_reason = "unexpected"

                registry.replace(recipe.name, entry)
                _metrics.set_model_loaded(recipe.name, entry.loaded)
                if entry.loaded:
                    loaded_entries[recipe.name] = entry
                else:
                    _metrics.inc_artifact_load_failure(recipe.name, reason=load_reason)
                    logger.warning(
                        "recipe_not_loaded_at_startup",
                        name=recipe.name,
                        error=entry.last_load_error,
                        reason=load_reason,
                    )

        _wall_seconds = time.perf_counter() - _startup_t0
        _total = n_recipes + n_yaml_failed
        logger.info(
            "startup_artifact_load_complete",
            total_recipes=_total,
            succeeded=len(loaded_entries),
            failed=_total - len(loaded_entries),
            wall_seconds=round(_wall_seconds, 3),
            max_workers=max_workers,
        )

    _metrics.set_active_recipes(registry.loaded_count())

    # Build watcher initial states — captures mtime/sha to avoid re-load on
    # first tick (spec: "capture initial mtime/sha inside the watcher's own
    # state right when it starts").
    initial_states = build_initial_states(recipes, loaded_entries)

    # 7. Lifespan manages the watcher thread.
    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[type-arg]
        watcher = ArtifactWatcher(
            registry=registry,
            recipes_dir=recipes_dir,
            serve_config=serve_config,
            key_ring=key_ring,
            initial_states=initial_states,
        )
        # Pre-seed the watcher's _yaml_path_to_name with startup-failed stubs
        # so that the first rescan can look up the stub_name by yaml_path (I-9).
        for _stub_name, _stub_yaml_path in yaml_failed_stub_paths.items():
            watcher.preseed_yaml_path(_stub_yaml_path, _stub_name)
        watcher.start()

        banner_task = None
        if serve_config.insecure_no_auth or serve_config.dev_allow_unsigned:
            import asyncio

            _warn_interval = 60 if (serve_config.env or "").lower() == "test" else 300

            # Emit at most one combined banner per interval regardless of
            # how many insecure flags are set (M5: prevent double-fire when
            # both --insecure-no-auth and --dev-allow-unsigned are active).
            _do_insecure = serve_config.insecure_no_auth
            _do_unsigned = serve_config.dev_allow_unsigned

            async def _warn_loop() -> None:
                while True:
                    await asyncio.sleep(_warn_interval)
                    if _do_insecure:
                        _emit_insecure_banner(serve_config)
                    if _do_unsigned:
                        _emit_dev_unsigned_banner(serve_config)

            banner_task = asyncio.create_task(_warn_loop())

        yield

        watcher.stop()
        # Join with a bounded timeout so we don't block process shutdown if
        # the watcher is wedged inside an fsspec call.  The watcher is a
        # daemon thread, so the process can still exit if join() times out;
        # the timeout exists to give in-flight stat/read calls a chance to
        # finish cleanly before the host tears down their underlying sockets.
        watcher_join_timeout = max(1.0, min(5.0, float(serve_config.drain_seconds)))
        watcher.join(timeout=watcher_join_timeout)
        if watcher.is_alive():
            logger.warning(
                "artifact_watcher_join_timeout",
                timeout=watcher_join_timeout,
            )
        if banner_task is not None:
            import asyncio

            banner_task.cancel()
            try:
                await banner_task
            except asyncio.CancelledError:
                pass
        logger.info(
            "serve_shutdown",
            drain_seconds=serve_config.drain_seconds,
        )

    # 8. Build app.
    # Fail-secure: OpenAPI UI is disabled unless the environment is explicitly
    # set to a known development value.  An unset (production) environment must
    # never expose /docs to avoid accidental schema disclosure.
    _dev_envs = {"development", "dev", "test"}
    _is_dev = (serve_config.env or "").lower() in _dev_envs
    _docs_url = "/docs" if _is_dev else None
    _redoc_url = "/redoc" if _is_dev else None
    _openapi_url = "/openapi.json" if _is_dev else None

    app = FastAPI(
        title="Recotem Inference API",
        version=__version__,
        lifespan=lifespan,
        docs_url=_docs_url,
        redoc_url=_redoc_url,
        openapi_url=_openapi_url,
    )

    # 9a. Flat-body HTTPException handler.
    # Handlers raise ``HTTPException(detail={"detail": "...", "code": "..."})``
    # so callers can attach a machine-readable code alongside the human
    # message.  FastAPI's default would wrap that into
    # ``{"detail": {"detail": "...", "code": "..."}}`` (double-detail).  We
    # flatten dict-shaped details to the top level so the response body is
    # a single flat object — ``{"detail": "...", "code": "..."}`` — while
    # string-shaped details fall through to FastAPI's default shape.
    @app.exception_handler(HTTPException)
    async def _http_exception_handler(
        request: Request, exc: HTTPException
    ) -> JSONResponse:
        headers = getattr(exc, "headers", None)
        if isinstance(exc.detail, dict):
            content: dict[str, Any] = dict(exc.detail)
            # Defensive: if a handler raised HTTPException(detail={...})
            # without including a "detail" key, fill in a sensible default
            # so the response body always has a string ``detail`` field.
            content.setdefault(
                "detail", _DEFAULT_DETAIL_FOR.get(exc.status_code, "Error")
            )
        else:
            content = {"detail": exc.detail}
        return JSONResponse(
            status_code=exc.status_code,
            content=content,
            headers=headers,
        )

    # 9b. Flat-body RequestValidationError handler.
    # FastAPI's default 422 body is ``{"detail": [errors...]}`` which clashes
    # with our flat error shape.  Wrap it in our standard ``{"detail",
    # "code", "errors"}`` envelope, and record a ``validation_error`` metric
    # for the matching (recipe, verb) tuple when the request path is a v1
    # inference verb.  If the path does not match (e.g. /v1/recipes listing
    # with bad query), the metric is skipped but the 422 body is still
    # returned.
    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        match = _V1_VERB_PATH_RE.match(request.url.path)
        if match is not None:
            # Same bound as the router's _request_metrics: the name here comes
            # from the request path and is only shape-checked by the regex, so
            # an unregistered one must not become a Prometheus label of its
            # own.  See recotem.serving.metrics.UNKNOWN_RECIPE_LABEL.
            _name = match.group("name")
            _metrics.record_v1_request(
                recipe=(
                    _name
                    if registry.get(_name) is not None
                    else _metrics.UNKNOWN_RECIPE_LABEL
                ),
                verb=match.group("verb"),
                status="validation_error",
                latency_seconds=0.0,
            )
        else:
            _metrics.inc_validation_error_outside_verb()
        # Include request_id so 422 responses are correlatable with the
        # X-Request-ID header set by RequestIDMiddleware.  If the middleware
        # was bypassed (e.g. in a stripped-down test app), fall back to "".
        request_id = getattr(request.state, "request_id", "")
        sanitized_errors = [
            {k: v for k, v in err.items() if k not in ("input", "ctx")}
            for err in exc.errors()
        ]
        # Always emit a structured WARN log so non-v1-verb paths (e.g. a
        # malformed query string on ``/v1/recipes``) still produce an
        # operational signal — the v1 metric counter only covers paths that
        # match _V1_VERB_PATH_RE.  Include the sanitised errors so operators
        # can grep by request_id and see which field failed without raw input.
        logger.warning(
            "validation_failed",
            path=escape_control_chars(request.url.path),
            method=request.method,
            request_id=request_id,
            error_count=len(sanitized_errors),
            matched_v1_verb=match is not None,
            errors=sanitized_errors,
        )
        return JSONResponse(
            status_code=422,
            content={
                "request_id": request_id,
                "detail": "Request validation failed",
                "code": "VALIDATION_ERROR",
                "errors": sanitized_errors,
            },
        )

    # 9c. Structured exception handler for unhandled non-HTTP exceptions.
    # FastAPI's default 500 response is a plain text "Internal Server Error"
    # string which leaks no details.  We register our own handler to ensure
    # the response is JSON-formatted with a stable structure that clients can
    # parse, while still NOT leaking stack traces.
    # Note: Starlette dispatches HTTPException to its dedicated handler first
    # so we never receive HTTPException here — no isinstance guard needed.
    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        # Starlette's ServerErrorMiddleware sits OUTSIDE RequestIDMiddleware,
        # so the middleware's normal X-Request-ID injection does not run for
        # 500 responses produced here.  Read the value our middleware already
        # stashed on ``request.state`` and re-attach it so every error
        # response — including 500s — carries a correlatable ID.
        request_id = getattr(request.state, "request_id", "")
        logger.exception(
            "unhandled_500",
            path=escape_control_chars(str(request.url.path)),
            request_id=request_id,
            exc_type=type(exc).__name__,
        )
        headers = {"X-Request-ID": request_id} if request_id else None
        return JSONResponse(
            status_code=500,
            content={
                "detail": "internal error",
                "code": "INTERNAL_ERROR",
                "request_id": request_id,
            },
            headers=headers,
        )

    # 10. Middlewares.
    # Starlette processes add_middleware calls in LIFO order: the last one added
    # is the outermost wrapper (first to process the request, last to process
    # the response).  We want RequestIDMiddleware to be outermost so it sets
    # X-Request-ID on every response regardless of what inner layers do.
    # Therefore RequestIDMiddleware is added LAST (after TrustedHost and CORS).

    # allowed_hosts is always non-empty after ServeConfig.from_env() because
    # _split_csv_env falls back to _DEFAULT_ALLOWED_HOSTS on empty/unset input.
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=serve_config.allowed_hosts,
    )

    # Cap the request body before Starlette buffers/parses it. Added after
    # TrustedHost/CORS (so it wraps them and runs before the body is read) but
    # before RequestIDMiddleware, so a 413 still carries X-Request-ID.
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_body_bytes=get_max_body_bytes(),
    )

    if serve_config.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=serve_config.allowed_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=[
                "X-Request-ID",
                "X-Recotem-Model-Version",
                "X-Recotem-Items-Degraded",
            ],
        )

    # Added last so it is outermost: ensures X-Request-ID is on every response.
    app.add_middleware(RequestIDMiddleware)

    # 11. Routes.
    # ``--insecure-no-auth`` must short-circuit the X-API-Key check even when
    # ``RECOTEM_API_KEYS`` is still set in the environment, otherwise the flag
    # is documented but silently ineffective.
    router_api_keys = [] if serve_config.insecure_no_auth else serve_config.api_keys
    api_router = make_router(
        registry=registry,
        api_keys=router_api_keys,
        insecure_no_auth=serve_config.insecure_no_auth,
    )
    app.include_router(api_router, prefix="/v1")

    return app


# ---------------------------------------------------------------------------
# Key ring construction
# ---------------------------------------------------------------------------


def _build_key_ring(serve_config: ServeConfig) -> KeyRing | None:
    """Build a KeyRing from signing_keys_raw, or None for dev-unsigned mode."""
    if serve_config.dev_allow_unsigned:
        logger.warning(
            "signing_key_verification_disabled",
            reason="dev_allow_unsigned",
        )
        return None

    if not serve_config.signing_keys_raw:
        raise ConfigError(
            "RECOTEM_SIGNING_KEYS is not set. "
            "A signing key is required to verify artifacts. "
            "Use 'recotem keygen --type signing' to generate one, "
            "or set RECOTEM_SIGNING_KEYS=<kid>:<hex64>."
        )

    return KeyRing(serve_config.signing_keys_raw)


# ---------------------------------------------------------------------------
# Security posture log line
# ---------------------------------------------------------------------------


def _emit_security_posture(
    serve_config: ServeConfig,
    key_ring: KeyRing | None,
    *,
    key_ring_status: str | None = None,
) -> None:
    """Emit the canonical security.posture log line.

    The ``signing_keys`` field is a list of ``{"kid", "fingerprint"}`` pairs
    where the fingerprint is the first 8 hex chars of ``sha256(key_bytes)``.
    Operators can confirm prod ≠ staging without ever logging key material.
    The legacy ``signing_kids`` field is preserved for SIEM rules built
    against the earlier schema.

    The signing_key_status field reflects:
    - "configured"           — keys are present and the KeyRing was built.
    - "dev_allow_unsigned"   — dev-unsigned mode, no keys required.
    - "missing"              — keys absent and dev-unsigned not set; startup
                               will fail after this log line.
    - "construction_failed"  — keys were provided but KeyRing construction
                               raised an exception; startup will fail.

    *key_ring_status* overrides the auto-derived value when provided (used
    when the caller detects ``construction_failed`` before passing None as
    *key_ring*).
    """
    if key_ring is not None:
        kids = key_ring.kids()
        signing_keys = [
            {"kid": kid, "fingerprint": key_ring.fingerprint(kid)} for kid in kids
        ]
        signing_key_status = key_ring_status or "configured"
    elif serve_config.dev_allow_unsigned:
        kids = []
        signing_keys = []
        signing_key_status = key_ring_status or "dev_allow_unsigned"
    else:
        kids = []
        signing_keys = []
        signing_key_status = key_ring_status or "missing"

    logger.info(
        "security.posture",
        auth_enabled=(
            bool(serve_config.api_keys) and not serve_config.insecure_no_auth
        ),
        bind_host=serve_config.host,
        signing_keys=signing_keys,
        signing_kids=kids,
        signing_key_status=signing_key_status,
        env=serve_config.env,
        allowed_hosts=serve_config.allowed_hosts,
        allowed_origins=serve_config.allowed_origins,
        unsafe_mode=(serve_config.insecure_no_auth or serve_config.dev_allow_unsigned),
    )


def _emit_insecure_banner(serve_config: ServeConfig) -> None:
    """Emit a WARN banner when running without API key authentication."""
    logger.warning(
        "INSECURE_NO_AUTH_ACTIVE",
        message=(
            "recotem serve is running WITHOUT API key authentication. "
            "All predict requests are accepted without credentials. "
            "This is only permitted in development/test environments. "
            "Set RECOTEM_API_KEYS or remove --insecure-no-auth before "
            "exposing this service to any network."
        ),
        env=serve_config.env,
        bind_host=serve_config.host,
    )


def _emit_dev_unsigned_banner(serve_config: ServeConfig) -> None:
    """Emit a WARN banner when running with --dev-allow-unsigned.

    This posture loads artifacts that may be signed with the deterministic
    in-memory dev key, which means the server will accept any artifact
    anyone in the org has produced under that key.  Far more dangerous
    than insecure-no-auth on its own.
    """
    logger.warning(
        "DEV_ALLOW_UNSIGNED_ACTIVE",
        message=(
            "recotem serve is running with --dev-allow-unsigned. "
            "Artifacts signed with the deterministic dev key are accepted. "
            "This is only permitted in development/test environments. "
            "Remove --dev-allow-unsigned and set RECOTEM_SIGNING_KEYS to "
            "a unique value before exposing this service to any network."
        ),
        env=serve_config.env,
        bind_host=serve_config.host,
    )


# ---------------------------------------------------------------------------
# Initial artifact load
# ---------------------------------------------------------------------------


def _failed_entry(recipe: Any, reason: str) -> ModelEntry:
    """Stub ModelEntry inserted at startup when an artifact failed to load.

    Carries enough context for ``/health`` to show ``loaded=false`` plus the
    reason string.  The route handlers must check ``entry.loaded`` before
    dereferencing ``entry.recommender`` (which is ``None`` here).

    *reason* is passed through raw: truncation and URI redaction are enforced
    by ``ModelEntry.__setattr__``.  This function used to sanitize it here,
    which made the guarantee hold on the startup path only — see
    ``recotem.serving.registry.sanitize_load_error``.
    """
    return ModelEntry(
        name=recipe.name,
        recommender=None,
        header={},
        kid="",
        metadata_df=None,
        last_load_error=reason,
        artifact_path=recipe.output.path,
        loaded=False,
    )


def _size_cap_or(exc: ArtifactError, fallback: str) -> str:
    """Return ``"size_cap"`` for a cap refusal, else *fallback*.

    Both size caps raise ``ArtifactError`` from inside a structural step, so
    without this the startup path files them under whichever step happened to
    notice: ``RECOTEM_MAX_ARTIFACT_BYTES`` under ``"read"`` (the read helper
    checks the file length) and ``RECOTEM_MAX_PAYLOAD_BYTES`` under
    ``"parse"`` (``parse_header_from_bytes`` checks the payload length).  The
    watcher's ``_classify_artifact_error`` already reports both as
    ``"size_cap"``, so the same artifact under the same cap in the same
    process was labelled two different things depending on whether it was
    present at startup or arrived later by hot-swap -- and startup is the one
    an operator meets first, on a fresh deploy or a pod restart.

    ``"parse"`` and ``"read"`` both read as "the file is damaged", which sends
    the operator to re-train or check their signing key; the actual remedy is
    to raise the cap or shrink the model.  Keyed on the shared message marker
    rather than on the exception type because every cap raise site is an
    ``ArtifactError`` like any other -- see ``SIZE_CAP_MSG_MARKER``, whose
    whole purpose is to be that discriminator.
    """
    if SIZE_CAP_MSG_MARKER in str(exc).lower():
        return "size_cap"
    return fallback


def _try_load_artifact(
    recipe: Any,
    key_ring: KeyRing | None,
    serve_config: ServeConfig,
) -> tuple[ModelEntry, str]:
    """Attempt to load the artifact for *recipe* at startup.

    Returns ``(entry, reason)``. On success *reason* is ``"ok"`` and *entry*
    is fully populated. On failure *reason* is the load-failure category
    and *entry* is a stub with ``loaded=False`` and ``last_load_error`` set.
    Either way the caller registers the entry so ``/health`` reports the recipe.
    """
    artifact_path = recipe.output.path
    max_artifact_bytes = serve_config.max_artifact_bytes
    max_payload_bytes = serve_config.max_payload_bytes

    try:
        data = read_artifact_bytes(artifact_path, max_artifact_bytes)
    except ArtifactError as exc:
        logger.warning("initial_artifact_read_failed", name=recipe.name, error=str(exc))
        return _failed_entry(recipe, f"read failed: {exc}"), _size_cap_or(exc, "read")
    except (MemoryError, RecursionError):
        raise
    except Exception as exc:
        logger.warning("initial_artifact_read_error", name=recipe.name, error=str(exc))
        return _failed_entry(recipe, f"read error: {exc}"), "read"

    sha256 = sha256_bytes(data)

    try:
        # Use max_payload_bytes (not max_artifact_bytes) as the payload cap so
        # serve-side deserialization memory is bounded independently of the outer
        # container size.
        hdr = parse_header_from_bytes(data, max_payload_bytes)
    except ArtifactError as exc:
        logger.warning(
            "initial_artifact_parse_failed", name=recipe.name, error=str(exc)
        )
        return _failed_entry(recipe, f"parse failed: {exc}"), _size_cap_or(exc, "parse")

    payload_bytes = data[hdr.payload_offset :]

    if key_ring is not None:
        try:
            verify_hmac(
                key_ring,
                hdr.kid,
                hdr.kid.encode("utf-8"),
                hdr.header_data,
                payload_bytes,
                hdr.hmac_digest,
            )
        except ArtifactError as exc:
            # HMAC failure is a security signal (wrong key, tampered artifact);
            # log at ERROR with traceback so SIEM rules filtering on level
            # >= ERROR fire. Other startup failure modes stay at WARNING since
            # they are operational rather than security.
            logger.error(
                "initial_artifact_hmac_failed",
                name=recipe.name,
                kid=hdr.kid,
                error=str(exc),
                exc_info=True,
            )
            return _failed_entry(recipe, f"HMAC verify failed: {exc}"), "hmac"
    else:
        logger.warning(
            "initial_artifact_hmac_skipped_dev",
            name=recipe.name,
            kid=hdr.kid,
        )

    # Decode header JSON FIRST — failing here with a corrupt header should not
    # require a working payload (unpickle on an empty payload would fail with
    # an unrelated "ran out of input" error and mask the actual problem).
    try:
        header_bytes = hdr.header_data
        header_dict: dict[str, Any] = json.loads(header_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        logger.warning(
            "initial_artifact_header_json_failed",
            name=recipe.name,
            kid=hdr.kid,
            error=str(exc),
        )
        return (
            _failed_entry(recipe, f"header JSON decode failed: {exc}"),
            "header_json",
        )

    # Bind the artifact to the recipe it is being loaded for before any other
    # gate: an artifact trained for a different recipe is wrong no matter what
    # the rest of the header says, and the check needs only the dict already
    # in hand. WARNING rather than ERROR per the rule above -- a shared
    # output.path is an operator misconfiguration, not a security signal.
    try:
        check_artifact_recipe_name(header_dict, name=recipe.name)
    except ArtifactError as exc:
        logger.warning(
            "initial_artifact_recipe_name_mismatch",
            name=recipe.name,
            kid=hdr.kid,
            error=str(exc),
        )
        return _failed_entry(recipe, str(exc)), "recipe_name"

    # Same two values, one step weaker: the name must match, the content need
    # not. A recipe edited without a retrain still serves its last model, which
    # is correct -- but nothing said so, and /v1/recipes/{name} reports the
    # artifact's algorithms and cutoff as though they were the recipe's.
    check_artifact_recipe_hash(header_dict, recipe=recipe, name=recipe.name)

    # Preflight the irspack version before deserializing: an unverified
    # (algorithm, version) combination may fail inside the C++ __setstate__
    # with an error that names neither the recipe nor the remedy.
    # WARNING rather than ERROR per the rule above -- skew is operational, not
    # a security signal. The guard already logged the versions; this line adds
    # the kid, which it cannot see.
    try:
        check_artifact_irspack_version(header_dict, name=recipe.name)
    except ArtifactError as exc:
        logger.warning(
            "initial_artifact_version_skew",
            name=recipe.name,
            kid=hdr.kid,
            error=str(exc),
        )
        return _failed_entry(recipe, str(exc)), "version_skew"

    # Preflight the feature-encoder state version for the same reason: an
    # unknown shape would otherwise be silently mis-encoded rather than
    # refused, and the failure would surface as wrong recommendations, not an
    # exception.
    try:
        check_artifact_feature_version(header_dict, name=recipe.name)
    except ArtifactError as exc:
        logger.warning(
            "initial_artifact_feature_version_refused",
            name=recipe.name,
            kid=hdr.kid,
            error=str(exc),
        )
        return _failed_entry(recipe, str(exc)), "feature_version"

    try:
        recommender = unpickle_payload(payload_bytes)
    except ArtifactError as exc:
        logger.warning(
            "initial_artifact_deserialize_failed",
            name=recipe.name,
            kid=hdr.kid,
            error=str(exc),
        )
        return _failed_entry(recipe, f"deserialize failed: {exc}"), "deserialize"

    # Reconcile the header's feature descriptor with the state the payload
    # actually carries. Only possible after deserialization -- the version gate
    # above sees the header alone, so on its own it validates the descriptor
    # against nothing.
    try:
        check_artifact_feature_state(header_dict, recommender, name=recipe.name)
    except ArtifactError as exc:
        logger.warning(
            "initial_artifact_feature_state_refused",
            name=recipe.name,
            kid=hdr.kid,
            error=str(exc),
        )
        return _failed_entry(recipe, str(exc)), "feature_state"

    metadata_df = None
    metadata_index = None
    if recipe.item_metadata is not None:
        try:
            metadata_df = load_metadata(recipe, recipe.name)
            from recotem.metadata.loader import build_metadata_index  # noqa: PLC0415

            deny_set: frozenset[str] = frozenset(
                s.lower() for s in (serve_config.metadata_field_deny or [])
            )
            _recipe_name = recipe.name

            def _on_row_error() -> None:
                _metrics.inc_metadata_index_build_error(_recipe_name)

            metadata_index = build_metadata_index(
                metadata_df, deny_set, on_row_error=_on_row_error
            )
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            logger.warning(
                "initial_artifact_metadata_failed",
                name=recipe.name,
                error=str(exc),
            )
            return _failed_entry(recipe, f"metadata load failed: {exc}"), "metadata"

    marker = stat_marker(artifact_path)
    entry = ModelEntry(
        name=recipe.name,
        recommender=recommender,
        header=header_dict,
        kid=hdr.kid,
        metadata_df=metadata_df,
        metadata_index=metadata_index,
        last_load_error=None,
        artifact_path=artifact_path,
        _loaded_marker=(marker, sha256),
        loaded_at_unix=time.time(),
        config_digest=normalize_config_digest(header_dict.get("config_digest")) or "",
        algorithms=extract_algorithms(header_dict),
        on_unknown_user=recipe.on_unknown_user,
    )

    logger.info(
        "recipe_loaded",
        name=recipe.name,
        kid=hdr.kid,
        trained_at=escape_control_chars(str(header_dict.get("trained_at"))),
        best_class=header_dict.get("best_class"),
    )
    return entry, "ok"
