"""``RECOTEM_BQ_TIMEOUT_SECONDS`` must really bound a stalled BigQuery call.

The real client library talks to a fake REST endpoint over loopback, so its
own retry loops are what is being bounded.  Left to its defaults it retries
these failures for 10 minutes and more.

Each call runs in a child process: an unbounded one can be killed there, and
importing the real library here would defeat the ``sys.modules`` fakes in
``test_datasource_bigquery.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
from typing import Any

import pytest

from recotem.config import get_bq_timeout_seconds

_TIMEOUT = 2
# Far above the setting, far below the library's own 10-minute deadline.
_PATIENCE = 60

_CHILD = """
import sys
import google.auth
from google.auth.credentials import AnonymousCredentials
google.auth.default = lambda *a, **k: (AnonymousCredentials(), "p")

from recotem.datasource import bigquery
from recotem.datasource.base import DataSourceError, FetchContext

# The Storage Read API is gRPC and would leave the fake for the network.
bigquery._storage_api_available = lambda: False
source = bigquery.BigQuerySource(
    bigquery.BigQueryConfig(query="SELECT 1", project="p")
)
try:
    if sys.argv[1] == "probe":
        source.probe()
    else:
        source.fetch(FetchContext(recipe_name="r", run_id="run"))
except DataSourceError as exc:
    print("DataSourceError:", exc)
else:
    print("succeeded")
"""

needs_bigquery = pytest.mark.skipif(
    find_spec("google.cloud.bigquery") is None or find_spec("db_dtypes") is None,
    reason="bigquery extra not installed",
)


def _error(code: int, reason: str) -> tuple[int, dict[str, Any]]:
    return code, {
        "error": {"code": code, "message": reason, "errors": [{"reason": reason}]}
    }


def _respond(scenario: str, method: str, path: str) -> tuple[int, dict[str, Any]]:
    reference = {"projectId": "p", "jobId": "job1", "location": "US"}
    job = {
        "jobReference": reference,
        "configuration": {"query": {"query": "SELECT 1"}},
        "status": {"state": "DONE" if scenario == "page_500" else "RUNNING"},
    }
    if method == "POST":
        if scenario == "submit_500":
            return _error(500, "backendError")
        return 200, job
    if scenario == "status_500" or "pageToken" in path:
        return _error(500, "backendError")
    if "/queries/" not in path:
        return 200, job
    if scenario == "poll_rate_limited":
        return _error(403, "rateLimitExceeded")
    if scenario == "never_finishes":
        time.sleep(0.2)
        return 200, {"jobComplete": False, "jobReference": reference}
    return 200, {
        "jobComplete": True,
        "jobReference": reference,
        "schema": {"fields": [{"name": "user_id", "type": "STRING"}]},
        "totalRows": "2",
        "rows": [{"f": [{"v": "u1"}]}],
        "pageToken": "next",
    }


@pytest.fixture
def fake_bigquery() -> Iterator[tuple[str, list[str]]]:
    """Yield the fake's URL and a slot naming the failure it should act out."""
    scenario = [""]

    class _Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, body = _respond(scenario[0], self.command, self.path)
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = _serve

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", scenario
    server.shutdown()
    server.server_close()


def _call(fake: tuple[str, list[str]], scenario: str, verb: str) -> str:
    """Run *verb* against the fake and return the child's last output line."""
    url, slot = fake
    slot[0] = scenario
    env = {
        **os.environ,
        "BIGQUERY_EMULATOR_HOST": url,
        "RECOTEM_BQ_TIMEOUT_SECONDS": str(_TIMEOUT),
        "NO_PROXY": "127.0.0.1",
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _CHILD, verb],
            capture_output=True,
            text=True,
            env=env,
            timeout=_PATIENCE,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"still waiting after {_PATIENCE}s")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip().splitlines()[-1]


@needs_bigquery
@pytest.mark.parametrize(
    ("scenario", "verb"),
    [
        ("submit_500", "fetch"),
        ("submit_500", "probe"),
        ("status_500", "fetch"),
        ("poll_rate_limited", "fetch"),
        ("page_500", "fetch"),
    ],
)
def test_a_failing_backend_is_given_up_on(
    fake_bigquery: tuple[str, list[str]], scenario: str, verb: str
) -> None:
    assert _call(fake_bigquery, scenario, verb).startswith("DataSourceError:")


@needs_bigquery
def test_a_query_that_never_finishes_is_given_up_on(
    fake_bigquery: tuple[str, list[str]],
) -> None:
    out = _call(fake_bigquery, "never_finishes", "fetch")

    assert out.startswith("DataSourceError:")
    assert "RECOTEM_BQ_TIMEOUT_SECONDS" in out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("soon", None), ("90", 90), ("0", None), ("-5", None)],
)
def test_timeout_is_unset_unless_configured(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: int | None
) -> None:
    if raw is None:
        monkeypatch.delenv("RECOTEM_BQ_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("RECOTEM_BQ_TIMEOUT_SECONDS", raw)
    assert get_bq_timeout_seconds() == expected
