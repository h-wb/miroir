"""The HTTP session a fetch opens, and the answers it tries again.

Every session retries 429 and 5xx answers and dropped connections, waiting
longer each time and honouring `Retry-After`, as dlt's `Client` does; the
attempts and waits are dlt's runtime settings (`RUNTIME__REQUEST_MAX_ATTEMPTS`).
An integration adds what its service answers when it means "later".
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from requests import PreparedRequest, Response, Session

from src.integrations.errors import ErrorKind, IntegrationError, is_rate_limited


@dataclass(frozen=True)
class Later:
    """An answer that means "later": asked again, and if it stays, the fetch fails as `kind`."""

    when: Callable[[Response], bool]
    kind: ErrorKind
    problem: str


RATE_LIMITED = Later(
    is_rate_limited, "rate_limited", "rate limit reached; try again later"
)
# A JSON API answering 200 with a page, such as ListenBrainz's bot check.
NOT_JSON = Later(
    lambda response: (
        response.status_code == 200
        and "json" not in response.headers.get("Content-Type", "").lower()
    ),
    "unexpected_response",
    "returned a page instead of data",
)


@contextmanager
def open_session(service: str, *later: Later, verify: bool = True) -> Iterator[Session]:
    from dlt.sources.helpers.requests import Client

    client = Client(
        raise_for_status=False,
        retry_condition=[_retry_when(answer) for answer in later],
    )
    with client.session as session:
        retried = session.send

        def send(request: PreparedRequest, **kwargs: Any) -> Response:
            response: Response = retried(request, **kwargs)
            for answer in later:
                if answer.when(response):
                    raise IntegrationError(f"{service} {answer.problem}", answer.kind)
            return response

        session.send = send  # type: ignore[method-assign]
        session.verify = verify
        yield session


def _retry_when(
    answer: Later,
) -> Callable[[Response | None, BaseException | None], bool]:
    return lambda response, error: response is not None and answer.when(response)
