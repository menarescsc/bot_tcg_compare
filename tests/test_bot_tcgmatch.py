"""Integration tests: how the bot picks a TCGmatch card, formats it and falls back."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import bot
from tcgmatch import (
    CardPrice,
    CardSummary,
    Game,
    SetRef,
    TCGMatchClient,
    TCGMatchRateLimitError,
    TCGMatchServerError,
)


def make_card(card_id, name, *, code=None, type_="card", set_name=None, rarity=None, url=None, game="pokemon"):
    return CardSummary(
        id=str(card_id),
        name=name,
        type=type_,
        game=Game(id=game, name=game.title()),
        set=None if set_name is None else SetRef(id="set-1", name=set_name, code=(code or "").split()[0] if code else None),
        code=code,
        rarity=rarity,
        image=None,
        url=url,
    )


def make_price(**overrides):
    base = {"card_id": "123456", "currency": "CLP", "market": 1800, "low": 1000, "high": 3000, "listings": 4}
    base.update(overrides)
    return CardPrice(**base)


class FakeTCGMatchClient:
    def __init__(self, *, configured=True, cards=None, price=None, error=None, games=None):
        self.is_configured = configured
        self._cards = cards or []
        self._price = price
        self._error = error
        self._games = games or [Game(id="pokemon", name="Pokémon"), Game(id="magic", name="Magic the gathering")]
        self.search_calls = []
        self.price_calls = []

    def list_games(self):
        if self._error:
            raise self._error
        return self._games

    def search_cards(self, q, **kwargs):
        self.search_calls.append((q, kwargs))
        if self._error:
            raise self._error
        return SimpleNamespace(cards=list(self._cards), pagination=SimpleNamespace(total=len(self._cards)))

    def get_card_price(self, card_id):
        self.price_calls.append(card_id)
        if self._error:
            raise self._error
        return self._price


@pytest.fixture
def juegos_catalogo(monkeypatch):
    monkeypatch.setattr(
        bot,
        "_tcgmatch_catalogo_juegos",
        lambda: [Game(id="pokemon", name="Pokémon"), Game(id="magic", name="Magic the gathering"), Game(id="mitos-y-leyendas", name="Mitos y leyendas")],
    )


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch):
    monkeypatch.setattr(bot, "_TCGMATCH_JUEGOS_CACHE", {"juegos": None, "ts": 0.0})


# --------------------------------------------------------------------------- #
# Matching helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "entrada,esperado",
    [
        ("SSP 057", "57"),
        ("4/102", "4"),
        ("057/191", "57"),
        ("BT3-092", "92"),
        ("007", "7"),
        ("", None),
        ("   ", None),
        ("sin numeros", None),
    ],
)
def test_extraer_numero_carta(entrada, esperado):
    assert bot._extraer_numero_carta(entrada) == esperado


def test_numero_coincide_con_codigo_tcgmatch():
    carta = make_card(1, "Pikachu", code="SSP 057")
    assert bot._numero_coincide(carta, "57") is True
    assert bot._numero_coincide(carta, "99") is False
    assert bot._numero_coincide(carta, None) is False


def test_mejor_carta_prefiere_nombre_exacto():
    cards = [
        make_card(1, "Pikachu ex"),
        make_card(2, "Pikachu"),
        make_card(3, "Ultra Ball"),
    ]
    elegida = bot._tcgmatch_mejor_carta(cards, "pikachu", "")
    assert elegida.id == "2"


def test_mejor_carta_usa_el_numero_de_coleccion():
    cards = [
        make_card(1, "Charizard", code="BS 4"),
        make_card(2, "Charizard", code="BS 99"),
    ]
    elegida = bot._tcgmatch_mejor_carta(cards, "charizard", "4/102")
    assert elegida.id == "1"


def test_mejor_carta_sin_coincidencia_devuelve_none():
    assert bot._tcgmatch_mejor_carta([], "pikachu", "") is None
    assert bot._tcgmatch_mejor_carta([make_card(1, "Ultra Ball")], "pikachu", "") is None


def test_mejor_carta_descarta_productos_sellados():
    cards = [make_card(1, "Pikachu", type_="sealed"), make_card(2, "Pikachu", type_="card")]
    assert bot._tcgmatch_mejor_carta(cards, "pikachu", "").id == "2"


# --------------------------------------------------------------------------- #
# Game id mapping
# --------------------------------------------------------------------------- #
def test_juego_id_traduce_mtg_a_magic(juegos_catalogo):
    assert bot._tcgmatch_juego_id("mtg") == "magic"


def test_juego_id_reconoce_pokemon(juegos_catalogo):
    assert bot._tcgmatch_juego_id("pokemon") == "pokemon"


def test_juego_id_desconocido_no_consulta(juegos_catalogo):
    # 'otro' never reaches the API: no search, no credits burned.
    assert bot._tcgmatch_juego_id("otro") is None


def test_juego_id_sin_catalogo_propaga_el_error(monkeypatch):
    def boom():
        raise TCGMatchServerError("caido", status=503)

    monkeypatch.setattr(bot, "_tcgmatch_catalogo_juegos", boom)
    with pytest.raises(TCGMatchServerError):
        bot._tcgmatch_juego_id("pokemon")


# --------------------------------------------------------------------------- #
# Message rendering
# --------------------------------------------------------------------------- #
def test_bloque_incluye_precio_clp_y_enlace():
    carta = make_card(123456, "Pikachu ex", code="SSP 057", set_name="Surging Sparks", rarity="Double Rare", url="https://tcgmatch.cl/producto/catalogo/123456")
    bloque = bot._tcgmatch_bloque(carta, make_price())

    assert "*Pikachu ex*" in bloque
    assert "*Mercado:* $1.800 CLP" in bloque
    assert "_Trade 80%:_ $1.440 CLP" in bloque
    assert "*Mínimo:* $1.000 CLP" in bloque
    assert "*Máximo:* $3.000 CLP" in bloque
    assert "_Publicaciones:_ 4" in bloque
    assert "Surging Sparks SSP 057" in bloque
    assert "https://tcgmatch.cl/producto/catalogo/123456" in bloque
    # Prices arrive in CLP: no USD conversion, no dollar reference line.
    assert "Dólar" not in bloque
    assert "USD" not in bloque


def test_bloque_sin_publicaciones_lo_dice():
    carta = make_card(1, "Charizard", url="https://tcgmatch.cl/producto/catalogo/1")
    bloque = bot._tcgmatch_bloque(carta, make_price(market=None, low=None, high=None, listings=0))
    assert "_Sin publicaciones activas en TCGmatch hoy._" in bloque
    assert "Mercado" not in bloque


def test_bloque_sin_enlace_no_agrega_linea_vacia():
    carta = make_card(1, "Charizard", url=None)
    bloque = bot._tcgmatch_bloque(carta, make_price())
    assert not bloque.endswith("\n")


def test_bloque_escapa_markdown_en_texto_dinamico():
    # Telegram's legacy Markdown parser throws on unescaped _ or * in card names.
    carta = make_card(1, "Champion's _Deck_ *otro*", code="SET_1 *rara*", set_name="Set", url=None)
    bloque = bot._tcgmatch_bloque(carta, make_price())
    assert r"\_Deck\_" in bloque
    assert r"\*otro\*" in bloque
    assert r"SET\_1 \*rara\*" in bloque


# --------------------------------------------------------------------------- #
# _tcgmatch_precio: happy path and fallbacks
# --------------------------------------------------------------------------- #
def test_precio_devuelve_bloque_cuando_hay_datos(monkeypatch, juegos_catalogo):
    carta = make_card(123456, "Pikachu ex", code="SSP 057", set_name="Surging Sparks", url="https://tcgmatch.cl/x")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Pikachu ex", "057/191")

    assert salida is not None
    assert "Mercado" in salida
    assert fake.search_calls == [("Pikachu ex", {"game": "pokemon", "limit": 20})]
    assert fake.price_calls == ["123456"]


def test_precio_sin_llave_no_llama_a_nada(monkeypatch):
    fake = FakeTCGMatchClient(configured=False, price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    assert bot._tcgmatch_precio("pokemon", "Pikachu", "") is None
    assert fake.search_calls == []
    assert fake.price_calls == []


def test_precio_juego_no_soportado_no_gasta_creditos(monkeypatch, juegos_catalogo):
    fake = FakeTCGMatchClient(cards=[make_card(1, "X")], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    assert bot._tcgmatch_precio("otro", "Carta rara", "") is None
    assert fake.search_calls == []


def test_precio_sin_coincidencias_no_pide_precio(monkeypatch, juegos_catalogo):
    fake = FakeTCGMatchClient(cards=[], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    assert bot._tcgmatch_precio("pokemon", "Pikachu", "") is None
    assert fake.price_calls == []  # 1 credit spent, not 4


def test_precio_sin_publicaciones_cae_a_las_demas_fuentes(monkeypatch, juegos_catalogo):
    carta = make_card(1, "Pikachu")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price(market=None, low=None, high=None, listings=0))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    assert bot._tcgmatch_precio("pokemon", "Pikachu", "") is None


@pytest.mark.parametrize(
    "error",
    [
        TCGMatchRateLimitError("sin creditos", code="quota_exceeded", status=429),
        TCGMatchServerError("caido", status=503),
    ],
)
def test_precio_con_error_de_api_no_corta_la_consulta(monkeypatch, juegos_catalogo, error, capsys):
    fake = FakeTCGMatchClient(cards=[make_card(1, "Pikachu")], price=make_price(), error=error)
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    assert bot._tcgmatch_precio("pokemon", "Pikachu", "") is None
    assert "[tcgmatch] fallback" in capsys.readouterr().out


def test_precio_con_catalogo_caído_no_lanza(monkeypatch):
    fake = FakeTCGMatchClient(error=TCGMatchServerError("caido", status=500))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)
    monkeypatch.setattr(bot, "_tcgmatch_catalogo_juegos", fake.list_games)

    assert bot._tcgmatch_precio("pokemon", "Pikachu", "") is None


# --------------------------------------------------------------------------- #
# consultar_precios wiring
# --------------------------------------------------------------------------- #
def test_consultar_precios_usa_tcgmatch_como_fuente_primaria(monkeypatch, juegos_catalogo):
    carta = make_card(7, "Lightning Bolt", code="LEA 141", set_name="Alpha", url="https://tcgmatch.cl/x")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price(market=2500, low=2000, high=3000, listings=7))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    def sin_dolar():
        raise AssertionError("TCGmatch no debe requerir conversion de divisa")

    monkeypatch.setattr(bot, "obtener_dolar_info", sin_dolar)

    salida = bot.consultar_precios({"juego": "mtg", "nombre": "Lightning Bolt", "numero": "141"})
    assert "Lightning Bolt" in salida
    assert "$2.500 CLP" in salida
    assert fake.search_calls[0][1]["game"] == "magic"


def test_consultar_precios_cae_a_scryfall_si_tcgmatch_falla(monkeypatch, juegos_catalogo):
    fake = FakeTCGMatchClient(error=TCGMatchServerError("caido", status=500))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)
    monkeypatch.setattr(bot, "obtener_dolar_info", lambda: (950.0, "2026-12-12"))

    def sin_red(*args, **kwargs):
        raise AssertionError("no deberia salir a la red en este test")

    monkeypatch.setattr(bot.requests, "get", sin_red)

    salida = bot.consultar_precios({"juego": "lorcana", "nombre": "Carta Inexistente", "numero": ""})
    # Sin TCGmatch y sin red, llega al mensaje generico de busqueda.
    assert "Carta Inexistente" in salida
    assert "TCGplayer" in salida


# --------------------------------------------------------------------------- #
# /tcg_usage
# --------------------------------------------------------------------------- #
class FakeMessage:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, **kwargs):
        self.sent.append((text, kwargs))


def fake_update(user_id=None):
    return SimpleNamespace(
        effective_user=None if user_id is None else SimpleNamespace(id=user_id),
        message=FakeMessage(),
    )


def test_ids_admin_se_leen_de_la_variable_de_entorno(monkeypatch):
    monkeypatch.setenv("TCGMATCH_ADMIN_USER_IDS", "111, 222 ,abc,333")
    assert bot._ids_admin_tcgmatch() == {111, 222, 333}


def test_ids_admin_vacio_sin_variable(monkeypatch):
    monkeypatch.delenv("TCGMATCH_ADMIN_USER_IDS", raising=False)
    assert bot._ids_admin_tcgmatch() == set()


def test_tcg_usage_deniega_a_no_admins(monkeypatch):
    monkeypatch.setenv("TCGMATCH_ADMIN_USER_IDS", "111")
    update = fake_update(user_id=999)
    asyncio.run(bot.tcg_usage(update, None))
    assert "administradores" in update.message.sent[0][0]


def test_tcg_usage_sin_llave_avisa(monkeypatch):
    monkeypatch.setenv("TCGMATCH_ADMIN_USER_IDS", "111")
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", FakeTCGMatchClient(configured=False))
    update = fake_update(user_id=111)
    asyncio.run(bot.tcg_usage(update, None))
    assert "TCGMATCH_API_KEY" in update.message.sent[0][0]


def test_tcg_usage_muestra_el_consumo(monkeypatch):
    monkeypatch.setenv("TCGMATCH_ADMIN_USER_IDS", "111")
    usage = SimpleNamespace(
        plan=SimpleNamespace(code="gratis", name="Gratis", credits_included=1000, hard_cap=True, rate_limit_per_sec=2),
        period="2026-12",
        credits_used=120,
        credits_remaining=880,
        credits_over=0,
    )
    client = FakeTCGMatchClient()
    client.get_usage = lambda: usage
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", client)

    update = fake_update(user_id=111)
    asyncio.run(bot.tcg_usage(update, None))
    texto = update.message.sent[0][0]
    assert "120" in texto
    assert "1.000" in texto
    assert "880" in texto
    assert "2026-12" in texto
    assert "Gratis" in texto


def test_tcg_usage_muestra_error_sin_verter_la_llave(monkeypatch):
    monkeypatch.setenv("TCGMATCH_ADMIN_USER_IDS", "111")
    client = FakeTCGMatchClient()
    client.get_usage = lambda: (_ for _ in ()).throw(TCGMatchRateLimitError("sin credito", code="quota_exceeded", status=429))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", client)

    update = fake_update(user_id=111)
    asyncio.run(bot.tcg_usage(update, None))
    texto = update.message.sent[0][0]
    assert "quota_exceeded" in texto
    assert "tcgm_live" not in texto


def test_tcgmatch_client_arranca_sin_llave_en_los_tests():
    # conftest.py removes TCGMATCH_API_KEY: the suite must never hit the real API.
    assert bot.TCGMATCH_CLIENT.is_configured is False
    assert isinstance(bot.TCGMATCH_CLIENT, TCGMatchClient)
