"""``exclude_items`` -- excluded items are replaced by the next best, on every path.

Each ranking path is compared against its own unexcluded ranking: the answer is
that ranking with the excluded ids removed, cut at ``limit``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_v1_candidate_items import (
    _CANDIDATES,
    _PATHS,
    _items,
    _scored,
    client,  # noqa: F401 -- the fixture: one model reaching all six paths
)

_LIMIT = 5


@pytest.mark.parametrize("path", _PATHS)
def test_excluded_items_are_replaced_by_the_next_best(
    client: TestClient,  # noqa: F811
    path: str,
) -> None:
    verb, body = _PATHS[path]
    ranking = _scored(client, verb, {**body, "limit": 1000})
    exclude = [ranking[0][0], ranking[2][0], ranking[4][0]]
    expected = [r for r in ranking if r[0] not in exclude][:_LIMIT]
    assert len(expected) == _LIMIT, "precondition: enough items to back-fill"

    got = _scored(client, verb, {**body, "limit": _LIMIT, "exclude_items": exclude})

    assert got == expected


@pytest.mark.parametrize("path", _PATHS)
def test_replacements_come_from_the_candidates(
    client: TestClient,  # noqa: F811
    path: str,
) -> None:
    verb, body = _PATHS[path]
    restricted = {**body, "candidate_items": _CANDIDATES}
    ranking = _items(client, verb, {**restricted, "limit": 1000})
    exclude = ranking[:2]

    got = _items(
        client, verb, {**restricted, "limit": 2, "exclude_items": exclude + ["i0"]}
    )

    assert got == ranking[2:4]
    assert len(got) == 2


@pytest.mark.parametrize("path", _PATHS)
def test_unknown_and_repeated_ids_change_nothing(
    client: TestClient,  # noqa: F811
    path: str,
) -> None:
    verb, body = _PATHS[path]
    plain = {**body, "limit": _LIMIT}

    got = _scored(client, verb, {**plain, "exclude_items": ["ghost", "ghost"]})

    assert got == _scored(client, verb, plain)


@pytest.mark.parametrize("path", _PATHS)
def test_fewer_than_limit_only_when_nothing_else_is_eligible(
    client: TestClient,  # noqa: F811
    path: str,
) -> None:
    verb, body = _PATHS[path]
    ranking = _items(client, verb, {**body, "limit": 1000})
    wanted = {**body, "limit": _LIMIT}

    two_left = _items(client, verb, {**wanted, "exclude_items": ranking[:-2]})
    none_left = _items(client, verb, {**wanted, "exclude_items": ranking})

    assert two_left == ranking[-2:]
    assert none_left == []


@pytest.mark.parametrize("path", _PATHS)
def test_batch_elements_are_back_filled_independently(
    client: TestClient,  # noqa: F811
    path: str,
) -> None:
    verb, body = _PATHS[path]
    ranking = _items(client, verb, {**body, "limit": 1000})
    requests = [
        {**body, "limit": 3, "exclude_items": ranking[:2]},
        {**body, "limit": 3},
        {**body, "limit": 3, "exclude_items": ranking[1:3]},
    ]

    r = client.post(f"/v1/recipes/demo:batch-{verb}", json={"requests": requests})

    assert r.status_code == 200, r.text
    got = [[i["item_id"] for i in res["items"]] for res in r.json()["results"]]
    assert got == [ranking[2:5], ranking[:3], [ranking[0], *ranking[3:5]]]
