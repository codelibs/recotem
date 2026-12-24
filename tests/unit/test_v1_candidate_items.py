"""``candidate_items`` -- restrict a response to an allow-list, on every path.

One real feature-aware IALS with ``on_unknown_user: popular`` reaches all six
ranking paths, so each is compared against its own unrestricted ranking.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from recotem.serving.registry import ModelEntry, ModelRegistry
from tests.conftest import build_v1_app
from tests.unit.test_serving_cold_start import _fa_recommender

# One request per ranking path.
_PATHS: dict[str, tuple[str, dict[str, Any]]] = {
    "known_user": ("recommend", {"user_id": "u1"}),
    "cold_user_features": (
        "recommend",
        {"user_id": "nobody", "user_features": {"band": "old"}},
    ),
    "popular_fallback": ("recommend", {"user_id": "nobody"}),
    "related": ("recommend-related", {"seed_items": ["i0", "i1"]}),
    "related_with_profile": (
        "recommend-related",
        {"seed_items": ["i0", "i1"], "user_features": {"band": "old"}},
    ),
    "related_cold_seed": (
        "recommend-related",
        {"seed_items": ["new"], "item_features": {"new": {"genre": "action"}}},
    ),
}

_CANDIDATES = ["i2", "i3", "i5", "i8", "i9", "i11", "i13", "i15", "i17", "i19"]


@pytest.fixture(scope="module")
def client() -> TestClient:
    registry = ModelRegistry()
    registry.replace(
        "demo",
        ModelEntry(
            name="demo",
            recommender=_fa_recommender(n_threads=1),
            header={},
            kid="test",
            loaded=True,
            on_unknown_user="popular",
            _loaded_marker=(None, "f" * 64),
        ),
    )
    return TestClient(build_v1_app(registry))


def _scored(client: TestClient, verb: str, body: dict[str, Any]) -> list[tuple]:
    r = client.post(f"/v1/recipes/demo:{verb}", json=body)
    assert r.status_code == 200, r.text
    return [(i["item_id"], i["score"]) for i in r.json()["items"]]


def _items(client: TestClient, verb: str, body: dict[str, Any]) -> list[str]:
    return [i for i, _ in _scored(client, verb, body)]


def _ranked_candidates(client: TestClient, verb: str, body: dict) -> list[tuple]:
    """The unrestricted ranking, narrowed to the candidates after the fact."""
    everything = _scored(client, verb, {**body, "limit": 1000})
    return [(i, score) for i, score in everything if i in _CANDIDATES]


@pytest.mark.parametrize("path", _PATHS)
def test_only_candidates_are_returned_best_first(client: TestClient, path: str) -> None:
    """Compared by score: popularity counts tie, and ties have no fixed order."""
    verb, body = _PATHS[path]
    expected = _ranked_candidates(client, verb, body)
    assert len(expected) >= 3, "precondition: enough candidates are rankable"

    got = _scored(client, verb, {**body, "limit": 3, "candidate_items": _CANDIDATES})

    assert [score for _, score in got] == [score for _, score in expected[:3]]
    assert set(got) <= set(expected)
    assert len(set(got)) == len(got)


@pytest.mark.parametrize("path", _PATHS)
def test_unknown_and_repeated_ids_and_request_order_do_not_matter(
    client: TestClient, path: str
) -> None:
    verb, body = _PATHS[path]
    plain = {**body, "limit": 1000, "candidate_items": _CANDIDATES}
    noisy = ["ghost", *reversed(_CANDIDATES), *_CANDIDATES, "phantom"]

    got = _items(client, verb, {**plain, "candidate_items": noisy})

    assert got == _items(client, verb, plain)
    assert sorted(got) == sorted(i for i, _ in _ranked_candidates(client, verb, body))


@pytest.mark.parametrize("candidates", [["ghost", "phantom"], []])
@pytest.mark.parametrize("path", _PATHS)
def test_no_known_candidate_yields_an_empty_result(
    client: TestClient, path: str, candidates: list[str]
) -> None:
    verb, body = _PATHS[path]

    assert _items(client, verb, {**body, "candidate_items": candidates}) == []


@pytest.mark.parametrize("path", _PATHS)
def test_batch_elements_are_restricted_independently(
    client: TestClient, path: str
) -> None:
    verb, body = _PATHS[path]
    restricted = {**body, "candidate_items": _CANDIDATES, "limit": 3}
    nothing = {**body, "candidate_items": ["ghost"]}

    r = client.post(
        f"/v1/recipes/demo:batch-{verb}",
        json={"requests": [restricted, nothing]},
    )

    assert r.status_code == 200, r.text
    first, second = r.json()["results"]
    assert [i["item_id"] for i in first["items"]] == _items(client, verb, restricted)
    assert second["status"] == "ok"
    assert second["items"] == []


def test_exclude_items_still_applies(client: TestClient) -> None:
    verb, body = _PATHS["known_user"]
    ranked = [i for i, _ in _ranked_candidates(client, verb, body)]

    got = _items(
        client,
        verb,
        {
            **body,
            "limit": 1000,
            "candidate_items": _CANDIDATES,
            "exclude_items": ranked[:1],
        },
    )

    assert got == ranked[1:]


@pytest.mark.parametrize("path", ["known_user", "related"])
def test_candidate_list_is_capped_at_1000(client: TestClient, path: str) -> None:
    verb, body = _PATHS[path]
    at_cap = [f"x{n}" for n in range(1000)]

    ok = client.post(
        f"/v1/recipes/demo:{verb}", json={**body, "candidate_items": at_cap}
    )
    over = client.post(
        f"/v1/recipes/demo:{verb}",
        json={**body, "candidate_items": [*at_cap, "one-more"]},
    )

    assert ok.status_code == 200, ok.text
    assert over.status_code == 422
    assert over.json()["code"] == "VALIDATION_ERROR"


def test_an_unknown_seed_is_still_reported_with_candidates(
    client: TestClient,
) -> None:
    r = client.post(
        "/v1/recipes/demo:recommend-related",
        json={"seed_items": ["ghost"], "candidate_items": _CANDIDATES},
    )

    assert r.status_code == 404
    assert r.json()["code"] == "UNKNOWN_SEED_ITEMS"
