"""The API client, against respx-mocked HTTP. No request leaves the machine."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from ctgov.client import BASE_URL, CtGovClient, CtGovError

STUDIES_URL = f"{BASE_URL}/studies"


def _client(sleeps: list[float]) -> CtGovClient:
    return CtGovClient(page_size=2, backoff_seconds=1.0, sleep=sleeps.append)


@respx.mock
def test_follows_page_tokens(page_of_three: dict[str, Any]) -> None:
    studies = page_of_three["studies"]
    route = respx.get(STUDIES_URL).mock(
        side_effect=[
            httpx.Response(
                200, json={"studies": studies[:2], "nextPageToken": "abc", "totalCount": 3}
            ),
            httpx.Response(200, json={"studies": studies[2:]}),
        ]
    )
    sleeps: list[float] = []

    pages = list(_client(sleeps).iter_pages("multiple sclerosis", "PHASE2"))

    assert [len(p.studies) for p in pages] == [2, 1]
    assert [p.number for p in pages] == [1, 2]
    assert pages[0].total_count == 3
    first, second = (call.request.url.params for call in route.calls)
    assert first["query.cond"] == "multiple sclerosis"
    assert first["filter.advanced"] == "AREA[Phase]PHASE2"
    assert first["pageSize"] == "2"
    assert first["countTotal"] == "true"
    assert "pageToken" not in first
    assert second["pageToken"] == "abc"
    assert second["query.cond"] == "multiple sclerosis"
    assert sleeps == [0.2]  # the polite pause between pages


@respx.mock
def test_retries_on_429() -> None:
    route = respx.get(STUDIES_URL).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(200, json={"studies": []}),
        ]
    )
    sleeps: list[float] = []

    pages = list(_client(sleeps).iter_pages("x", "PHASE2"))

    assert route.call_count == 2
    assert len(pages) == 1
    assert sleeps == [3.0]  # Retry-After wins over the 1s backoff


@respx.mock
def test_retries_on_transport_error_with_backoff() -> None:
    respx.get(STUDIES_URL).mock(
        side_effect=[
            httpx.ConnectError("boom"),
            httpx.Response(503),
            httpx.Response(200, json={"studies": []}),
        ]
    )
    sleeps: list[float] = []

    list(_client(sleeps).iter_pages("x", "PHASE2"))

    assert sleeps == [1.0, 2.0]  # exponential


@respx.mock
def test_gives_up_after_max_attempts() -> None:
    route = respx.get(STUDIES_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(CtGovError, match="HTTP 503 after 3 attempts"):
        list(_client([]).iter_pages("x", "PHASE2"))
    assert route.call_count == 3


@respx.mock
def test_does_not_retry_client_errors() -> None:
    route = respx.get(STUDIES_URL).mock(return_value=httpx.Response(400))
    with pytest.raises(CtGovError, match="HTTP 400"):
        list(_client([]).iter_pages("x", "PHASE2"))
    assert route.call_count == 1
