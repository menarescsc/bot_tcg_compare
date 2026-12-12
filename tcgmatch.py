"""Typed client for the TCGmatch API (https://api.tcgmatch.cl/v1).

Security rule enforced by the API: the key travels ONLY in the HTTP header
``Authorization: Bearer <key>``. A key that reaches a URL (query string or
path, even percent-encoded) is revoked on the spot by the platform. This
module therefore never passes the key through ``params`` or through string
interpolation into the request target, and double-checks it before sending.

Reference: https://developers.tcgmatch.cl/docs
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

import requests

DEFAULT_BASE_URL = "https://api.tcgmatch.cl/v1"
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_RETRIES = 2
# 503 advertises Retry-After values up to 60s; the bot must not freeze that long.
DEFAULT_MAX_RETRY_WAIT = 5.0

_CARD_ID_RE = re.compile(r"^\d{1,12}$")
_GAME_ID_RE = re.compile(r"^[a-z0-9-]{1,200}$")
_SEARCH_TYPE_VALUES = ("card", "sealed")

# Query parameter names that would put a key in the URL if ever populated.
_KEY_QUERY_PARAMS = ("api_key", "apikey", "key", "token", "access_token")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class TCGMatchError(Exception):
    """Base class for every TCGmatch failure."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        status: Optional[int] = None,
        request_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.request_id = request_id

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        parts = [self.message]
        if self.code:
            parts.append(f"code={self.code}")
        if self.status:
            parts.append(f"status={self.status}")
        if self.request_id:
            parts.append(f"request_id={self.request_id}")
        return " | ".join(parts)


class TCGMatchNotConfigured(TCGMatchError):
    """No ``TCGMATCH_API_KEY`` in the environment."""


class TCGMatchRequestError(TCGMatchError):
    """400 / 404 / 405: the request itself is wrong or the resource is missing."""


class TCGMatchAuthError(TCGMatchError):
    """401 / 403: missing, invalid or revoked key; suspended account; plan gate."""


class TCGMatchRateLimitError(TCGMatchError):
    """429: ``rate_limited`` (per second) or ``quota_exceeded`` (monthly credits)."""

    def __init__(self, message: str, *, retry_after: Optional[int] = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class TCGMatchServerError(TCGMatchError):
    """500 / 502 / 503: TCGmatch or the marketplace failed. Never charges credits."""


class TCGMatchProtocolError(TCGMatchError):
    """The response body did not match the documented schema."""


# --------------------------------------------------------------------------- #
# Payload helpers (strict typing)
# --------------------------------------------------------------------------- #
def _mapping(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TCGMatchProtocolError(f"{where}: expected an object, got {type(value).__name__}")
    return value


def _list(value: Any, where: str) -> Sequence[Any]:
    if not isinstance(value, list):
        raise TCGMatchProtocolError(f"{where}: expected an array, got {type(value).__name__}")
    return value


def _str(data: Mapping[str, Any], key: str, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise TCGMatchProtocolError(f"{where}.{key}: expected a string, got {type(value).__name__}")
    return value


def _opt_str(data: Mapping[str, Any], key: str, where: str) -> Optional[str]:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TCGMatchProtocolError(f"{where}.{key}: expected a string or null")
    return value


def _int(data: Mapping[str, Any], key: str, where: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TCGMatchProtocolError(f"{where}.{key}: expected an integer, got {type(value).__name__}")
    return value


def _opt_int(data: Mapping[str, Any], key: str, where: str) -> Optional[int]:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TCGMatchProtocolError(f"{where}.{key}: expected an integer or null")
    return value


def _bool(data: Mapping[str, Any], key: str, where: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise TCGMatchProtocolError(f"{where}.{key}: expected a boolean, got {type(value).__name__}")
    return value


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Game:
    id: str
    name: str

    @classmethod
    def from_payload(cls, payload: Any, where: str = "game") -> "Game":
        data = _mapping(payload, where)
        return cls(id=_str(data, "id", where), name=_str(data, "name", where))


@dataclass(frozen=True)
class SetRef:
    id: str
    name: str
    code: Optional[str] = None
    game_id: Optional[str] = None
    release_date: Optional[str] = None

    @classmethod
    def from_payload(cls, payload: Any, where: str = "set") -> "SetRef":
        data = _mapping(payload, where)
        return cls(
            id=_str(data, "id", where),
            name=_str(data, "name", where),
            code=_opt_str(data, "code", where),
            game_id=_opt_str(data, "game_id", where),
            release_date=_opt_str(data, "release_date", where),
        )


@dataclass(frozen=True)
class CardSummary:
    """One row of ``GET /v1/marketplace/cards``."""

    id: str
    name: str
    type: str
    game: Game
    set: Optional[SetRef]
    code: Optional[str]
    rarity: Optional[str]
    image: Optional[str]
    url: Optional[str]

    @classmethod
    def from_payload(cls, payload: Any, where: str = "card") -> "CardSummary":
        data = _mapping(payload, where)
        raw_set = data.get("set")
        return cls(
            id=_str(data, "id", where),
            name=_str(data, "name", where),
            type=_str(data, "type", where),
            game=Game.from_payload(data.get("game"), f"{where}.game"),
            set=None if raw_set is None else SetRef.from_payload(raw_set, f"{where}.set"),
            code=_opt_str(data, "code", where),
            rarity=_opt_str(data, "rarity", where),
            image=_opt_str(data, "image", where),
            url=_opt_str(data, "url", where),
        )


@dataclass(frozen=True)
class Pagination:
    page: int
    limit: int
    total: int
    total_pages: int
    has_more: bool

    @classmethod
    def from_payload(cls, payload: Any, where: str = "pagination") -> "Pagination":
        data = _mapping(payload, where)
        return cls(
            page=_int(data, "page", where),
            limit=_int(data, "limit", where),
            total=_int(data, "total", where),
            total_pages=_int(data, "total_pages", where),
            has_more=_bool(data, "has_more", where),
        )


@dataclass(frozen=True)
class CardSearch:
    cards: Sequence[CardSummary]
    pagination: Pagination


@dataclass(frozen=True)
class CardDetail:
    """Payload of ``GET /v1/marketplace/cards/{id}`` (no prices)."""

    id: str
    name: str
    type: str
    game: Game
    set: Optional[SetRef]
    number: Optional[str]
    code: Optional[str]
    rarity: Optional[str]
    artist: Optional[str]
    images: Sequence[str]
    url: Optional[str]

    @classmethod
    def from_payload(cls, payload: Any, where: str = "card") -> "CardDetail":
        data = _mapping(payload, where)
        raw_set = data.get("set")
        raw_images = data.get("images")
        images: Sequence[str] = []
        if raw_images is not None:
            images = tuple(
                _str(item, f"{where}.images[{index}]")
                for index, item in enumerate(_list(raw_images, f"{where}.images"))
            )
        return cls(
            id=_str(data, "id", where),
            name=_str(data, "name", where),
            type=_str(data, "type", where),
            game=Game.from_payload(data.get("game"), f"{where}.game"),
            set=None if raw_set is None else SetRef.from_payload(raw_set, f"{where}.set"),
            number=_opt_str(data, "number", where),
            code=_opt_str(data, "code", where),
            rarity=_opt_str(data, "rarity", where),
            artist=_opt_str(data, "artist", where),
            images=images,
            url=_opt_str(data, "url", where),
        )


@dataclass(frozen=True)
class CardPrice:
    """Payload of ``GET /v1/marketplace/cards/{id}/price``.

    ``market``/``low``/``high`` are ``null`` when no TCGmatch seller lists the
    card. Amounts are already in ``currency`` (CLP for this marketplace).
    """

    card_id: str
    currency: str
    market: Optional[int]
    low: Optional[int]
    high: Optional[int]
    listings: int

    @classmethod
    def from_payload(cls, payload: Any, where: str = "price") -> "CardPrice":
        data = _mapping(payload, where)
        currency = _str(data, "currency", where)
        return cls(
            card_id=_str(data, "card_id", where),
            currency=currency,
            market=_opt_int(data, "market", where),
            low=_opt_int(data, "low", where),
            high=_opt_int(data, "high", where),
            listings=_int(data, "listings", where),
        )


@dataclass(frozen=True)
class Plan:
    code: str
    name: str
    credits_included: int
    hard_cap: bool
    rate_limit_per_sec: int

    @classmethod
    def from_payload(cls, payload: Any, where: str = "plan") -> "Plan":
        data = _mapping(payload, where)
        return cls(
            code=_str(data, "code", where),
            name=_str(data, "name", where),
            credits_included=_int(data, "credits_included", where),
            hard_cap=_bool(data, "hard_cap", where),
            rate_limit_per_sec=_int(data, "rate_limit_per_sec", where),
        )


@dataclass(frozen=True)
class Usage:
    """Payload of ``GET /v1/account/usage`` (0 credits, never rate-capped by quota)."""

    plan: Plan
    period: str
    credits_used: int
    credits_remaining: int
    credits_over: int

    @classmethod
    def from_payload(cls, payload: Any, where: str = "usage") -> "Usage":
        data = _mapping(payload, where)
        return cls(
            plan=Plan.from_payload(data.get("plan"), f"{where}.plan"),
            period=_str(data, "period", where),
            credits_used=_int(data, "credits_used", where),
            credits_remaining=_int(data, "credits_remaining", where),
            credits_over=_int(data, "credits_over", where),
        )


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class TCGMatchClient:
    """Small, strict, retry-aware client for the TCGmatch v1 API."""

    def __init__(
        self,
        api_key: Optional[str],
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_retry_wait: float = DEFAULT_MAX_RETRY_WAIT,
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if base_url.endswith("/"):
            base_url = base_url.rstrip("/")
        self.base_url = base_url
        self.api_key = (api_key or "").strip() or None
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.max_retry_wait = max_retry_wait
        self._session = session or requests.Session()
        self._sleep = sleep

    # -- configuration ---------------------------------------------------- #
    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, **kwargs: Any) -> "TCGMatchClient":
        source = os.environ if env is None else env
        return cls(source.get("TCGMATCH_API_KEY"), **kwargs)

    @property
    def is_configured(self) -> bool:
        return self.api_key is not None

    # -- plumbing --------------------------------------------------------- #
    def _headers(self) -> dict:
        # The ONLY place the key is ever attached to a request.
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "BotTCGCompare/1.0",
        }

    @staticmethod
    def _check_no_key_in_url(url: str, params: Optional[Mapping[str, Any]]) -> None:
        """Belt-and-braces guard: a key in the URL revokes the key immediately."""
        lowered = url.lower()
        if "tcgm_live_" in lowered or "tcgm_test_" in lowered:
            raise TCGMatchRequestError("refusing to send: the API key would travel in the URL", code="key_in_query")
        if params:
            for name in params:
                if name.lower() in _KEY_QUERY_PARAMS:
                    raise TCGMatchRequestError(
                        f"refusing to send: query parameter '{name}' would put the key in the URL",
                        code="key_in_query",
                    )

    @staticmethod
    def _retry_after(response: requests.Response) -> Optional[int]:
        raw = response.headers.get("Retry-After")
        if raw is None:
            return None
        try:
            return max(0, int(raw))
        except ValueError:
            return None

    @staticmethod
    def _error_payload(response: requests.Response) -> tuple[Optional[str], str, Optional[str], Optional[str]]:
        code: Optional[str] = None
        message = response.text.strip()[:300] or response.reason or "unexpected response"
        request_id: Optional[str] = response.headers.get("X-Request-Id")
        parameter: Optional[str] = None
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, Mapping):
            error = body.get("error")
            if isinstance(error, Mapping):
                raw_code = error.get("code")
                raw_message = error.get("message")
                raw_request_id = error.get("request_id")
                raw_parameter = error.get("parameter")
                if isinstance(raw_code, str):
                    code = raw_code
                if isinstance(raw_message, str) and raw_message:
                    message = raw_message
                if isinstance(raw_request_id, str):
                    request_id = raw_request_id
                if isinstance(raw_parameter, str):
                    parameter = raw_parameter
        if parameter:
            message = f"{message} (parameter: {parameter})"
        return code, message, request_id, parameter

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        code, message, request_id, _ = TCGMatchClient._error_payload(response)
        status = response.status_code
        kwargs = {"code": code, "status": status, "request_id": request_id}
        if status in (401, 403):
            raise TCGMatchAuthError(message, **kwargs)
        if status == 429:
            raise TCGMatchRateLimitError(message, retry_after=TCGMatchClient._retry_after(response), **kwargs)
        if status in (500, 502, 503):
            raise TCGMatchServerError(message, **kwargs)
        if status in (400, 404, 405):
            raise TCGMatchRequestError(message, **kwargs)
        raise TCGMatchError(message, **kwargs)

    def _get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> tuple[Mapping[str, Any], Mapping[str, str]]:
        if not path.startswith("/"):
            raise ValueError("path must start with '/'")
        if not self.api_key:
            raise TCGMatchNotConfigured("TCGMATCH_API_KEY is not set")
        if "?" in path or "#" in path:
            raise ValueError("path must not carry a query string; pass params instead")

        url = f"{self.base_url}{path}"
        self._check_no_key_in_url(url, params)

        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._session.get(
                    url,
                    params=dict(params) if params else None,
                    headers=self._headers(),
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_error = TCGMatchServerError(f"network error calling {path}: {exc}")
                if attempt < self.max_retries:
                    self._sleep(0.5)
                    continue
                raise last_error from exc

            if response.status_code == 200:
                try:
                    body = response.json()
                except ValueError as exc:
                    raise TCGMatchProtocolError(f"{path}: response is not valid JSON") from exc
                if not isinstance(body, Mapping):
                    raise TCGMatchProtocolError(f"{path}: expected a JSON object")
                return body, response.headers

            try:
                self._raise_for_status(response)
            except TCGMatchRateLimitError as exc:
                # rate_limited is transient (Retry-After); quota_exceeded is not.
                if exc.code == "rate_limited" and attempt < self.max_retries:
                    self._sleep(min(exc.retry_after or 1, self.max_retry_wait))
                    last_error = exc
                    continue
                raise
            except TCGMatchServerError as exc:
                if attempt < self.max_retries:
                    wait = self._retry_after(response) or 1
                    self._sleep(min(wait, self.max_retry_wait))
                    last_error = exc
                    continue
                raise

        raise last_error if last_error else TCGMatchServerError("retries exhausted")

    # -- endpoints -------------------------------------------------------- #
    @staticmethod
    def _validate_card_id(card_id: Any) -> str:
        if isinstance(card_id, int):
            card_id = str(card_id)
        if not isinstance(card_id, str) or not _CARD_ID_RE.match(card_id):
            raise ValueError(f"card id must match {_CARD_ID_RE.pattern} (got {card_id!r})")
        return str(int(card_id))  # normalize leading zeros: 0123 -> 123

    @staticmethod
    def _validate_game_id(game: str) -> str:
        if not isinstance(game, str) or not _GAME_ID_RE.match(game):
            raise ValueError(f"game id must match {_GAME_ID_RE.pattern} (got {game!r})")
        return game

    def list_games(self) -> Sequence[Game]:
        """GET /v1/marketplace/games — 1 credit."""
        body, _ = self._get("/marketplace/games")
        payload = _list(body.get("data"), "games.data")
        return tuple(Game.from_payload(item, f"games.data[{i}]") for i, item in enumerate(payload))

    def list_sets(self, game: str) -> Sequence[Mapping[str, Any]]:
        """GET /v1/marketplace/games/{game}/sets — 1 credit. Kept generic on purpose."""
        game_id = self._validate_game_id(game)
        body, _ = self._get(f"/marketplace/games/{game_id}/sets")
        payload = _list(body.get("data"), "sets.data")
        return tuple(_mapping(item, f"sets.data[{i}]") for i, item in enumerate(payload))

    def search_cards(
        self,
        q: str,
        *,
        game: Optional[str] = None,
        set_id: Optional[str] = None,
        result_type: str = "card",
        page: int = 1,
        limit: int = 20,
    ) -> CardSearch:
        """GET /v1/marketplace/cards — 1 credit (up to 100 results per call)."""
        if not isinstance(q, str) or not q.strip():
            raise ValueError("q must be a non-empty string")
        if len(q) > 200:
            raise ValueError("q must be at most 200 characters")
        if result_type not in _SEARCH_TYPE_VALUES:
            raise ValueError(f"result_type must be one of {_SEARCH_TYPE_VALUES}")
        if not isinstance(page, int) or not 1 <= page <= 1000:
            raise ValueError("page must be between 1 and 1000")
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if page * limit > 1000:
            raise ValueError("page * limit must not exceed 1000")

        params: dict[str, Any] = {"q": q.strip(), "type": result_type, "page": page, "limit": limit}
        if game is not None:
            params["game"] = self._validate_game_id(game)
        if set_id is not None:
            params["set"] = self._validate_game_id(set_id)

        body, _ = self._get("/marketplace/cards", params)
        payload = _list(body.get("data"), "cards.data")
        cards = tuple(CardSummary.from_payload(item, f"cards.data[{i}]") for i, item in enumerate(payload))
        pagination = Pagination.from_payload(body.get("pagination"))
        return CardSearch(cards=cards, pagination=pagination)

    def get_card(self, card_id: str) -> CardDetail:
        """GET /v1/marketplace/cards/{id} — 1 credit."""
        normalized = self._validate_card_id(card_id)
        body, _ = self._get(f"/marketplace/cards/{normalized}")
        return CardDetail.from_payload(body.get("data"))

    def get_card_price(self, card_id: str) -> CardPrice:
        """GET /v1/marketplace/cards/{id}/price — 3 credits with data, 1 when empty."""
        normalized = self._validate_card_id(card_id)
        body, _ = self._get(f"/marketplace/cards/{normalized}/price")
        return CardPrice.from_payload(body.get("data"))

    def get_usage(self) -> Usage:
        """GET /v1/account/usage — 0 credits, never blocked by a spent quota."""
        body, _ = self._get("/account/usage")
        return Usage.from_payload(body.get("data"))
