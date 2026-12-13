"""Integration tests: how the bot picks a TCGmatch card, formats it and falls back."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import bot
from reconocimiento import Reconocimiento, ReconocimientoInvalido
from tcgmatch_pagina import PrecioIdioma
from tcgmatch import (
    CardPrice,
    CardSummary,
    Game,
    SetRef,
    TCGMatchClient,
    TCGMatchRateLimitError,
    TCGMatchServerError,
)


def make_card(card_id, name, *, code=None, type_="card", set_name=None, set_code=None, rarity=None, url=None, game="pokemon"):
    return CardSummary(
        id=str(card_id),
        name=name,
        type=type_,
        game=Game(id=game, name=game.title()),
        set=None if set_name is None else SetRef(
            id="set-1",
            name=set_name,
            code=set_code if set_code is not None else ((code or "").split()[0] if code else None),
        ),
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
    def __init__(self, *, configured=True, cards=None, price=None, error=None, games=None, card_batches=None):
        self.is_configured = configured
        self._cards = cards or []
        # One list per search call: drives the two-step "q=nombre codigo" recipe.
        self._batches = list(card_batches) if card_batches is not None else None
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
        if self._batches is not None:
            cards = self._batches.pop(0) if self._batches else []
        else:
            cards = self._cards
        return SimpleNamespace(cards=list(cards), pagination=SimpleNamespace(total=len(cards)))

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

    # Structured sheet: what was detected first, the price below it.
    assert "*Carta detectada:* Pikachu ex (SSP 057)" in bloque
    assert "_Set:_ Surging Sparks" in bloque
    assert "*Idioma detectado:*" in bloque
    assert "*Edición / Origen:*" in bloque
    assert "*Acabado / Rareza:*" in bloque
    assert "*Mercado:* $1.800 CLP" in bloque
    assert "_Trade 80%:_ $1.440 CLP" in bloque
    assert "*Mínimo:* $1.000 CLP" in bloque
    assert "*Máximo:* $3.000 CLP" in bloque
    assert "_Publicaciones:_ 4" in bloque
    assert "https://tcgmatch.cl/producto/catalogo/123456" in bloque
    # Prices arrive in CLP: no USD conversion, no dollar reference line.
    assert "Dólar" not in bloque
    assert "USD" not in bloque
    # TCGmatch publishes no language field: the sheet must say so, not guess.
    assert "no separa por idioma" in bloque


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
    assert fake.search_calls == [("Pikachu ex", {"game": "pokemon", "limit": 10})]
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


# --------------------------------------------------------------------------- #
# Two-step search: q='{nombre} {codigo_set}' then q='{nombre}' filtered by code
# --------------------------------------------------------------------------- #
def test_busca_primero_con_nombre_y_codigo(monkeypatch, juegos_catalogo):
    carta = make_card(5, "Pikachu ex", code="SSP 057", url="https://tcgmatch.cl/x")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    recon = Reconocimiento.desde_payload({"juego": "pokemon", "nombre": "Pikachu ex", "codigo_set": "SSP 057"})
    salida = bot.consultar_precios(recon)

    assert salida is not None
    assert fake.search_calls == [("Pikachu ex SSP 057", {"game": "pokemon", "limit": 10})]


def test_sin_resultados_exactos_reintenta_solo_por_nombre(monkeypatch, juegos_catalogo):
    carta = make_card(9, "Pikachu", code="SSP 057", url="https://tcgmatch.cl/x")
    fake = FakeTCGMatchClient(card_batches=[[], [carta]], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Pikachu", "057/191", codigo_set="SSP 057")

    assert salida is not None
    assert fake.search_calls == [
        ("Pikachu SSP 057", {"game": "pokemon", "limit": 10}),
        ("Pikachu", {"game": "pokemon", "limit": 10}),
    ]
    assert fake.price_calls == ["9"]


def test_filtra_localmente_por_el_codigo_desta_detectado(monkeypatch, juegos_catalogo):
    correcta = make_card(1, "Pikachu ex", code="SSP 057", url="https://tcgmatch.cl/1")
    otra = make_card(2, "Pikachu ex", code="MEW 151/165", url="https://tcgmatch.cl/2")
    fake = FakeTCGMatchClient(cards=[otra, correcta], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    bot._tcgmatch_precio("pokemon", "Pikachu ex", "", codigo_set="SSP 057")

    # Both rows came back from the combined query; only the matching code is quoted.
    assert len(fake.search_calls) == 1
    assert fake.price_calls == ["1"]


def test_ningun_codigo_coincide_no_cotiza_una_ficha_equivocada(monkeypatch, juegos_catalogo):
    equivocada = make_card(2, "Pikachu ex", code="MEW 151/165", url="https://tcgmatch.cl/2")
    fake = FakeTCGMatchClient(card_batches=[[equivocada], [equivocada]], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    # Quoting a different printing under the user's set code would be a lie:
    # hand the query back to TCGdex / Scryfall / YGOPRODeck instead.
    assert bot._tcgmatch_precio("pokemon", "Pikachu ex", "", codigo_set="SSP 057") is None
    assert fake.price_calls == []


def test_sin_codigo_detectado_se_busca_solo_por_nombre(monkeypatch, juegos_catalogo):
    carta = make_card(3, "Lightning Bolt", code="LEA 141", url="https://tcgmatch.cl/x")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    bot._tcgmatch_precio("mtg", "Lightning Bolt", "")

    assert fake.search_calls == [("Lightning Bolt", {"game": "magic", "limit": 10})]


# --------------------------------------------------------------------------- #
# Disambiguation: same code, several printings
# --------------------------------------------------------------------------- #
def test_varias_fichas_del_mismo_codigo_se_muestran_todas(monkeypatch, juegos_catalogo):
    base = make_card(1, "Charizard ex", code="MEW 151", url="https://tcgmatch.cl/1")
    sellada = make_card(2, "Charizard ex (Build & Battle)", code="MEW 151", url="https://tcgmatch.cl/2")
    fake = FakeTCGMatchClient(cards=[base, sellada], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Charizard ex", "", codigo_set="MEW 151")

    assert "TCGmatch tiene 2 fichas para este código" in salida
    assert "*Charizard ex*" in salida
    assert "*Charizard ex (Build & Battle)*" in salida
    assert "https://tcgmatch.cl/1" in salida
    assert "https://tcgmatch.cl/2" in salida
    # Only the top pick is quoted: 1 search + 3 price credits, never 6.
    assert fake.price_calls == ["1"]


def test_una_sola_ficha_no_muestra_la_lista_de_alternativas(monkeypatch, juegos_catalogo):
    carta = make_card(1, "Pikachu ex", code="SSP 057", url="https://tcgmatch.cl/1")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Pikachu ex", "", codigo_set="SSP 057")

    assert "fichas para este código" not in salida
    # One ficha needs no attribution line.
    assert "↳ _Precio de:_" not in salida


def test_el_precio_declara_que_ficha_se_cotizo(monkeypatch, juegos_catalogo):
    """Three fichas share the code: the number must name the one it came from."""
    base = make_card(1, "Team Rocket's Mimikyu", code="DRR 087/182", url="https://tcgmatch.cl/28536")
    pre = make_card(2, "Team Rocket's Mimikyu (Prerelease)", code="DRR 087/182", url="https://tcgmatch.cl/41466")
    staff = make_card(3, "Team Rocket's Mimikyu (Prerelease) [Staff]", code="DRR 087/182", url="https://tcgmatch.cl/41471")
    fake = FakeTCGMatchClient(cards=[base, pre, staff], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Team Rocket's Mimikyu", "", codigo_set="DRR 087/182")

    assert "TCGmatch tiene 3 fichas para este código" in salida
    assert "↳ _Precio de:_ *Team Rocket's Mimikyu* · DRR 087/182" in salida
    # The list points at the priced ficha and leaves the others unmarked.
    assert "• *Team Rocket's Mimikyu* · DRR 087/182 💰 — [ver ficha](https://tcgmatch.cl/28536)" in salida
    assert "• *Team Rocket's Mimikyu (Prerelease)* · DRR 087/182 — [ver ficha](https://tcgmatch.cl/41466)" in salida
    # Attribution, not a price per ficha: still a single price call.
    assert fake.price_calls == ["1"]


def test_el_precio_declara_la_edicion_de_la_ficha_cotizada(monkeypatch, juegos_catalogo):
    """Each alternative carries its own set, so a wrong edition is visible."""
    base = make_card(1, "Charizard ex", code="MEW 151", set_name="Destined Rivals")
    otra = make_card(2, "Charizard ex (Build & Battle)", code="MEW 151", set_name="Miscellaneous Cards & Products")
    fake = FakeTCGMatchClient(cards=[base, otra], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Charizard ex", "", codigo_set="MEW 151")

    assert "↳ _Precio de:_ *Charizard ex* · MEW 151 — Destined Rivals" in salida
    assert "· Miscellaneous Cards & Products" in salida


def test_la_ficha_de_la_expansion_detectada_gana_sobre_el_set_generico():
    """A catch-all set must never win over the expansion the card was read as."""
    misc = make_card(1, "Team Rocket's Mimikyu", code="DRR 087/182",
                     set_name="Miscellaneous Cards & Products", set_code="MISC")
    drr = make_card(2, "Team Rocket's Mimikyu", code="DRR 087/182",
                    set_name="Destined Rivals", set_code="DRR")

    elegida = bot._tcgmatch_mejor_carta([misc, drr], "Team Rocket's Mimikyu", "", sigla="DRR")

    assert elegida.id == "2"
    # No edition detected: no edition preference applies, first match stands.
    assert bot._tcgmatch_mejor_carta([misc, drr], "Team Rocket's Mimikyu", "").id == "1"


def test_la_edicion_detectada_elige_entre_expansion_y_misc():
    """Same number, two editions, 30x apart: the edition must decide."""
    estandar = make_card(28536, "Team Rocket's Mimikyu", code="087/182",
                         set_name="SV10: Destined Rivals", set_code="DRI")
    prerelease = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                           set_name="Miscellaneous Cards & Products", set_code="MCAP")
    staff = make_card(41471, "Team Rocket's Mimikyu (Prerelease) [Staff]", code="087/182",
                      set_name="Miscellaneous Cards & Products", set_code="MCAP")
    pool = [estandar, prerelease, staff]

    for edicion in ("Build & Battle / Prerelease", "League / Battle Deck / Tin / Collection"):
        elegida = bot._tcgmatch_mejor_carta(pool, "Team Rocket's Mimikyu", "", "DRR", edicion)
        assert elegida.id == "41466", edicion

    # Read as a regular expansion printing: the standard ficha.
    elegida = bot._tcgmatch_mejor_carta(pool, "Team Rocket's Mimikyu", "", "DRR", "Estándar")
    assert elegida.id == "28536"


def test_con_edicion_prerelease_el_precio_sale_de_la_ficha_misc(monkeypatch, juegos_catalogo):
    estandar = make_card(28536, "Team Rocket's Mimikyu", code="087/182",
                         set_name="SV10: Destined Rivals", set_code="DRI", url="https://tcgmatch.cl/28536")
    prerelease = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                           set_name="Miscellaneous Cards & Products", set_code="MCAP",
                           url="https://tcgmatch.cl/41466")
    fake = FakeTCGMatchClient(cards=[estandar, prerelease], price=make_price(market=8000))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    recon = _recon(
        nombre="Team Rocket's Mimikyu",
        numero="087/182",
        codigo_set="DRR 087/182",
        tipo_edicion="Build & Battle / Prerelease",
    )
    salida = bot.consultar_precios(recon)

    assert fake.price_calls == ["41466"]
    assert (
        "↳ _Precio de:_ *Team Rocket's Mimikyu (Prerelease)* · 087/182 "
        "— Miscellaneous Cards & Products" in salida
    )


def test_el_payload_real_pri_como_estandar_cotiza_la_prerelease(monkeypatch, juegos_catalogo):
    """Regression: the model read the prerelease stamp as code 'PRI'.

    Payload actually returned by the vision model for a Build & Battle
    prerelease: ``codigo_set="PRI 087/182"`` with ``tipo_edicion="Estándar"``.
    No set exists with sigla PRI, so the stamp decides and the $10.000
    Misc ficha is quoted instead of the $225 expansion printing.
    """
    estandar = make_card(28536, "Team Rocket's Mimikyu", code="087/182",
                         set_name="SV10: Destined Rivals", set_code="DRI", url="https://tcgmatch.cl/28536")
    prerelease = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                           set_name="Miscellaneous Cards & Products", set_code="MCAP",
                           url="https://tcgmatch.cl/41466")
    fake = FakeTCGMatchClient(cards=[estandar, prerelease], price=make_price(market=10000))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    recon = _recon(
        nombre="Team Rocket's Mimikyu",
        numero="087/182",
        codigo_set="PRI 087/182",
        tipo_edicion="Estándar",
    )

    assert recon.tipo_edicion == "Build & Battle / Prerelease"
    salida = bot.consultar_precios(recon)

    assert fake.price_calls == ["41466"]
    assert "↳ _Precio de:_ *Team Rocket's Mimikyu (Prerelease)*" in salida


def test_el_codigo_del_encabezado_sale_del_json_de_tcgmatch():
    """The API's ``set.code`` + ``code`` win over the model's ``codigo_set``.

    Production returned ``(PRI 087/182)`` in the header — the stamp the model
    read — while the search payload already carries the real ficha data.
    """
    carta = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                      set_name="Miscellaneous Cards & Products", set_code="MCAP")
    recon = _recon(nombre="Team Rocket's Mimikyu", codigo_set="PRI 087/182", tipo_edicion="Estándar")

    bloque = bot._tcgmatch_bloque(carta, make_price(market=10000), recon)

    assert "*Carta detectada:* Team Rocket's Mimikyu (MCAP 087/182)" in bloque
    assert "PRI" not in bloque


def test_un_codigo_con_sigla_ya_impresa_no_se_duplica():
    """'SSP 057' already carries the sigla: never render 'SSP SSP 057'."""
    carta = make_card(123456, "Pikachu ex", code="SSP 057",
                      set_name="Surging Sparks", set_code="SSP")

    bloque = bot._tcgmatch_bloque(carta, make_price(), _recon(nombre="Pikachu ex", codigo_set="SSP 057"))

    assert "*Carta detectada:* Pikachu ex (SSP 057)" in bloque
    assert "SSP SSP" not in bloque


def test_la_sigla_de_estampa_no_se_envia_a_la_busqueda(monkeypatch, juegos_catalogo):
    """'PRI 087/182' returns 0 results against the real API: search by name
    (one credit), but the collector number still filters the list."""
    estandar = make_card(28536, "Team Rocket's Mimikyu", code="087/182",
                         set_name="SV10: Destined Rivals", set_code="DRI")
    prerelease = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                           set_name="Miscellaneous Cards & Products", set_code="MCAP",
                           url="https://tcgmatch.cl/41466")
    otro_numero = make_card(26854, "Team Rocket's Mimikyu - 097/217", code="097/217",
                            set_name="ME: Ascended Heroes", set_code="ASC")
    fake = FakeTCGMatchClient(cards=[estandar, prerelease, otro_numero], price=make_price(market=10000))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    original = fake.search_cards

    def _search_como_la_api_real(q, **kwargs):
        if "PRI" in q.upper():
            return SimpleNamespace(cards=[], pagination=SimpleNamespace(total=0))
        return original(q, **kwargs)

    fake.search_cards = _search_como_la_api_real

    recon = _recon(nombre="Team Rocket's Mimikyu", numero="087/182",
                   codigo_set="PRI 087/182", tipo_edicion="Estándar")
    salida = bot._tcgmatch_precio("pokemon", "Team Rocket's Mimikyu", "087/182",
                                  codigo_set="PRI 087/182", recon=recon)

    assert fake.search_calls == [("Team Rocket's Mimikyu", {"game": "pokemon", "limit": 10})]
    assert fake.price_calls == ["41466"]
    # Only this code's fichas are offered: the 097/217 printing is not one.
    assert "tiene 2 fichas" in salida
    assert "097/217" not in salida


# --------------------------------------------------------------------------- #
# The three recognition scenarios required by the spec
# --------------------------------------------------------------------------- #
def _recon(**overrides):
    base = {
        "juego": "pokemon",
        "nombre": "Charizard ex",
        "numero": "151/165",
        "idioma": "EN",
        "codigo_set": "MEW 151/165",
        "tipo_edicion": "Estándar",
        "acabado_rareza": "Double Rare (ex / V)",
        "diferencias_visuales": [],
    }
    base.update(overrides)
    return Reconocimiento.desde_payload(base)


def test_carta_estandar_en_ingles(monkeypatch, juegos_catalogo):
    carta = make_card(1, "Charizard ex", code="MEW 151/165", set_name="151", url="https://tcgmatch.cl/x")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price(market=20000, low=15000, high=25000, listings=3))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot.consultar_precios(_recon(idioma="EN"))

    assert "*Carta detectada:* Charizard ex (MEW 151/165)" in salida
    assert "*Idioma detectado:* Inglés" in salida
    assert "*Edición / Origen:* Estándar" in salida
    assert "*Acabado / Rareza:* Double Rare (ex / V)" in salida
    assert "$20.000 CLP" in salida
    assert "no separa por idioma" in salida
    assert fake.search_calls == [("Charizard ex MEW 151/165", {"game": "pokemon", "limit": 10})]


def test_carta_estandar_en_espanol(monkeypatch, juegos_catalogo):
    carta = make_card(1, "Charizard ex", code="MEW 151/165", set_name="151", url="https://tcgmatch.cl/x")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot.consultar_precios(_recon(idioma="Español"))

    assert "*Idioma detectado:* Español" in salida
    # Same price block: TCGmatch does not split the quote by language.
    assert "Precio de hoy en TCGmatch (CLP)" in salida


def test_carta_promo_svp(monkeypatch, juegos_catalogo):
    promo = make_card(85, "Pikachu", code="SVP 085", set_name="Scarlet & Violet Promos", url="https://tcgmatch.cl/svp")
    fake = FakeTCGMatchClient(cards=[promo], price=make_price(market=3500, low=3000, high=4000, listings=2))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    recon = _recon(
        nombre="Pikachu",
        numero="085",
        codigo_set="SVP 085",
        idioma="ES",
        tipo_edicion="Black Star Promo",
        acabado_rareza="Holo",
    )
    salida = bot.consultar_precios(recon)

    assert "*Carta detectada:* Pikachu (SVP 085)" in salida
    assert "*Edición / Origen:* Promo" in salida
    assert "*Acabado / Rareza:* Holo" in salida
    assert "$3.500 CLP" in salida
    assert fake.search_calls == [("Pikachu SVP 085", {"game": "pokemon", "limit": 10})]


def test_carta_build_and_battle_con_sello(monkeypatch, juegos_catalogo):
    sellada = make_card(92, "Eevee", code="SSP 092", set_name="Surging Sparks", url="https://tcgmatch.cl/bb")
    fake = FakeTCGMatchClient(cards=[sellada], price=make_price(market=1200, low=900, high=1500, listings=5))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    recon = _recon(
        nombre="Eevee",
        numero="092",
        codigo_set="SSP 092",
        idioma="EN",
        tipo_edicion="Build & Battle / Prerelease",
        acabado_rareza="Reverse Holo",
        diferencias_visuales=["Sello de la expansión estampado en la esquina inferior derecha de la ilustración"],
    )
    salida = bot.consultar_precios(recon)

    assert "*Carta detectada:* Eevee (SSP 092)" in salida
    assert "*Edición / Origen:* Build & Battle / Prerelease" in salida
    assert "*Acabado / Rareza:* Reverse Holo" in salida
    assert "*Detalles notables:* Sello de la expansión estampado en la esquina inferior derecha" in salida
    assert "$1.200 CLP" in salida
    # The stamp never becomes a second search: one query, one quote.
    assert len(fake.search_calls) == 1


# --------------------------------------------------------------------------- #
# Catalog rarity vs. vision finish
# --------------------------------------------------------------------------- #
def test_rareza_del_catalogo_no_se_repite_si_ya_dijo_el_acabado():
    carta = make_card(1, "Eevee", code="SSP 092", rarity="Reverse Holo")
    recon = _recon(nombre="Eevee", codigo_set="SSP 092", acabado_rareza="Reverse Holo")

    bloque = bot._tcgmatch_bloque(carta, make_price(), recon)

    assert "Rareza en catálogo" not in bloque


def test_rareza_del_catalogo_aparece_cuando_el_modelo_no_detecto_el_acabado():
    carta = make_card(1, "Eevee", code="SSP 092", rarity="Double Rare")
    recon = _recon(nombre="Eevee", codigo_set="SSP 092", acabado_rareza="")

    bloque = bot._tcgmatch_bloque(carta, make_price(), recon)

    assert "Rareza en catálogo: Double Rare" in bloque


# --------------------------------------------------------------------------- #
# Alternatives are listed with the same tolerant code matching as the search
# --------------------------------------------------------------------------- #
def test_variantes_con_codigo_tolerante_tambien_se_muestran(monkeypatch, juegos_catalogo):
    corta = make_card(1, "Pikachu ex", code="SSP 057", url="https://tcgmatch.cl/1")
    larga = make_card(2, "Pikachu ex (Build & Battle)", code="SSP 057/191", url="https://tcgmatch.cl/2")
    fake = FakeTCGMatchClient(cards=[corta, larga], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Pikachu ex", "", codigo_set="SSP 057")

    # The search matched both codes tolerantly, so both must be visible.
    assert "TCGmatch tiene 2 fichas para este código" in salida
    assert "https://tcgmatch.cl/1" in salida
    assert "https://tcgmatch.cl/2" in salida


def test_sin_codigo_detectado_no_se_afirma_que_haya_varias_fichas(monkeypatch, juegos_catalogo):
    a = make_card(1, "Charizard", code="BS 4", url="https://tcgmatch.cl/1")
    b = make_card(2, "Charizard", code="BS 99", url="https://tcgmatch.cl/2")
    fake = FakeTCGMatchClient(cards=[a, b], price=make_price())
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)

    salida = bot._tcgmatch_precio("pokemon", "Charizard", "")

    # Different cards, no detected code: there is no "same code" claim to make.
    assert "fichas para este código" not in salida


# --------------------------------------------------------------------------- #
# identificar_carta: the contract that forces a structured extraction
# --------------------------------------------------------------------------- #
def _respuesta_modelo(texto):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=texto, reasoning=None))])


def test_identificar_carta_devuelve_el_dto(monkeypatch):
    payload = (
        '{"juego": "pokemon", "nombre": "Charizard ex", "numero": "151/165", "idioma": "EN", '
        '"codigo_set": "MEW 151/165", "tipo_edicion": "Estándar", '
        '"acabado_rareza": "Double Rare (ex / V)", "diferencias_visuales": []}'
    )
    monkeypatch.setattr(bot.client.chat.completions, "create", lambda **kwargs: _respuesta_modelo(payload))

    recon = bot.identificar_carta("Charizard ex 151/165")

    assert isinstance(recon, Reconocimiento)
    assert recon.nombre == "Charizard ex"
    assert recon.codigo_set == "MEW 151/165"
    assert recon.idioma == "EN"


def test_identificar_carta_sin_nombre_degrada_al_texto_del_usuario(monkeypatch):
    monkeypatch.setattr(
        bot.client.chat.completions,
        "create",
        lambda **kwargs: _respuesta_modelo('{"juego": "pokemon", "nombre": "", "numero": ""}'),
    )

    # No name from the model: the user's own query is still searchable.
    recon = bot.identificar_carta("Charizard ex 151/165")
    assert isinstance(recon, Reconocimiento)
    assert recon.nombre == "Charizard ex 151/165"


def test_identificar_carta_respuesta_sin_json_degrada_al_texto_del_usuario(monkeypatch):
    monkeypatch.setattr(
        bot.client.chat.completions,
        "create",
        lambda **kwargs: _respuesta_modelo("La carta es Charizard ex, número 151."),
    )

    recon = bot.identificar_carta("Charizard ex")
    assert isinstance(recon, Reconocimiento)
    assert recon.nombre == "Charizard ex"


def test_identificar_carta_eco_del_esquema_no_se_toma_por_nombre(monkeypatch):
    """A schema echo like '{"nombre": "..."}' must not be treated as a sighting."""
    monkeypatch.setattr(
        bot.client.chat.completions,
        "create",
        lambda **kwargs: _respuesta_modelo('{"juego": "mtg|pokemon", "nombre": "..."}'),
    )

    recon = bot.identificar_carta("Lightning Bolt")
    assert recon.nombre == "Lightning Bolt"


# --------------------------------------------------------------------------- #
# identificar_carta por imagen: compression, model ids and the no-fallback path
# --------------------------------------------------------------------------- #
def _foto_ancha(ancho=4000, alto=3000):
    from PIL import Image

    return Image.new("RGB", (ancho, alto), (200, 30, 30))


def test_preparar_imagen_acota_el_lado_maximo():
    import base64
    from io import BytesIO

    from PIL import Image

    b64 = bot._preparar_imagen(_foto_ancha())
    with Image.open(BytesIO(base64.b64decode(b64))) as reabierta:
        assert max(reabierta.size) <= bot.LADO_MAXIMO_IMAGEN
        assert reabierta.size[0] / reabierta.size[1] == pytest.approx(4000 / 3000, rel=0.01)


def test_preparar_imagen_no_agranda_fotos_chicas():
    import base64
    from io import BytesIO

    from PIL import Image

    b64 = bot._preparar_imagen(_foto_ancha(640, 480))
    with Image.open(BytesIO(base64.b64decode(b64))) as reabierta:
        assert reabierta.size == (640, 480)


def test_identificar_carta_por_imagen_envia_una_imagen_comprimida(monkeypatch):
    payload = (
        '{"juego": "pokemon", "nombre": "Charizard ex", "numero": "151/165", '
        '"codigo_set": "MEW 151/165", "idioma": "EN"}'
    )
    capturado = {}

    def create(**kwargs):
        capturado.update(kwargs)
        return _respuesta_modelo(payload)

    monkeypatch.setattr(bot.client.chat.completions, "create", create)

    recon = bot.identificar_carta(_foto_ancha(), es_imagen=True)

    assert recon.nombre == "Charizard ex"
    url = capturado["messages"][0]["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    # A raw 4000x3000 photo would be several MB of base64; compression keeps it small.
    assert len(url) < 1_500_000


def test_identificar_carta_por_imagen_sin_nombre_no_inventa_una_fallback(monkeypatch):
    """Photos have no user text to fall back to: all models failing must raise."""
    monkeypatch.setattr(
        bot.client.chat.completions,
        "create",
        lambda **kwargs: _respuesta_modelo('{"juego": "pokemon", "nombre": ""}'),
    )

    with pytest.raises(ReconocimientoInvalido):
        bot.identificar_carta(_foto_ancha(640, 480), es_imagen=True)


def test_listas_de_modelo_tienen_ids_verificables():
    """Every id must look like vendor/model(:free); a typo fails 404 at runtime."""
    import re

    for lista in (bot.MODELOS_IMAGEN, bot.MODELOS_TEXTO):
        assert lista, "empty model list"
        ids = [modelo for modelo, _ in lista]
        assert len(ids) == len(set(ids)), f"duplicate model id in {ids}"
        for modelo in ids:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+(?::free)?", modelo), modelo


# --------------------------------------------------------------------------- #
# Per-language price table (read from the product page, not the API)
# --------------------------------------------------------------------------- #
def _desglose():
    return (
        PrecioIdioma(idioma="Español", mercado=10000, minimo=5400, maximo=16000, vendedores=15),
        PrecioIdioma(idioma="Inglés", mercado=12999, minimo=8000, maximo=15000, vendedores=7),
    )


def test_el_desglose_por_idioma_se_muestra_y_marca_el_detectado():
    carta = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                      set_name="Miscellaneous Cards & Products", url="https://tcgmatch.cl/41466")
    recon = _recon(nombre="Team Rocket's Mimikyu", codigo_set="DRR 087/182", idioma="EN")

    bloque = bot._tcgmatch_bloque(
        carta, make_price(market=10000, low=5400, high=16000, listings=22), recon, None, _desglose()
    )

    assert "💱 *Precio por idioma en TCGmatch:*" in bloque
    assert "• Español: Mercado $10.000 · Mín $5.400 · Máx $16.000 · 15 vendedores" in bloque
    assert (
        "• Inglés: Mercado $12.999 · Mín $8.000 · Máx $15.000 · 7 vendedores ← _idioma detectado_"
        in bloque
    )
    # The old disclaimer claimed TCGmatch separates nothing by language.
    assert "no separa por idioma" not in bloque
    assert "agrupa todos los idiomas" in bloque


def test_sin_desglose_se_mantiene_el_aviso_de_idioma():
    carta = make_card(1, "Pikachu ex", code="SSP 057", url="https://tcgmatch.cl/1")

    bloque = bot._tcgmatch_bloque(carta, make_price(), _recon())

    assert "TCGmatch no separa por idioma" in bloque
    assert "Precio por idioma" not in bloque


def test_tcgmatch_precio_trae_el_desglose_de_la_pagina(monkeypatch, juegos_catalogo):
    carta = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                      set_name="Miscellaneous Cards & Products", url="https://tcgmatch.cl/41466")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price(market=10000, low=5400, high=16000, listings=22))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)
    visto = {}
    monkeypatch.setattr(bot, "leer_precios_por_idioma", lambda url: (visto.update(url=url), _desglose())[1])

    salida = bot._tcgmatch_precio("pokemon", "Team Rocket's Mimikyu", "", codigo_set="087/182")

    assert visto["url"] == "https://tcgmatch.cl/41466"
    assert "Precio por idioma" in salida


def test_un_desglose_que_falla_no_rompe_la_cotizacion(monkeypatch, juegos_catalogo):
    carta = make_card(41466, "Team Rocket's Mimikyu (Prerelease)", code="087/182",
                      set_name="Miscellaneous Cards & Products", url="https://tcgmatch.cl/41466")
    fake = FakeTCGMatchClient(cards=[carta], price=make_price(market=10000))
    monkeypatch.setattr(bot, "TCGMATCH_CLIENT", fake)
    monkeypatch.setattr(bot, "leer_precios_por_idioma", lambda url: None)

    salida = bot._tcgmatch_precio("pokemon", "Team Rocket's Mimikyu", "", codigo_set="087/182")

    assert "Precio por idioma" not in salida
    assert "$10.000 CLP" in salida
