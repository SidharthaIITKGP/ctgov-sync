"""Thin client for the ClinicalTrials.gov v2 API.

Builds the search query, follows `nextPageToken` until it runs out, and retries
transient failures. Knows nothing about the database or the record shape.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import TracebackType
from typing import Any

import httpx

from ctgov import __version__

log = logging.getLogger(__name__)

BASE_URL = "https://clinicaltrials.gov/api/v2"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class CtGovError(RuntimeError):
    """The API could not be reached or kept failing after retries."""


@dataclass(frozen=True, slots=True)
class Page:
    number: int  # 1-based
    studies: list[dict[str, Any]]
    total_count: int | None  # only reported on the first page
    next_page_token: str | None


def search_params(condition: str, phase: str) -> dict[str, str]:
    """The query that defines the dataset: condition search plus a server-side phase filter."""
    return {"query.cond": condition, "filter.advanced": f"AREA[Phase]{phase}"}


class CtGovClient:
    def __init__(
        self,
        base_url: str = BASE_URL,
        *,
        page_size: int = 1000,
        max_attempts: int = 3,
        backoff_seconds: float = 1.0,
        page_pause_seconds: float = 0.2,
        timeout_seconds: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url,
            timeout=timeout_seconds,
            headers={"User-Agent": f"ctgov-sync/{__version__}", "Accept": "application/json"},
        )
        self.page_size = page_size
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds
        self.page_pause_seconds = page_pause_seconds
        self._sleep = sleep

    def iter_pages(self, condition: str, phase: str) -> Iterator[Page]:
        """Yield every page of studies matching (condition, phase), in API order."""
        params = search_params(condition, phase) | {
            "pageSize": str(self.page_size),
            "countTotal": "true",
        }
        token: str | None = None
        number = 0
        while True:
            if token:
                params["pageToken"] = token
                params.pop("countTotal", None)
                self._sleep(self.page_pause_seconds)
            body = self._get_json("/studies", params)
            number += 1
            token = body.get("nextPageToken")
            yield Page(
                number=number,
                studies=list(body.get("studies") or []),
                total_count=body.get("totalCount"),
                next_page_token=token,
            )
            if not token:
                return

    def get_study(self, nct_id: str) -> dict[str, Any]:
        return self._get_json(f"/studies/{nct_id}", {})

    def _get_json(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        for attempt in range(1, self.max_attempts + 1):
            last = attempt == self.max_attempts
            try:
                response = self._http.get(path, params=params)
            except httpx.TransportError as exc:
                if last:
                    raise CtGovError(f"GET {path} failed after {attempt} attempts: {exc}") from exc
                self._wait(attempt, None, f"{type(exc).__name__}")
                continue
            if response.status_code in RETRY_STATUSES and not last:
                self._wait(attempt, response, f"HTTP {response.status_code}")
                continue
            if response.is_error:
                raise CtGovError(
                    f"GET {path} returned HTTP {response.status_code} after {attempt} attempts"
                )
            return response.json()
        raise AssertionError("unreachable")  # the loop always returns or raises

    def _wait(self, attempt: int, response: httpx.Response | None, reason: str) -> None:
        delay = self.backoff_seconds * 2 ** (attempt - 1)
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after and retry_after.isdigit():
            delay = max(delay, float(retry_after))
        log.warning(
            "%s; retrying in %.1fs (attempt %d/%d)", reason, delay, attempt + 1, self.max_attempts
        )
        self._sleep(delay)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> CtGovClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
