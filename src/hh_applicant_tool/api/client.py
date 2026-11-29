from __future__ import annotations

import dataclasses
import json
import logging
import time
from dataclasses import dataclass
from functools import cached_property
from threading import RLock
from typing import Any, Literal, TypeVar
from urllib.parse import urlencode, urljoin

import requests
from requests import Session

from hh_applicant_tool.api.user_agent import generate_android_useragent
from hh_applicant_tool.constants import ACCEPT_LANGUAGE

from . import errors
from .client_keys import (
    ANDROID_CLIENT_ID,
    ANDROID_CLIENT_SECRET,
)
from .datatypes import AccessToken

__all__ = ("ApiClient", "OAuthClient")

HH_API_URL = "https://api.hh.ru/"
HH_OAUTH_URL = "https://hh.ru/oauth/"
DEFAULT_DELAY = 0.345
DEFAULT_TIMEOUT = 30.0

AllowedMethods = Literal["GET", "POST", "PUT", "DELETE"]
ALLOWED_METHODS: tuple[AllowedMethods, ...] = ("GET", "POST", "PUT", "DELETE")
T = TypeVar("T")


logger = logging.getLogger(__package__)


@dataclass
class BaseClient:
    """Базовый thread-safe HTTP-клиент для hh.ru API.

    Обеспечивает:
    - rate limiting (задержка между запросами через self.delay)
    - автоматическую подстановку заголовков User-Agent и X-HH-App-Active
    - разбор JSON-ответов и выброс ApiError-исключений по статус-коду
    - конечный timeout для сетевых запросов, чтобы зависший сокет не блокировал worker
    """

    base_url: str
    _: dataclasses.KW_ONLY
    user_agent: str | None = None
    session: Session | None = None
    delay: float | None = None
    timeout: float | tuple[float, float] | None = DEFAULT_TIMEOUT
    # Retry only idempotent GET requests. Never replay application/message POSTs.
    max_retries: int = 2
    retry_backoff: float = 0.25
    _previous_request_time: float = 0.0

    def __post_init__(self) -> None:
        assert self.base_url.endswith("/"), "base_url must ends with /"
        self.delay = self.delay or DEFAULT_DELAY
        self.max_retries = max(0, int(self.max_retries))
        self.retry_backoff = max(0.0, float(self.retry_backoff))
        if self.user_agent is None:
            self.user_agent = generate_android_useragent()

        if self.session is None:
            logger.debug("create new session")
            self.session = requests.session()

        self.lock = RLock()

    @property
    def proxies(self):
        return self.session.proxies

    def _default_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "X-Force-App-Access": "true",
            "X-HH-App-Active": "true",
            "Accept-Language": ACCEPT_LANGUAGE,
        }

    def request(
        self,
        method: AllowedMethods,
        endpoint: str,
        params: dict[str, Any] | None = None,
        delay: float | None = None,
        as_json: bool = False,
        **kwargs: Any,
    ) -> T:
        if method not in ALLOWED_METHODS:
            raise ValueError(f"Unsupported HTTP method: {method}")
        params = dict(params or {})
        params.update(kwargs)
        url = self.resolve_url(endpoint)
        has_body = method in ["POST", "PUT"]
        payload = {
            ["data", "json"][as_json] if has_body else "params": params
        }
        attempts = 1 + self.max_retries if method == "GET" else 1

        with self.lock:
            for attempt in range(attempts):
                if (
                    wait := (self.delay if delay is None else delay)
                    - time.monotonic()
                    + self._previous_request_time
                ) > 0:
                    logger.debug("wait %fs before request", wait)
                    time.sleep(wait)
                try:
                    response = self.session.request(
                        method,
                        url,
                        **payload,
                        headers=self._default_headers(),
                        allow_redirects=False,
                        timeout=self.timeout,
                    )
                except (requests.ConnectionError, requests.Timeout):
                    self._previous_request_time = time.monotonic()
                    if method != "GET" or attempt + 1 >= attempts:
                        raise
                    logger.warning(
                        "HH GET request failed; retrying (%d/%d)",
                        attempt + 1,
                        attempts,
                    )
                    if self.retry_backoff:
                        time.sleep(self.retry_backoff * (attempt + 1))
                    continue
                else:
                    self._previous_request_time = time.monotonic()
                    break

            try:
                # API не отдаёт Content-Length и может вернуть пустое тело
                # (например, при отклике на вакансию)
                try:
                    rv = response.json() if response.text else {}
                except json.JSONDecodeError as ex:
                    raise errors.BadResponse(
                        f"Can't decode JSON: {method} {url} ({response.status_code})"
                    ) from ex
            finally:
                logger.debug(
                    "%d %s %s with params: %.1000s",
                    response.status_code,
                    method,
                    url,
                    params or "-",
                )
        errors.ApiError.raise_for_status(response, rv)
        assert 300 > response.status_code >= 200, (
            f"Unexpected status code for {method} {url}: {response.status_code}"
        )
        return rv

    def get(self, *args, **kwargs) -> T:
        return self.request("GET", *args, **kwargs)

    def post(self, *args, **kwargs) -> T:
        return self.request("POST", *args, **kwargs)

    def put(self, *args, **kwargs) -> T:
        return self.request("PUT", *args, **kwargs)

    def delete(self, *args, **kwargs) -> T:
        return self.request("DELETE", *args, **kwargs)

    def resolve_url(self, url: str) -> str:
        return urljoin(self.base_url, url.lstrip("/"))


@dataclass
class OAuthClient(BaseClient):
    """OAuth 2.0 клиент для авторизации на hh.ru.

    Используется для получения и обновления access_token через
    Authorization Code Flow. По умолчанию применяет Android client credentials.
    """

    client_id: str | None = None
    client_secret: str | None = None
    _: dataclasses.KW_ONLY
    base_url: str = HH_OAUTH_URL
    state: str = ""
    scope: str = ""
    redirect_uri: str = ""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.client_id = self.client_id or ANDROID_CLIENT_ID
        self.client_secret = self.client_secret or ANDROID_CLIENT_SECRET

    @property
    def authorize_url(self) -> str:
        params = dict(
            client_id=self.client_id,
            redirect_uri=self.redirect_uri,
            response_type="code",
            scope=self.scope,
            state=self.state,
            # Без этого токен выпускается в роли последней сессии: аккаунт,
            # залогиненный как работодатель (0056), получал auth_type=employer.
            role="applicant",
        )
        params_qs = urlencode({k: v for k, v in params.items() if v})
        return self.resolve_url(f"/authorize?{params_qs}")

    def request_access_token(
        self, endpoint: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> AccessToken:
        tok = self.post(endpoint, params, **kw)
        return {
            "access_token": tok.get("access_token"),
            "refresh_token": tok.get("refresh_token"),
            "access_expires_at": int(time.time()) + tok.pop("expires_in", 0),
        }

    def authenticate(self, code: str) -> AccessToken:
        params = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "code": code,
            "grant_type": "authorization_code",
        }
        return self.request_access_token("/token", params)

    def refresh_access_token(self, refresh_token: str) -> AccessToken:
        # refresh_token можно использовать только один раз и только по
        # истечению срока действия access_token.
        return self.request_access_token(
            "/token",
            grant_type="refresh_token",
            refresh_token=refresh_token,
        )


@dataclass
class ApiClient(BaseClient):
    """Клиент hh.ru REST API с автоматическим обновлением access_token.

    При получении OAuth-ошибки 403 автоматически
    вызывает OAuth refresh и повторяет запрос. Токен не обязателен —
    часть эндпоинтов (информация о компании, справочники) доступна публично.
    """

    access_token: str | None = None
    refresh_token: str | None = None
    access_expires_at: int = 0
    _: dataclasses.KW_ONLY
    client_id: str | None = None
    client_secret: str | None = None
    base_url: str = HH_API_URL

    @property
    def is_access_expired(self) -> bool:
        return time.time() >= (self.access_expires_at or 0)

    @cached_property
    def oauth_client(self) -> OAuthClient:
        return OAuthClient(
            client_id=self.client_id,
            client_secret=self.client_secret,
            user_agent=self.user_agent,
            session=self.session,
            timeout=self.timeout,
            max_retries=self.max_retries,
            retry_backoff=self.retry_backoff,
        )

    def _default_headers(self) -> dict[str, str]:
        headers = super()._default_headers()
        if not self.access_token:
            return headers
        assert self.access_token.startswith("USER")
        return headers | {"authorization": f"Bearer {self.access_token}"}

    def request(
        self,
        method: AllowedMethods,
        endpoint: str,
        params: dict[str, Any] | None = None,
        delay: float | None = None,
        as_json: bool = False,
        **kwargs: Any,
    ) -> T:
        def do_request():
            return BaseClient.request(
                self, method, endpoint, params, delay, as_json, **kwargs
            )

        try:
            return do_request()
        except errors.Forbidden as ex:
            # HH also uses 403 for disabled chat actions. Those responses must
            # not consume refresh tokens or replay a forbidden write.
            if not ex.is_authentication_error or not self.refresh_token:
                raise
            logger.info("try to refresh access_token")
            try:
                self.refresh_access_token()
            except Exception as refresh_error:
                logger.warning("OAuth refresh failed: %s", refresh_error)
                raise ex from refresh_error
            return do_request()

    def handle_access_token(self, token: AccessToken) -> None:
        for field in ("access_token", "refresh_token", "access_expires_at"):
            if field in token and hasattr(self, field):
                setattr(self, field, token[field])

    def refresh_access_token(self) -> None:
        if not self.refresh_token:
            raise ValueError("Refresh token required.")
        token = self.oauth_client.refresh_access_token(self.refresh_token)
        self.handle_access_token(token)

    def get_access_token(self) -> AccessToken:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "access_expires_at": self.access_expires_at,
        }
