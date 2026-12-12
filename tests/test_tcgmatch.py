"""Unit tests for the TCGmatch client: strict parsing, auth, retries, limits."""

from __future__ import annotations

import json

import pytest
import requests

from tcgmatch import (
    TCGMatchAuthError,
    TCGMatchClient,
    TCGMatchError,
    TCGMatchNotConfigured,
    TCGMatchProtocolError,
    TCGMatchRateLimitError,
    TCGMatchRequestError,
    TCGMatchServerError,
)

KEY = "tcgm_live_UNITTEST_000"


def make_response(status=200, body=None, headers=None, text="", reason="OK"):
    response = requests.Response()
    response.status_code = status
    response.reason = reason
    if body is not None:
        response._content = json.dumps(body).encode("utf-8")
        response.headers["Content-Type"] = "application/json"
    else:
        response._content = text.encode("utf-8")
    for key, value in (headers or {}).items():
        response.headers[key] = value
    return response


def error_body(code, message, parameter=None, request_id="req-1"):
    payload = {"error": {"code": code, "message": message, "request_id": request_id}}
    if parameter:
        payload["error"]["parameter"] = parameter
    return payload


class FakeSession:
    """Queue-driven stand-in for requests.Session."""

    def __init__(self, *items):
        self.items = list(items)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        if not self.items:
            raise AssertionError("no more fake responses queued")
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_client(*items, key=KEY, **kwargs):
    kwargs.setdefault("max_retries", 0)
    sleeps = []
    session = FakeSession(*items)
    client = TCGMatchClient(key, session=session, sleep=sleeps.append, **kwargs)
    return client, session, sleeps


USAGE_PAYLOAD = {
    "data": {
        "plan": {
            "code": "gratis",
            "name": "Gratis",
            "credits_included": 1000,
            "hard_cap": True,
            "rate_limit_per_sec": 2,
        },
        "period": "2026-12",
        "credits_used": 120,
        "credits_remaining": 880,
        "credits_over": 0,
    }
}

SEARCH_PAYLOAD = {
    "data": [
        {
            "id": "123456",
            "name": "Pikachu ex",
            "type": "card",
            "game": {"id": "pokemon", "name": "Pokémon"},
            "set": {"id": "surging-sparks", "name": "Surging Sparks", "code": "SSP"},
            "code": "SSP 057",
            "rarity": "Double Rare",
            "image": None,
            "url": "https://tcgmatch.cl/producto/catalogo/123456",
        }
    ],
    "pagination": {"page": 1, "limit": 20, "total": 214, "total_pages": 11, "has_more": True},
}


# --------------------------------------------------------------------------- #
# Configuration and authentication
# --------------------------------------------------------------------------- #
def test_from_env_reads_key():
    client = TCGMatchClient.from_env({"TCGMATCH_API_KEY": "  tcgm_live_abc  "})
    assert client.is_configured is True
    assert client.api_key == "tcgm_live_abc"


def test_missing_key_is_not_configured():
    client = TCGMatchClient.from_env({})
    assert client.is_configured is False
    with pytest.raises(TCGMatchNotConfigured):
        client.get_usage()


def test_key_travels_only_in_authorization_header():
    client, session, _ = make_client(make_response(body=USAGE_PAYLOAD))
    client.get_usage()

    call = session.calls[0]
    assert call["headers"]["Authorization"] == f"Bearer {KEY}"
    # The key must never appear in the URL nor in the query string.
    assert KEY not in call["url"]
    assert not call["params"]
    assert call["url"] == "https://api.tcgmatch.cl/v1/account/usage"
    assert call["timeout"] == 15.0


def test_guard_rejects_key_in_url():
    with pytest.raises(TCGMatchRequestError) as exc:
        TCGMatchClient._check_no_key_in_url("https://api.tcgmatch.cl/v1/x?api_key=tcgm_live_1", None)
    assert exc.value.code == "key_in_query"


def test_guard_rejects_key_like_query_params():
    with pytest.raises(TCGMatchRequestError) as exc:
        TCGMatchClient._check_no_key_in_url("https://api.tcgmatch.cl/v1/x", {"token": "abc"})
    assert exc.value.code == "key_in_query"


def test_query_string_in_path_is_rejected():
    client, session, _ = make_client()
    with pytest.raises(ValueError):
        client._get("/marketplace/cards?q=pikachu")
    assert session.calls == []


# --------------------------------------------------------------------------- #
# Successful payloads
# --------------------------------------------------------------------------- #
def test_usage_parses_documented_shape():
    client, _, _ = make_client(make_response(body=USAGE_PAYLOAD))
    uso = client.get_usage()

    assert uso.plan.code == "gratis"
    assert uso.plan.credits_included == 1000
    assert uso.plan.rate_limit_per_sec == 2
    assert uso.period == "2026-12"
    assert uso.credits_used == 120
    assert uso.credits_remaining == 880
    assert uso.credits_over == 0


def test_search_sends_parameters_and_parses_pagination():
    client, session, _ = make_client(make_response(body=SEARCH_PAYLOAD))
    resultado = client.search_cards("pikachu", game="pokemon", limit=20)

    params = session.calls[0]["params"]
    assert params == {"q": "pikachu", "type": "card", "page": 1, "limit": 20, "game": "pokemon"}
    assert KEY not in json.dumps(params)

    assert resultado.pagination.total == 214
    assert resultado.pagination.has_more is True
    carta = resultado.cards[0]
    assert carta.id == "123456"
    assert carta.game.id == "pokemon"
    assert carta.set.code == "SSP"
    assert carta.image is None
    assert carta.url.endswith("/123456")


def test_price_parses_null_market():
    body = {"data": {"card_id": "123", "currency": "CLP", "market": None, "low": None, "high": None, "listings": 0}}
    client, _, _ = make_client(make_response(body=body))
    precio = client.get_card_price("123")

    assert precio.currency == "CLP"
    assert precio.market is None
    assert precio.listings == 0


def test_price_parses_market_values():
    body = {"data": {"card_id": "123", "currency": "CLP", "market": 1800, "low": 1000, "high": 3000, "listings": 4}}
    client, session, _ = make_client(make_response(body=body))
    precio = client.get_card_price("0123")

    assert (precio.market, precio.low, precio.high, precio.listings) == (1800, 1000, 3000, 4)
    # Leading zeros are normalised: 0123 -> 123, and the id goes in the path.
    assert session.calls[0]["url"] == "https://api.tcgmatch.cl/v1/marketplace/cards/123/price"


def test_list_games_parses():
    body = {"data": [{"id": "pokemon", "name": "Pokémon"}, {"id": "magic", "name": "Magic the gathering"}]}
    client, _, _ = make_client(make_response(body=body))
    juegos = client.list_games()

    assert [j.id for j in juegos] == ["pokemon", "magic"]


# --------------------------------------------------------------------------- #
# Local argument validation (no HTTP call is wasted)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "kwargs",
    [
        {"q": ""},
        {"q": "x" * 201},
        {"q": "pikachu", "limit": 0},
        {"q": "pikachu", "limit": 101},
        {"q": "pikachu", "page": 0},
        {"q": "pikachu", "page": 1001},
        {"q": "pikachu", "page": 11, "limit": 100},
        {"q": "pikachu", "result_type": "banana"},
    ],
)
def test_search_validates_arguments_before_calling(kwargs):
    client, session, _ = make_client()
    with pytest.raises(ValueError):
        client.search_cards(**kwargs)
    assert session.calls == []


@pytest.mark.parametrize("card_id", ["", "abc", "1234567890123", "-1", None])
def test_invalid_card_id_is_rejected(card_id):
    client, session, _ = make_client()
    with pytest.raises(ValueError):
        client.get_card(card_id)
    assert session.calls == []


def test_invalid_game_id_is_rejected():
    client, session, _ = make_client()
    with pytest.raises(ValueError):
        client.search_cards("pikachu", game="Pokemon!")
    assert session.calls == []


# --------------------------------------------------------------------------- #
# Error handling
# --------------------------------------------------------------------------- #
def test_401_missing_key_raises_auth_error():
    client, _, _ = make_client(
        make_response(status=401, body=error_body("missing_key", "Falta Authorization: Bearer."))
    )
    with pytest.raises(TCGMatchAuthError) as exc:
        client.get_usage()
    assert exc.value.code == "missing_key"
    assert exc.value.status == 401
    assert exc.value.request_id == "req-1"


def test_403_plan_required_raises_auth_error():
    client, _, _ = make_client(
        make_response(
            status=403,
            body={"error": {"code": "plan_required", "message": "Tu plan no incluye esto.", "module": "market", "min_plan": "esencial"}},
        )
    )
    with pytest.raises(TCGMatchAuthError) as exc:
        client.get_card_price("1")
    assert exc.value.code == "plan_required"


def test_404_raises_request_error():
    client, _, _ = make_client(make_response(status=404, body=error_body("not_found", "No existe.")))
    with pytest.raises(TCGMatchRequestError) as exc:
        client.get_card("999999")
    assert exc.value.status == 404


def test_400_invalid_parameter_mentions_the_parameter():
    client, _, _ = make_client(
        make_response(status=400, body=error_body("invalid_parameter", "limit va entre 1 y 100.", parameter="limit"))
    )
    with pytest.raises(TCGMatchRequestError) as exc:
        client.get_usage()
    assert "limit" in str(exc.value)


def test_429_rate_limited_retries_and_then_succeeds():
    client, session, sleeps = make_client(
        make_response(status=429, body=error_body("rate_limited", "Demasiadas llamadas."), headers={"Retry-After": "1"}),
        make_response(body=USAGE_PAYLOAD),
        max_retries=2,
    )
    uso = client.get_usage()

    assert uso.credits_used == 120
    assert len(session.calls) == 2
    assert sleeps == [1]


def test_429_rate_limited_gives_up_after_max_retries():
    too_many = make_response(status=429, body=error_body("rate_limited", "slow down"), headers={"Retry-After": "1"})
    client, session, _ = make_client(too_many, too_many, max_retries=1)
    with pytest.raises(TCGMatchRateLimitError) as exc:
        client.get_usage()
    assert exc.value.retry_after == 1
    assert len(session.calls) == 2


def test_429_quota_exceeded_is_not_retried():
    client, session, sleeps = make_client(
        make_response(status=429, body=error_body("quota_exceeded", "Créditos del mes agotados.")),
        make_response(body=USAGE_PAYLOAD),
        max_retries=3,
    )
    with pytest.raises(TCGMatchRateLimitError) as exc:
        client.get_usage()
    assert exc.value.code == "quota_exceeded"
    assert len(session.calls) == 1  # retrying a spent quota only burns time
    assert sleeps == []


def test_500_is_retried_then_raises_server_error():
    failure = make_response(status=500, body=error_body("internal_error", "Falla nuestra."))
    client, session, sleeps = make_client(failure, failure, max_retries=1)
    with pytest.raises(TCGMatchServerError) as exc:
        client.get_usage()
    assert exc.value.status == 500
    assert len(session.calls) == 2
    assert sleeps == [1]


def test_503_respects_retry_after_but_caps_the_wait():
    unavailable = make_response(
        status=503, body=error_body("unavailable", "Ocupado."), headers={"Retry-After": "60"}
    )
    client, _, sleeps = make_client(unavailable, make_response(body=USAGE_PAYLOAD), max_retries=1, max_retry_wait=5)
    client.get_usage()
    assert sleeps == [5]  # never block the bot for a full minute


def test_502_after_retries_raises_server_error():
    upstream = make_response(status=502, body=error_body("upstream_error", "Marketplace caído."))
    client, _, _ = make_client(upstream, upstream, max_retries=1)
    with pytest.raises(TCGMatchServerError) as exc:
        client.get_usage()
    assert exc.value.code == "upstream_error"


def test_network_error_becomes_server_error():
    client, _, _ = make_client(requests.ConnectionError("boom"), max_retries=0)
    with pytest.raises(TCGMatchServerError):
        client.get_usage()


def test_non_json_success_body_is_a_protocol_error():
    client, _, _ = make_client(make_response(text="<html>no es json</html>"))
    with pytest.raises(TCGMatchProtocolError):
        client.get_usage()


@pytest.mark.parametrize(
    "payload",
    [
        {"data": "no-un-objeto"},
        {"data": {"plan": "gratis"}},
        {"data": {"plan": {"code": "gratis", "name": "Gratis", "credits_included": "mil", "hard_cap": True, "rate_limit_per_sec": 2}, "period": "2026-12", "credits_used": 1, "credits_remaining": 2, "credits_over": 0}},
        {"data": {"plan": {"code": "gratis", "name": "Gratis", "credits_included": 1000, "hard_cap": True, "rate_limit_per_sec": 2}, "period": "2026-12", "credits_used": True, "credits_remaining": 2, "credits_over": 0}},
        {"data": {"plan": {"code": "gratis", "name": "Gratis", "credits_included": 1000, "hard_cap": True, "rate_limit_per_sec": 2}, "period": "2026-12", "credits_used": 1}},
    ],
)
def test_malformed_payload_raises_protocol_error(payload):
    client, _, _ = make_client(make_response(body=payload))
    with pytest.raises(TCGMatchProtocolError):
        client.get_usage()


def test_error_without_json_body_still_raises():
    client, _, _ = make_client(make_response(status=500, text="Internal Server Error", reason="Internal Server Error"))
    with pytest.raises(TCGMatchServerError) as exc:
        client.get_usage()
    assert exc.value.request_id is None


def test_base_url_trailing_slash_is_normalised():
    client = TCGMatchClient(KEY, base_url="https://api.tcgmatch.cl/v1/")
    assert client.base_url == "https://api.tcgmatch.cl/v1"


def test_every_error_subclasses_tcgmatch_error():
    assert issubclass(TCGMatchAuthError, TCGMatchError)
    assert issubclass(TCGMatchRateLimitError, TCGMatchError)
    assert issubclass(TCGMatchServerError, TCGMatchError)
    assert issubclass(TCGMatchProtocolError, TCGMatchError)
