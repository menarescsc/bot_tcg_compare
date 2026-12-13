"""Unit tests for the recognition DTO: enum coercion and payload contract."""

from __future__ import annotations

import pytest

from reconocimiento import (
    ACABADOS_RAREZA,
    IDIOMAS,
    PREFIXES_PROMO,
    PROMPT_RECONOCIMIENTO,
    TIPOS_EDICION,
    Reconocimiento,
    ReconocimientoInvalido,
    normalizar_acabado,
    normalizar_idioma,
    normalizar_tipo_edicion,
)


def payload(**overrides):
    base = {
        "juego": "pokemon",
        "nombre": "Charizard ex",
        "numero": "151/165",
        "idioma": "EN",
        "codigo_set": "MEW 151/165",
        "tipo_edicion": "Estándar",
        "acabado_rareza": "Double Rare (ex / V)",
        "diferencias_visuales": ["Borde dorado"],
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- #
# Prompt contract
# --------------------------------------------------------------------------- #
def test_prompt_pide_todos_los_campos_de_la_tarea():
    for clave in (
        "juego",
        "nombre",
        "numero",
        "idioma",
        "codigo_set",
        "tipo_edicion",
        "acabado_rareza",
        "diferencias_visuales",
    ):
        assert f'"{clave}"' in PROMPT_RECONOCIMIENTO
    # The language hints the task asked for must reach the model verbatim.
    assert "Evoluciona de" in PROMPT_RECONOCIMIENTO
    assert "Evolves from" in PROMPT_RECONOCIMIENTO
    assert "Fase 1" in PROMPT_RECONOCIMIENTO
    assert "Stage 1" in PROMPT_RECONOCIMIENTO
    # Edition markers: promo codes, the Build & Battle stamp and Play! Pokémon.
    assert "SVP, SWSH, SM, XY, BW" in PROMPT_RECONOCIMIENTO
    assert "estampa o sello de kit adicional" in PROMPT_RECONOCIMIENTO
    assert "Play! Pokémon" in PROMPT_RECONOCIMIENTO
    # The printed expansion symbol names the set; it is not a value-affecting mark.
    assert "NO incluyas el símbolo de expansión" in PROMPT_RECONOCIMIENTO
    # The edition logo sits on either side depending on the product.
    assert "revisa ambos lados" in PROMPT_RECONOCIMIENTO
    # A product stamp is never a set code, and never a standard expansion card.
    assert "nunca uses palabras de estampas o sellos" in PROMPT_RECONOCIMIENTO
    assert "nunca lo marques si la carta trae además una estampa" in PROMPT_RECONOCIMIENTO


# --------------------------------------------------------------------------- #
# desde_payload
# --------------------------------------------------------------------------- #
def test_desde_payload_construye_el_dto_completo():
    recon = Reconocimiento.desde_payload(payload())

    assert recon.juego == "pokemon"
    assert recon.nombre == "Charizard ex"
    assert recon.numero == "151/165"
    assert recon.idioma == "EN"
    assert recon.codigo_set == "MEW 151/165"
    assert recon.tipo_edicion == "Estándar"
    assert recon.acabado_rareza == "Double Rare (ex / V)"
    assert recon.diferencias_visuales == ("Borde dorado",)
    assert recon.idioma_etiqueta == "Inglés"
    assert recon.codigo_o_numero == "MEW 151/165"


def test_desde_payload_acepta_el_dict_legado_del_identificador():
    # Older callers only produced juego/nombre/numero.
    recon = Reconocimiento.desde_payload({"juego": "mtg", "nombre": "Lightning Bolt", "numero": "141"})

    assert recon.juego == "mtg"
    assert recon.nombre == "Lightning Bolt"
    assert recon.codigo_set == ""
    assert recon.idioma == "Otro"
    # Nothing detected is not the same as "Estándar": the sheet says so.
    assert recon.tipo_edicion == ""
    assert recon.acabado_rareza == ""
    assert recon.codigo_o_numero == "141"


def test_desde_payload_colapsa_espacios_del_codigo():
    assert Reconocimiento.desde_payload(payload(codigo_set="  SSP   057 ")).codigo_set == "SSP 057"


def test_desde_payload_sin_nombre_no_lanza_pero_queda_vacio():
    # Lenient here: rejecting is identificar_carta's job, not the parser's.
    assert Reconocimiento.desde_payload({"juego": "pokemon"}).nombre == ""


def test_desde_payload_sin_nombre_en_el_prompt_sigue_siendo_obligatorio():
    recon = Reconocimiento.desde_payload(payload(nombre="   "))
    assert recon.nombre == ""


def test_desde_payload_rechaza_una_respuesta_que_no_es_un_objeto():
    with pytest.raises(ReconocimientoInvalido):
        Reconocimiento.desde_payload("Charizard ex")
    with pytest.raises(ReconocimientoInvalido):
        Reconocimiento.desde_payload(None)
    with pytest.raises(ReconocimientoInvalido):
        Reconocimiento.desde_payload(["Charizard"])


def test_desde_payload_diferencias_visuales_acepta_texto_libre():
    recon = Reconocimiento.desde_payload(payload(diferencias_visuales="Sello en la esquina; número de copyright 2024"))
    assert recon.diferencias_visuales == ("Sello en la esquina", "número de copyright 2024")

    assert Reconocimiento.desde_payload(payload(diferencias_visuales=[])).diferencias_visuales == ()
    assert Reconocimiento.desde_payload(payload(diferencias_visuales=None)).diferencias_visuales == ()


def test_enum_desconocido_aterriza_en_un_valor_conocido():
    recon = Reconocimiento.desde_payload(payload(idioma="Klingon", tipo_edicion="????", acabado_rareza="Shiny"))
    assert recon.idioma in IDIOMAS
    # An unreadable value stays empty (rendered as "No detectado"), never a guess.
    assert recon.tipo_edicion in TIPOS_EDICION + ("",)
    assert recon.acabado_rareza in ACABADOS_RAREZA + ("",)


# --------------------------------------------------------------------------- #
# Idioma
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "entrada,esperado",
    [
        ("ES", "ES"),
        ("español", "ES"),
        ("Spanish", "ES"),
        ("EN", "EN"),
        ("English", "EN"),
        ("Inglés", "EN"),
        ("JP", "JP"),
        ("Japonés", "JP"),
        ("japanese", "JP"),
        ("", "Otro"),
        (None, "Otro"),
        ("aleman", "Otro"),
    ],
)
def test_normalizar_idioma(entrada, esperado):
    assert normalizar_idioma(entrada) == esperado


# --------------------------------------------------------------------------- #
# Edición / origen
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "entrada,esperado",
    [
        ("Estándar", "Estándar"),
        ("Standard", "Estándar"),
        ("Promo", "Promo"),
        ("Black Star Promo", "Promo"),
        ("SVP", "Promo"),
        ("Build & Battle / Prerelease", "Build & Battle / Prerelease"),
        ("Build & Battle (sello)", "Build & Battle / Prerelease"),
        ("Prerelease stamped", "Build & Battle / Prerelease"),
        ("Sello de prelanzamiento", "Build & Battle / Prerelease"),
        ("League Battle Deck", "League / Battle Deck / Tin / Collection"),
        ("Cosmos Holo de lata", "League / Battle Deck / Tin / Collection"),
        ("Tin exclusive", "League / Battle Deck / Tin / Collection"),
        ("Play! Pokémon Prize Pack", "Play! Pokémon / Prize Pack"),
        ("Prize Pack", "Play! Pokémon / Prize Pack"),
        ("", ""),
        (None, ""),
        ("algo raro", ""),
    ],
)
def test_normalizar_tipo_edicion(entrada, esperado):
    assert normalizar_tipo_edicion(entrada) == esperado


def test_build_and_battle_gana_a_league_battle_deck():
    # Both contain "battle"; the stamp is the one that must win.
    assert normalizar_tipo_edicion("Build & Battle") == "Build & Battle / Prerelease"


def test_promo_por_codigo_de_set_solo_si_el_modelo_no_opino():
    for prefijo in PREFIXES_PROMO:
        assert normalizar_tipo_edicion("", codigo_set=f"{prefijo} 085") == "Promo"
    # The model saw the artwork: its answer beats the set-code heuristic.
    assert normalizar_tipo_edicion("Estándar", codigo_set="SVP 085") == "Estándar"


def test_codigo_de_set_normal_no_se_vuelve_promo_por_el_prefijo():
    assert normalizar_tipo_edicion("", codigo_set="SUM 1/149") == ""


def test_sigla_de_estampa_nunca_se_le_como_estandar():
    """The model read the prerelease stamp as the code and called it Estándar.

    Real case: ``{"codigo_set": "PRI 087/182", "tipo_edicion": "Estándar"}``
    on a Build & Battle prerelease. The payload contradicts itself — no set
    exists with sigla PRI — so the stamp wins.
    """
    for sigla in ("PRI", "PRERELEASE", "PREREL"):
        assert normalizar_tipo_edicion("Estándar", codigo_set=f"{sigla} 087/182") == "Build & Battle / Prerelease"
        assert normalizar_tipo_edicion("", codigo_set=f"{sigla} 087/182") == "Build & Battle / Prerelease"
    assert normalizar_tipo_edicion("Estándar", codigo_set="TIN 057") == "League / Battle Deck / Tin / Collection"
    assert normalizar_tipo_edicion("Estándar", codigo_set="LEAGUE 057") == "League / Battle Deck / Tin / Collection"


def test_pre_es_un_set_real_y_no_se_confunde_con_prerelease():
    """PRE is 'SV: Prismatic Evolutions' in TCGmatch's catalog (183 codes).

    Guarding it as a prerelease stamp would force every Prismatic Evolutions
    card read as 'Estándar' onto the wrong ficha.
    """
    assert normalizar_tipo_edicion("Estándar", codigo_set="PRE 079/175") == "Estándar"
    assert normalizar_tipo_edicion("", codigo_set="PRE 079/175") == ""


def test_la_respuesta_expresa_del_modelo_gana_a_la_sigla_de_estampa():
    # The stamp heuristic only overrides ''/'Estándar': an explicit answer wins.
    assert normalizar_tipo_edicion("Promo", codigo_set="PRI 087/182") == "Promo"
    assert normalizar_tipo_edicion("Build & Battle / Prerelease", codigo_set="PRI 087/182") == "Build & Battle / Prerelease"
    # A real expansion code is never touched.
    assert normalizar_tipo_edicion("Estándar", codigo_set="DRR 087/182") == "Estándar"
    assert normalizar_tipo_edicion("Estándar", codigo_set="SVP 085") == "Estándar"


# --------------------------------------------------------------------------- #
# Acabado / rareza
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "entrada,esperado",
    [
        ("Reverse Holo", "Reverse Holo"),
        ("reverse holofoil", "Reverse Holo"),
        ("Reverse", "Reverse Holo"),
        ("Holo", "Holo"),
        ("Holofoil", "Holo"),
        ("Non-Holo", "Normal (Non-Holo)"),
        ("Normal", "Normal (Non-Holo)"),
        ("Double Rare (ex / V)", "Double Rare (ex / V)"),
        ("ex", "Double Rare (ex / V)"),
        ("Full Art", "Ultra Rare (Full Art)"),
        ("Ultra Rare", "Ultra Rare (Full Art)"),
        ("Illustration Rare", "Illustration Rare (IR)"),
        ("Special Illustration Rare", "Special Illustration Rare (SIR)"),
        ("SIR", "Special Illustration Rare (SIR)"),
        ("Hyper Rare Gold", "Hyper Rare (Gold)"),
        ("Gold", "Hyper Rare (Gold)"),
        ("Master Ball Holo", "Master Ball / Poké Ball Holo"),
        ("Poke Ball Holo", "Master Ball / Poké Ball Holo"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalizar_acabado(entrada, esperado):
    assert normalizar_acabado(entrada) == esperado


def test_reverse_holo_no_se_come_en_holo():
    # "reverse holo" contains "holo": the specific rule must run first.
    assert normalizar_acabado("Reverse Holo") != "Holo"
    assert normalizar_acabado("Reverse Holo") != "Normal (Non-Holo)"


def test_tin_no_casa_dentro_de_otras_palabras():
    # Word edges: 'latin' must not classify a card as a tin printing.
    assert normalizar_tipo_edicion("Latin") == ""


# --------------------------------------------------------------------------- #
# Vocabulary per game: a card never wears another game's terms
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("juego", ["mtg", "yugioh", "onepiece", "lorcana", "otro"])
@pytest.mark.parametrize(
    "valor",
    [
        "Reverse Holo",
        "Double Rare (ex / V)",
        "Illustration Rare (IR)",
        "Special Illustration Rare (SIR)",
        "Hyper Rare (Gold)",
        "Master Ball / Poké Ball Holo",
    ],
)
def test_acabado_exclusivo_de_pokemon_se_rechaza_en_otros_juegos(valor, juego):
    assert normalizar_acabado(valor, juego) == ""


@pytest.mark.parametrize(
    "entrada,esperado",
    [
        ("Foil", "Foil"),
        ("Non-Foil", "Non-Foil"),
        ("Mythic Rare", "Mythic Rare"),
        ("Secret Rare", "Secret Rare"),
        # "Full Art" is Pokémon wording: the Yu-Gi-Oh! side of it is "Ultra Rare".
        ("Ultra Rare (Full Art)", "Ultra Rare"),
        ("Borderless", "Alt Art"),
        ("foil rare", "Foil"),
        # Yu-Gi-Oh! has a real "Gold Rare"; it is simply not in our vocabulary.
        ("Gold Rare", ""),
        ("", ""),
    ],
)
def test_acabado_de_otros_juegos_usa_su_propia_vocabulario(entrada, esperado):
    assert normalizar_acabado(entrada, "mtg") == esperado


def test_acabado_pokemon_sigue_usando_su_vocabulario():
    assert normalizar_acabado("Reverse Holo", "pokemon") == "Reverse Holo"
    assert normalizar_acabado("Double Rare (ex / V)", "pokemon") == "Double Rare (ex / V)"
    # "Holo" is neutral: both vocabularies accept it.
    assert normalizar_acabado("Holo", "mtg") == "Holo"


def test_prize_pack_es_exclusivo_de_pokemon():
    assert normalizar_tipo_edicion("Play! Pokémon Prize Pack", "pokemon") == "Play! Pokémon / Prize Pack"
    assert normalizar_tipo_edicion("Play! Pokémon Prize Pack", "mtg") == ""
    # The set-code heuristic still applies to every other game.
    assert normalizar_tipo_edicion("", "mtg", codigo_set="SVP 085") == "Promo"


def test_desde_payload_aplica_la_vocabulario_del_juego():
    recon = Reconocimiento.desde_payload(
        payload(juego="mtg", acabado_rareza="Double Rare (ex / V)", tipo_edicion="Play! Pokémon Prize Pack")
    )

    assert recon.acabado_rareza == ""
    assert recon.tipo_edicion == ""


def test_prompt_explica_la_vocabulario_de_acabado_por_juego():
    assert "Non-Foil" in PROMPT_RECONOCIMIENTO
    assert "Mythic Rare" in PROMPT_RECONOCIMIENTO
    assert "nunca valores exclusivos de Pokémon" in PROMPT_RECONOCIMIENTO
    assert "nunca uses 'Play! Pokémon / Prize Pack'" in PROMPT_RECONOCIMIENTO
