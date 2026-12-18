"""Shared HTTP client for ``lucent-cli``.

Every command module talks to the server through this module rather than
building its own ``httpx`` calls, so the base URL, bearer credential, timeout,
retry policy, and error translation stay in one place. It is deliberately
generic: it knows how to reach a Lucent instance and how to turn an HTTP
failure into a :class:`~lucent.cli.errors.CliError` with an actionable message,
and nothing about chat, memories, auth, or any other surface.

Error translation contract:

* **401** becomes :class:`ApiAuthError` whose message tells the user to run
  ``lucent-cli auth login``.
* **403** becomes :class:`ApiScopeError` whose message explains that the
  configured key does not carry the scope the endpoint requires; the server's
  own detail (which names the ``cli`` scope on the CLI allowlist) is included.
* **Transport failures** become :class:`ApiConnectionError`, after retrying a
  transient connection failure with a short backoff.
* **Non-JSON bodies** are summarized rather than fed to a JSON parser, so an
  HTML error page or a plain-text proxy response cannot crash the CLI.

The bearer token is read from :class:`~lucent.cli.config.CliConfig` and is
never placed in a message, a log line, or a ``repr``.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from lucent import __version__
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

#: Applied to every request unless a caller overrides it.
DEFAULT_TIMEOUT_SECONDS = 30.0
#: How many times a transient transport failure is retried.
DEFAULT_RETRIES = 2
#: Base backoff between retries; multiplied by the attempt number.
RETRY_BACKOFF_SECONDS = 0.25

# A request that never reached the server is safe to repeat for any method.
# Once bytes may have been sent, only methods that are idempotent by contract
# are retried, so a POST is never silently duplicated.
_SAFE_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_ERROR_BODY_LIMIT = 200


class ApiError(CliError):
    """An HTTP response the CLI cannot treat as success."""

    code = "api_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        #: The server's machine-readable error discriminator, when it sent one
        #: (for example ``authorization_pending`` from the device-flow poll).
        self.error_code = error_code
        #: The decoded JSON body, so a caller can inspect structured fields.
        self.payload = payload


class ApiAuthError(ApiError):
    """HTTP 401: the credential is missing, expired, or revoked."""

    code = "unauthenticated"


class ApiScopeError(ApiError):
    """HTTP 403: the credential is valid but lacks the required scope."""

    code = "forbidden"


class ApiConnectionError(ApiError):
    """The server could not be reached or the connection broke."""

    code = "connection_error"


def _decode_json(response: httpx.Response) -> Any:
    """Return the decoded body, or ``None`` when it is empty or not JSON."""
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def _payload_field(payload: Any, *names: str) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for name in names:
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _error_code(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for name in ("error", "code"):
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _body_summary(response: httpx.Response) -> str:
    """A one-line description of a body that is not useful JSON.

    HTML is replaced by the status reason (an error page's markup is noise and
    can be very large); plain text is collapsed and truncated.
    """
    text = response.text.strip()
    if not text:
        return ""
    if text.lstrip().startswith("<"):
        return response.reason_phrase or "non-JSON error body"
    return " ".join(text.split())[:_ERROR_BODY_LIMIT]


def _detail_suffix(response: httpx.Response, payload: Any) -> str:
    """Format the server's error detail as a ``": detail"`` suffix."""
    message = _payload_field(payload, "detail", "error_description", "message")
    if message is None:
        message = _body_summary(response)
    return f": {message}" if message else ""


class ApiClient:
    """A thin, synchronous ``httpx`` wrapper bound to one Lucent instance.

    The client is cheap to construct and is intended to live for the duration
    of one command. Use it as a context manager (or call :meth:`close`) so the
    underlying connection pool is released.
    """

    def __init__(
        self,
        config: CliConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        retries: int = DEFAULT_RETRIES,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        headers = {
            "Accept": "application/json",
            "User-Agent": f"lucent-cli/{__version__}",
        }
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"

        self.config = config
        self._retries = max(0, int(retries))
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=config.host.rstrip("/"),
            headers=headers,
            timeout=timeout,
            transport=transport,
            # The authorize endpoint legitimately answers with a 302 to a
            # loopback URI. Following redirects here would hide that and make
            # an error look like a success.
            follow_redirects=False,
        )

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ApiClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- requests ----------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        data: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Send one request and return the decoded JSON body (``None`` if empty)."""
        verb = method.upper()
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._http.request(
                    verb,
                    path,
                    params=params,
                    json=json,
                    data=data,
                    headers=headers,
                )
                break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                # The request never reached the server, so any method is safe
                # to repeat.
                if attempt <= self._retries:
                    self._sleep(RETRY_BACKOFF_SECONDS * attempt)
                    continue
                raise ApiConnectionError(self._unreachable(exc)) from exc
            except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError) as exc:
                if verb in _SAFE_RETRY_METHODS and attempt <= self._retries:
                    self._sleep(RETRY_BACKOFF_SECONDS * attempt)
                    continue
                raise ApiConnectionError(self._interrupted(exc)) from exc
            except httpx.HTTPError as exc:
                raise ApiConnectionError(self._unreachable(exc)) from exc

        self._raise_for_status(response)
        return self._decode_success(response)

    def get(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        return self.request("POST", path, json=json, data=data)

    def patch(self, path: str, *, json: Any = None) -> Any:
        return self.request("PATCH", path, json=json)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    # -- translation -------------------------------------------------------

    def _unreachable(self, exc: Exception) -> str:
        reason = str(exc).strip() or exc.__class__.__name__
        return (
            f"Cannot reach Lucent at {self.config.host}: {reason}. "
            "Check that the server is running and that --host is correct."
        )

    def _interrupted(self, exc: Exception) -> str:
        reason = str(exc).strip() or exc.__class__.__name__
        return (
            f"The connection to {self.config.host} was interrupted: {reason}. "
            "Retry the command; if it persists, check the server."
        )

    def _raise_for_status(self, response: httpx.Response) -> None:
        status = response.status_code
        if status < 400:
            return

        payload = _decode_json(response)
        detail = _detail_suffix(response, payload)
        code = _error_code(payload)

        if status == 401:
            raise ApiAuthError(
                f"Authentication failed (HTTP 401){detail}. "
                "Run `lucent-cli auth login` to sign in.",
                status_code=status,
                error_code=code,
                payload=payload,
            )
        if status == 403:
            raise ApiScopeError(
                f"Permission denied (HTTP 403){detail}. "
                "The configured API key does not carry the scope this endpoint "
                "requires (a CLI key is limited to the 'cli' scope).",
                status_code=status,
                error_code=code,
                payload=payload,
            )
        if status == 404:
            message = f"Not found (HTTP 404){detail}."
        elif status == 405:
            message = f"Method not allowed (HTTP 405){detail}."
        elif status == 429:
            message = (
                f"Rate limited (HTTP 429){detail}. Wait a moment and try again."
            )
        elif status >= 500:
            message = f"Server error (HTTP {status}){detail}."
        else:
            message = f"Request failed (HTTP {status}){detail}."
        raise ApiError(
            message,
            status_code=status,
            error_code=code,
            payload=payload,
        )

    @staticmethod
    def _decode_success(response: httpx.Response) -> Any:
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            summary = _body_summary(response)
            suffix = f": {summary}" if summary else ""
            raise ApiError(
                f"The server returned a non-JSON response "
                f"(HTTP {response.status_code}){suffix}.",
                status_code=response.status_code,
            ) from None
