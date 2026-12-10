# vim:sw=4:ts=4:et:
"""Python Ring Auth Class."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager
from functools import cached_property
from json import loads as json_loads
from typing import TYPE_CHECKING, Any, ClassVar

from aiohttp import BasicAuth, ClientError, ClientResponseError, ClientSession
from oauthlib.common import urldecode
from oauthlib.oauth2 import (
    LegacyApplicationClient,
    MissingTokenError,
    OAuth2Error,
    TokenExpiredError,
)

from ring_doorbell.const import NAMESPACE_UUID, TIMEOUT, OAuth
from ring_doorbell.exceptions import (
    AuthenticationError,
    Requires2FAError,
    RingError,
    RingTimeout,
)
from ring_doorbell.util import _DeprecatedSyncApiHandler

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@contextmanager
def _translate_transport_errors(url: str) -> Iterator[None]:
    try:
        yield
    except TimeoutError as ex:
        msg = f"Timeout error during query of url {url}: {ex}"
        raise RingTimeout(msg) from ex
    except ClientResponseError as ex:
        msg = f"HTTP error with status code {ex.status} during query of url {url}: {ex}"
        raise RingError(msg) from ex
    except ClientError as ex:
        msg = f"aiohttp Client error during query of url {url}: {ex}"
        raise RingError(msg) from ex


class Auth:
    """A Python Auth class for Ring."""

    def __init__(
        self,
        user_agent: str,
        token: dict[str, Any] | None = None,
        token_updater: Callable[[dict[str, Any]], None] | None = None,
        hardware_id: str | None = None,
        *,
        http_client_session: ClientSession | None = None,
    ) -> None:
        """Initialise the auth class.

        :type token: Optional[Dict[str, str]]
        :type token_updater: Optional[Callable[[str], None]]
        """
        self.user_agent = user_agent

        if hardware_id:
            self.hardware_id = hardware_id
        else:
            # Generate a UUID that will stay the same
            # for this physical device to prevent
            # multiple auth entries in ring.com
            self.hardware_id = str(
                uuid.uuid5(uuid.UUID(NAMESPACE_UUID), str(uuid.getnode()) + user_agent)
            )

        self.device_model = "ring-doorbell:" + user_agent
        self.token_updater = token_updater
        self._token: dict[str, Any] = token or {}
        self._refresh_lock = asyncio.Lock()
        self._local_session: ClientSession | None = None
        self.http_client_session = http_client_session
        self._oauth_client = LegacyApplicationClient(
            client_id=OAuth.CLIENT_ID, token=token
        )
        self._auth = BasicAuth(OAuth.CLIENT_ID, "")

    @property
    def session(self) -> ClientSession:
        """Return the HTTP session used for Ring requests."""
        if self.http_client_session:
            return self.http_client_session
        if self._local_session is None:
            self._local_session = ClientSession()
        return self._local_session

    async def async_fetch_token(
        self, username: str, password: str, otp_code: str | None = None
    ) -> dict[str, Any]:
        """Fetch initial token with username/password & 2FA.

        :type username: str
        :type password: str
        :type otp_code: str.
        """
        headers = {"User-Agent": self.user_agent, "hardware_id": self.hardware_id}

        if otp_code:
            headers["2fa-support"] = "true"
            headers["2fa-code"] = otp_code

        body = self._oauth_client.prepare_request_body(
            username, password, scope=OAuth.SCOPE, include_client_id=True
        )
        return await self._request_token(dict(urldecode(body)), headers, login=True)

    async def _request_token(
        self, data: dict, headers: dict[str, str], *, login: bool = False
    ) -> dict[str, Any]:
        with _translate_transport_errors(OAuth.ENDPOINT):
            async with self.session.request(
                "POST", OAuth.ENDPOINT, data=data, headers=headers, auth=self._auth
            ) as resp:
                if login and resp.status == 412:
                    raise Requires2FAError
                if resp.status == 429 or resp.status >= 500:
                    resp.raise_for_status()
                text = await resp.text()
                try:
                    self._token = self._oauth_client.parse_request_body_response(
                        text, scope=OAuth.SCOPE
                    )
                except MissingTokenError as ex:
                    msg = f"Missing access token in OAuth response (HTTP {resp.status})"
                    raise RingError(msg) from ex
                except OAuth2Error as ex:
                    raise AuthenticationError(ex) from ex
        if self.token_updater is not None:
            self.token_updater(self._token)
        return self._token

    async def async_refresh_tokens(self) -> dict[str, Any]:
        """Refresh the auth tokens."""
        previous = self._token
        async with self._refresh_lock:
            if previous is not self._token:
                return self._token
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            }
            body = self._oauth_client.prepare_refresh_body(
                refresh_token=self._token["refresh_token"]
            )
            return await self._request_token(dict(urldecode(body)), headers)

    def get_hardware_id(self) -> str:
        """Get hardware ID."""
        return self.hardware_id

    def get_device_model(self) -> str:
        """Get device model."""
        return self.device_model

    async def async_close(self) -> None:
        """Close aiohttp session."""
        session = self._local_session
        self._local_session = None
        if session:
            await session.close()

    class Response:
        """Class for returning responses."""

        def __init__(self, content: bytes, status_code: int) -> None:
            """Initialise thhe repsonse class."""
            self.content = content
            self.status_code = status_code

        @property
        def text(self) -> str:
            """Response as text."""
            return self.content.decode()

        def json(self) -> Any:
            """Response as loaded json."""
            return json_loads(self.text)

    async def async_query(  # noqa: C901, PLR0913
        self,
        url: str,
        method: str = "GET",
        extra_params: dict[str, Any] | None = None,
        data: bytes | None = None,
        json: dict[Any, Any] | None = None,
        timeout: float | None = None,
        *,
        raise_for_status: bool = True,
    ) -> Auth.Response:
        """Query data from Ring API."""
        if timeout is None:
            timeout = TIMEOUT

        params = {}
        if extra_params:
            params.update(extra_params)

        kwargs: dict[str, Any] = {
            "params": params,
            "timeout": timeout,
        }
        headers = {"User-Agent": self.user_agent, "hardware_id": self.get_hardware_id()}
        # Ring servers started requiring a null json value for PUT requests in 2024-10
        if json is not None or method == "PUT":
            kwargs["json"] = json
            headers["Content-Type"] = "application/json"

        try:
            with _translate_transport_errors(url):
                refreshed = False
                while True:
                    token = self._token
                    try:
                        uri, request_headers, body = self._oauth_client.add_token(
                            url, http_method=method, body=data, headers=headers.copy()
                        )
                    except TokenExpiredError:
                        if refreshed:
                            raise
                    else:
                        async with self.session.request(
                            method, uri, headers=request_headers, data=body, **kwargs
                        ) as resp:
                            if resp.status != 401 or refreshed:
                                if raise_for_status:
                                    resp.raise_for_status()
                                return Auth.Response(await resp.read(), resp.status)
                    # Another in-flight request may have refreshed this token.
                    if self._token is token:
                        await self.async_refresh_tokens()
                    refreshed = True
        except RingError:
            raise
        except Exception as ex:
            msg = f"Unknown error during query of url {url}: {ex}"
            raise RingError(msg) from ex

    @cached_property
    def _dep_handler(self) -> _DeprecatedSyncApiHandler:
        return _DeprecatedSyncApiHandler(self)

    DEPRECATED_API_QUERIES: ClassVar = {
        "fetch_token",
        "refresh_tokens",
        "close",
        "query",
    }

    if not TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any:
            """Get a deprecated attribute or raise an error."""
            if name in self.DEPRECATED_API_QUERIES:
                return self._dep_handler.get_api_query(self, name)
            msg = f"{self.__class__.__name__} has no attribute {name!r}"
            raise AttributeError(msg)
