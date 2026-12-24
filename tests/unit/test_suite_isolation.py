"""The test suite must not run with the machine's own AWS credentials.

s3fs caches filesystem instances across tests, so one test that opens an
``s3://`` path with a developer's credentials hands them to every later test,
including ones that write.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

botocore_session = pytest.importorskip("botocore.session")


@pytest.fixture(scope="module")
def ambient_credentials() -> Iterator[None]:
    """Stand in for a machine that has AWS credentials configured."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AWS_ACCESS_KEY_ID", "ambient-test-key")
        mp.setenv("AWS_SECRET_ACCESS_KEY", "ambient-test-secret")
        yield


def test_ambient_aws_credentials_are_not_visible(ambient_credentials: None) -> None:
    assert botocore_session.Session().get_credentials() is None
