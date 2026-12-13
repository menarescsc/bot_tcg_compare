"""Structured recognition DTO for one card sighting (photo or text).

The vision/text model MUST return a single JSON object with the fields below
*before* any price lookup runs. The contract is enforced in
``bot.identificar_carta``: a payload without ``nombre`` is rejected there.

Parsing of the enum fields is deliberately lenient. A classification the model
got wrong is coerced back to a known value instead of aborting the query,
because a bad ``tipo_edicion`` must never cost the user their price lookup.
Only a missing name is fatal: without it there is nothing to search for.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Allowed values (single source of truth for prompt + validation + rendering)
# --------------------------------------------------------------------------- #
IDIOMAS: Tuple[str, ...] = ("ES", "EN", "JP", "Otro")

IDIOMA_ETIQUETA = {
    "ES": "Español",
    "EN": "Inglés",
    "JP": "Japonés",
    "Otro": "No determinado",
}

TIPOS_EDICION: Tuple[str, ...] = (
    "Estándar",
    "Promo",
    "Build & Battle / Prerelease",
    "League / Battle Deck / Tin / Collection",
    "Play! Pokémon / Prize Pack",
)

ACABADOS_RAREZA: Tuple[str, ...] = (
    "Normal (Non-Holo)",
    "Reverse Holo",
    "Holo",
    "Double Rare (ex / V)",
    "Ultra Rare (Full Art)",
    "Illustration Rare (IR)",
    "Special Illustration Rare (SIR)",
    "Hyper Rare (Gold)",
    "Master Ball / Poké Ball Holo",
)

# Finishes for every game that is not Pokémon (Magic, Yu-Gi-Oh!, One Piece,
# Lorcana). A card never gets dressed in another game's vocabulary: asking a
# Lightning Bolt for its "Double Rare (ex / V)" would put a lie in the sheet.
ACABADOS_OTROS_JUEGOS: Tuple[str, ...] = (
    "Non-Foil",
    "Foil",
    "Holo",
    "Full Art",
    "Alt Art",
    "Promo",
    "Common",
    "Uncommon",
    "Rare",
    "Super Rare",
    "Ultra Rare",
    "Secret Rare",
    "Mythic Rare",
)

# Pokémon-only finishes, as plain ASCII, rejected outright for other games.
_ACABADOS_EXCLUSIVOS_POKEMON = frozenset(
    {
        "reverse holo",
        "double rare (ex / v)",
        "illustration rare (ir)",
        "special illustration rare (sir)",
        "hyper rare (gold)",
        "master ball / poke ball holo",
    }
)

# Pokémon-only edition label (the Play! logo exists on no other game).
_TIPO_EDICION_POKEMON = "Play! Pokémon / Prize Pack"

# Finish rules per vocabulary. Most specific first: every rule would also match
# its successors ("Reverse Holo" contains "holo", "Ultra Rare" contains "rare").
_REGLAS_ACABADO_POKEMON: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("master ball", "poke ball", "pokeball"), "Master Ball / Poké Ball Holo"),
    (("special illustration", "sir"), "Special Illustration Rare (SIR)"),
    (("illustration", "art rare"), "Illustration Rare (IR)"),
    (("hyper", "gold"), "Hyper Rare (Gold)"),
    (("full art", "fullart", "ultra rare"), "Ultra Rare (Full Art)"),
    (("double rare", "double", "v rare", "ex"), "Double Rare (ex / V)"),
    (("reverse",), "Reverse Holo"),
    (("non holo", "nonholo", "non-holo", "normal", "common", "uncommon", "rare"), "Normal (Non-Holo)"),
    (("holo", "holofoil", "foil"), "Holo"),
)

_REGLAS_ACABADO_OTROS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("non foil", "nonfoil", "non-foil", "normal"), "Non-Foil"),
    (("mythic",), "Mythic Rare"),
    (("secret",), "Secret Rare"),
    (("super rare",), "Super Rare"),
    (("ultra rare",), "Ultra Rare"),
    (("uncommon",), "Uncommon"),
    (("common",), "Common"),
    (("alt art", "alternate art", "borderless"), "Alt Art"),
    (("full art", "fullart"), "Full Art"),
    (("promo", "promotional"), "Promo"),
    (("foil",), "Foil"),
    (("holo", "holofoil"), "Holo"),
    # No catch-all ("rare" -> "Rare"): Yu-Gi-Oh! "Gold Rare" or Magic "Ultimate
    # Rare" would be flattened into a rarity they are not. Unknown stays unknown.
)

# Set codes that only exist as promo families (SVP = Scarlet & Violet Promos,
# SWSH/SM/XY/BW = the "Black Star" promo lines of each era). Used ONLY as a
# tie-breaker when the model left ``tipo_edicion`` empty: the model has the
# artwork, so its explicit answer always wins over this heuristic.
PREFIXES_PROMO: Tuple[str, ...] = ("SVP", "SWSH", "SM", "XY", "BW")

# Siglas que NO existen como set: salen de estampas de producto (sello de
# prerelease, league, tin) leídas como si fueran el código de la expansión.
# Una carta que reporta una de estas como ``codigo_set`` es una impresión de
# producto aunque el modelo diga "Estándar": la estampa está en la foto.
# Checked against GET /v1/marketplace/games/pokemon/sets (183 real codes):
# PRE is NOT here on purpose — it is "SV: Prismatic Evolutions".
SIGLAS_EDICION: Dict[str, str] = {
    "PRI": "Build & Battle / Prerelease",
    "PRERELEASE": "Build & Battle / Prerelease",
    "PREREL": "Build & Battle / Prerelease",
    "PRELANZAMIENTO": "Build & Battle / Prerelease",
    "LEAGUE": "League / Battle Deck / Tin / Collection",
    "TIN": "League / Battle Deck / Tin / Collection",
}


class ReconocimientoInvalido(ValueError):
    """The model payload cannot be turned into a usable recognition."""


# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #
PROMPT_RECONOCIMIENTO = (
    "Eres un experto en juegos de cartas coleccionables (TCG). Identifica la carta que se te muestra o describe.\n"
    "Responde SOLO con un JSON válido, sin texto adicional ni markdown, con exactamente estas claves "
    '(la del nombre es "nombre", nunca "name"):\n'
    '{\n'
    '  "juego": "mtg|pokemon|yugioh|onepiece|lorcana|otro",\n'
    '  "nombre": "nombre exacto de la carta",\n'
    '  "numero": "número de colección o vacío",\n'
    '  "idioma": "ES|EN|JP|Otro",\n'
    '  "codigo_set": "sigla de expansión y número exactos, ej. SSP 057, SVP 085, MEW 151/165, o vacío",\n'
    '  "tipo_edicion": "Estándar|Promo|Build & Battle / Prerelease|League / Battle Deck / Tin / Collection|Play! Pokémon / Prize Pack",\n'
    '  "acabado_rareza": "Normal (Non-Holo)|Reverse Holo|Holo|Double Rare (ex / V)|Ultra Rare (Full Art)|'
    'Illustration Rare (IR)|Special Illustration Rare (SIR)|Hyper Rare (Gold)|Master Ball / Poké Ball Holo",\n'
    '  "diferencias_visuales": ["marca, sello o número de copyright visible"]\n'
    "}\n"
    "Criterios:\n"
    "- idioma: léelo en el texto de la propia carta. ES si está en español "
    '("Evoluciona de", "Entrenador", "Fase 1"); EN si está en inglés '
    '("Evolves from", "Trainer", "Stage 1"); JP si es japonés; "Otro" si el texto no se puede leer.\n'
    '- codigo_set: la sigla y el número impresos en la carta, juntos y tal cual (ej. "SSP 057"). '
    'La sigla es SOLO la del set (ej. DRR en "DRR 087/182"): nunca uses palabras de estampas o sellos '
    '(Prerelease, PRI, PRE, League, Tin) como sigla; si no encuentras la del set, escribe solo el número.\n'
    '- tipo_edicion: "Promo" si trae estrella negra PROMO o código de set promo (SVP, SWSH, SM, XY, BW); '
    '"Build & Battle / Prerelease" si tiene una estampa o sello de kit adicional (la palabra Prerelease, '
    'un sello del Build & Battle) en cualquier posición de la carta —que no sea el símbolo de expansión normal— '
    'o es una promo numerada de kit de prelanzamiento; '
    '"League / Battle Deck / Tin / Collection" si es una impresión de mazo preconstruido, lata, caja o colección '
    "(incluye la no-holo de una carta que suele ser holo y el Cosmos Holo de lata); "
    '"Play! Pokémon / Prize Pack" si tiene el logo de Play! Pokémon estampado en la ilustración; '
    '"Estándar" si es una carta regular de expansión; nunca lo marques si la carta trae además una estampa '
    'que no sea el símbolo de expansión. '
    'El logo o sello de edición puede estar a la izquierda o a la derecha: revisa ambos lados antes de decidir.\n'
    "- acabado_rareza: el acabado y la rareza que se ven en la carta (borde, foil, arte). "
    "Si el juego NO es Pokémon, usa en lugar de la lista anterior uno de: "
    "Non-Foil|Foil|Holo|Full Art|Alt Art|Promo|Common|Uncommon|Rare|Super Rare|Ultra Rare|Secret Rare|Mythic Rare, "
    "y nunca valores exclusivos de Pokémon (Reverse Holo, Double Rare (ex / V), IR, SIR, Hyper Rare, Master Ball). "
    "Del mismo modo, en tipo_edicion nunca uses 'Play! Pokémon / Prize Pack' si el juego no es Pokémon.\n"
    "- diferencias_visuales: solo marcas que afecten el valor o identifiquen el origen "
    "(número de copyright, borde, ilustración alternativa, sello estampado encima de la ilustración). "
    "NO incluyas el símbolo de expansión impreso en la carta (la marca que identifica el set, p. ej. la de "
    "Destined Rivals): está en todas las cartas del set y el set ya se reporta aparte. "
    "Usa [] si no hay ninguna.\n"
)


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #
def _ascii(texto: Any) -> str:
    """Lowercase, accent-free, non-ascii-stripped form used for every comparison."""
    if not isinstance(texto, str):
        return ""
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii").lower().strip()


def _contiene(texto: str, *fragmentos: str) -> bool:
    """Substring match with word edges: 'tin' matches 'Tin' but not 'latin'."""
    for fragmento in fragmentos:
        patron = r"(?<![a-z])" + re.escape(fragmento) + r"(?![a-z])"
        if re.search(patron, texto):
            return True
    return False


def _coincide_enum(texto: str, valores: Sequence[str]) -> Optional[str]:
    objetivo = _ascii(texto)
    for valor in valores:
        if objetivo == _ascii(valor):
            return valor
    return None


def normalizar_idioma(valor: Any) -> str:
    """Any language hint ('Español', 'en', 'japanese') -> one of IDIOMAS."""
    texto = _ascii(valor)
    if texto in ("es", "esp", "espanol", "spanish", "castellano"):
        return "ES"
    if texto in ("en", "eng", "english", "ingles"):
        return "EN"
    if texto in ("jp", "jpn", "japones", "japanese", "japon"):
        return "JP"
    return "Otro"


def normalizar_tipo_edicion(valor: Any = "", juego: str = "pokemon", *, codigo_set: str = "") -> str:
    """Coerce a model answer into one of TIPOS_EDICION ('' when unreadable).

    The artwork wins when the model answered; the promo set-code heuristic only
    fills the gap when it did not (see PREFIXES_PROMO). An empty result means
    "not detected" — never a guess dressed up as "Estándar".
    """
    es_pokemon = _ascii(juego) == "pokemon"
    texto = _ascii(valor)
    resultado = ""
    if texto:
        exacto = _coincide_enum(texto, TIPOS_EDICION)
        if exacto:
            resultado = exacto
        elif _contiene(texto, "prize", "play pokemon", "play!"):
            resultado = _TIPO_EDICION_POKEMON
        # Before the "battle deck" family: "Build & Battle" also contains "battle".
        elif _contiene(texto, "build", "prerelease", "pre release", "prelanzamiento", "sello", "stamped", "sellada"):
            resultado = "Build & Battle / Prerelease"
        elif _contiene(texto, "league", "battle deck", "tin", "collection", "coleccion", "cosmos holo", "preconstructed", "preconstruido"):
            resultado = "League / Battle Deck / Tin / Collection"
        elif _contiene(texto, "promo", "black star", "estrella negra", "svp"):
            resultado = "Promo"
        elif _contiene(texto, "standard", "estandar", "regular", "base"):
            resultado = "Estándar"

    # The model read a product stamp as the set code while calling the card
    # "Estándar": the payload contradicts itself and the stamp on the artwork
    # is the harder evidence.
    particulas = (codigo_set or "").strip().split()
    sigla = particulas[0].upper() if particulas else ""
    if sigla in SIGLAS_EDICION and resultado in ("", "Estándar"):
        resultado = SIGLAS_EDICION[sigla]

    if not resultado and sigla in PREFIXES_PROMO:
        resultado = "Promo"

    if resultado == _TIPO_EDICION_POKEMON and not es_pokemon:
        return ""
    return resultado


def normalizar_acabado(valor: Any, juego: str = "pokemon") -> str:
    """Coerce a model answer into the finish vocabulary of that game.

    Returns '' when unreadable. Pokémon-only finishes are rejected for every
    other game so a Magic or Yu-Gi-Oh! card is never dressed in Pokémon terms.
    """
    texto = _ascii(valor)
    if not texto:
        return ""
    es_pokemon = _ascii(juego) == "pokemon"
    if not es_pokemon:
        if texto in _ACABADOS_EXCLUSIVOS_POKEMON:
            return ""
        # Token-level rejection: the model rarely echoes the enum value verbatim.
        if _contiene(
            texto,
            "reverse",
            "double rare",
            "illustration rare",
            "special illustration",
            "hyper rare",
            "master ball",
            "poke ball",
        ):
            return ""
        exacto = _coincide_enum(texto, ACABADOS_OTROS_JUEGOS)
        if exacto:
            return exacto
        for claves, resultado in _REGLAS_ACABADO_OTROS:
            if _contiene(texto, *claves):
                return resultado
        return ""

    exacto = _coincide_enum(texto, ACABADOS_RAREZA)
    if exacto:
        return exacto
    for claves, resultado in _REGLAS_ACABADO_POKEMON:
        if _contiene(texto, *claves):
            return resultado
    return ""


def _lista_textos(valor: Any) -> Tuple[str, ...]:
    """Accept ['a', 'b'], 'a; b' or 'a\\nb'; drop blanks."""
    if valor is None:
        return ()
    if isinstance(valor, str):
        crudos: Sequence[Any] = re.split(r"[;\n|]", valor)
    elif isinstance(valor, (list, tuple)):
        crudos = valor
    else:
        crudos = (valor,)
    return tuple(str(item).strip() for item in crudos if str(item).strip())


def _texto(valor: Any) -> str:
    if isinstance(valor, str):
        return valor.strip()
    if isinstance(valor, (list, tuple)):
        return " ".join(_texto(item) for item in valor).strip()
    if isinstance(valor, dict):
        return " ".join(_texto(item) for item in valor.values()).strip()
    return ""


_CLAVES_ESPERADAS = frozenset(
    {"nombre", "name", "juego", "numero", "codigo_set", "idioma", "tipo_edicion"}
)


def _tiene_claves_utiles(obj: dict) -> bool:
    """True when the object looks like a card payload, not a wrapper."""
    return bool(_CLAVES_ESPERADAS & obj.keys())


def extraer_json(texto: Any) -> Optional[dict]:
    """Extrae un objeto JSON del texto devuelto por el modelo.

    Tolera prosa alrededor del JSON, vallas de markdown, JSON embebido
    en objetos anidados ({"card": {...}}) y comas finales.
    Devuelve None si no hay objeto JSON recuperable.
    """
    if isinstance(texto, dict):
        return texto
    if not isinstance(texto, str) or not texto.strip():
        return None

    # 1) El texto completo es JSON válido.
    try:
        obj = json.loads(texto)
        if isinstance(obj, dict) and _tiene_claves_utiles(obj):
            return obj
        if isinstance(obj, list) and obj and isinstance(obj[0], dict):
            return obj[0]
    except Exception:
        pass

    decoder = json.JSONDecoder()

    # 2) JSON embebido en prosa: escaneo desde cada '{'.
    for match in re.finditer(r"\{", texto):
        try:
            obj, _ = decoder.raw_decode(texto, match.start())
        except Exception:
            continue
        if isinstance(obj, dict) and _tiene_claves_utiles(obj):
            return obj
        if isinstance(obj, list) and obj and isinstance(obj[0], dict):
            return obj[0]

    # 3) JSON anidado dentro de un objeto ({"card": {...}}).
    for match in re.finditer(r"\{", texto):
        try:
            obj, _ = decoder.raw_decode(texto, match.start())
        except Exception:
            continue
        if isinstance(obj, dict):
            for valor in obj.values():
                if isinstance(valor, dict) and valor and _tiene_claves_utiles(valor):
                    return valor
                if isinstance(valor, list) and valor and isinstance(valor[0], dict):
                    return valor[0]

    return None


def nombre_usable(nombre: str) -> bool:
    """False for empty values and schema echoes like '...' or 'mtg|pokemon'."""
    limpio = (nombre or "").strip()
    if not limpio:
        return False
    if set(limpio) <= {".", " ", "\t"}:
        return False
    if "|" in limpio:
        return False
    return True


# --------------------------------------------------------------------------- #
# DTO
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Reconocimiento:
    """Everything the bot knows about a card *before* it asks for a price."""

    juego: str = "otro"
    nombre: str = ""
    numero: str = ""
    idioma: str = "Otro"
    codigo_set: str = ""
    tipo_edicion: str = ""
    acabado_rareza: str = ""
    diferencias_visuales: Tuple[str, ...] = field(default=())

    @classmethod
    def desde_payload(cls, payload: Any) -> "Reconocimiento":
        """Build the DTO from raw model JSON. Never raises on a bad enum value."""
        if isinstance(payload, str):
            payload = extraer_json(payload)
        if not isinstance(payload, Mapping):
            raise ReconocimientoInvalido(
                f"se esperaba un objeto JSON y llegó {type(payload).__name__}"
            )

        codigo_set = " ".join(_texto(payload.get("codigo_set")).split())
        juego = _ascii(payload.get("juego")) or "otro"
        # Some models answer with the English key "name"; accept it as an alias.
        nombre = _texto(payload.get("nombre")) or _texto(payload.get("name"))
        return cls(
            juego=juego,
            nombre=nombre,
            numero=_texto(payload.get("numero")),
            idioma=normalizar_idioma(payload.get("idioma")),
            codigo_set=codigo_set,
            tipo_edicion=normalizar_tipo_edicion(payload.get("tipo_edicion"), juego, codigo_set=codigo_set),
            acabado_rareza=normalizar_acabado(payload.get("acabado_rareza"), juego),
            diferencias_visuales=_lista_textos(payload.get("diferencias_visuales")),
        )

    @property
    def idioma_etiqueta(self) -> str:
        return IDIOMA_ETIQUETA.get(self.idioma, IDIOMA_ETIQUETA["Otro"])

    @property
    def codigo_o_numero(self) -> str:
        """Collector reference shown to the user: set code first, number as fallback."""
        return self.codigo_set or self.numero
