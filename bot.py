import os
import re
import base64
import asyncio
import threading
import time
import unicodedata
import requests
from io import BytesIO
from typing import Optional, Tuple
from PIL import Image
from flask import Flask
from openai import OpenAI
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

from dotenv import load_dotenv

from tcgmatch import CardPrice, CardSummary, TCGMatchClient, TCGMatchError
from tcgmatch_pagina import PrecioIdioma, leer_precios_por_idioma
from reconocimiento import (
    PROMPT_RECONOCIMIENTO,
    SIGLAS_EDICION,
    Reconocimiento,
    ReconocimientoInvalido,
    extraer_json,
    nombre_usable,
)

# Model ids verified against GET https://openrouter.ai/api/v1/models. A wrong
# id fails 404 on every request, so never invent one: check `data[].id` first.
MODELOS_IMAGEN = (
    ("google/gemma-4-26b-a4b-it:free", True),
    ("google/gemma-4-31b-it:free", True),
    ("meta/muse-ember-1.1:free", True),
    ("nvidia/nemotron-3.5-super-vl:free", True),
    ("openrouter/free", False),
)
MODELOS_TEXTO = (
    ("google/gemma-4-26b-a4b-it:free", True),
    ("nvidia/nemotron-3.5-lightning:free", False),
    ("meta/muse-ember-1.1:free", True),
    ("nvidia/nemotron-3.5-super-vl:free", True),
    ("openrouter/free", False),
)

# Phone photos are ~12MP; sent raw they become multi-MB base64 payloads that
# upstream providers reject. Vision models downscale internally anyway.
LADO_MAXIMO_IMAGEN = 2048

# Local development only: reads .env if present. It never overrides variables
# that the platform (Render) already injected, so production is unaffected.
load_dotenv()

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("NARAROUTER_API_KEY")
OPENROUTER_BASE_URL = os.environ.get("OPENROUTER_BASE_URL") or os.environ.get("NARAROUTER_BASE_URL") or "https://openrouter.ai/api/v1"
PORT = int(os.environ.get("PORT", 10000))

# TCGmatch: the key only lives in the Authorization header (never in a URL).
# Without TCGMATCH_API_KEY the client reports is_configured=False and every
# TCGmatch lookup silently falls back to the other price sources.
TCGMATCH_CLIENT = TCGMatchClient.from_env(timeout=10.0)

client = OpenAI(
    base_url=OPENROUTER_BASE_URL,
    api_key=OPENROUTER_API_KEY,
    default_headers={
        "HTTP-Referer": "https://bot-tcg-compare.onrender.com",
        "X-Title": "Bot TCG Compare"
    }
)

app_web = Flask(__name__)

@app_web.route("/")
def health_check():
    return "Bot TCG activo (OpenRouter + TCGdex + TCGmatch)", 200

def iniciar_servidor_web():
    app_web.run(host="0.0.0.0", port=PORT)

def formato_clp(valor_usd: float, dolar: float) -> str:
    pesos = int(round(valor_usd * dolar))
    return f"{pesos:,}".replace(",", ".")

_DOLAR_CACHE = {"valor": None, "fecha": "", "ts": 0.0}
_DOLAR_TTL = 3600

def _dolar_mindicador() -> tuple:
    r = requests.get("https://mindicador.cl/api/dolar", timeout=5)
    j = r.json()["serie"][0]
    return float(j["valor"]), j.get("fecha", "")[:10]

def _dolar_indicadores_cl() -> tuple:
    r = requests.get("https://indicadores.cl/api/v1/dolar.json", timeout=5)
    j = r.json()
    return float(j["valor"]), j.get("fecha", "")[:10]

def _dolar_preciodolarhoy() -> tuple:
    r = requests.get("https://preciodolarhoy.cl/api/hoy.json", timeout=5)
    j = r.json()["dolar"]
    return float(j["valor"]), (j.get("vigente_para") or "")[:10]

def _dolar_boostr() -> tuple:
    r = requests.get("https://api.boostr.cl/economy/indicator/dolar.json", timeout=5)
    j = r.json()["data"]
    return float(j["value"]), j.get("date", "")

_FUENTES_DOLAR = (_dolar_mindicador, _dolar_indicadores_cl, _dolar_preciodolarhoy, _dolar_boostr)

def obtener_dolar_info() -> tuple:
    """Dólar observado (Banco Central de Chile) del día, con caché de 1 hora.

    Cadena de respaldo: si una fuente falla o entrega basura, se prueba la siguiente.
    """
    ahora = time.time()
    if _DOLAR_CACHE["valor"] and ahora - _DOLAR_CACHE["ts"] < _DOLAR_TTL:
        return _DOLAR_CACHE["valor"], _DOLAR_CACHE["fecha"]
    for fuente in _FUENTES_DOLAR:
        try:
            valor, fecha = fuente()
            if 400 <= valor <= 3000:
                _DOLAR_CACHE.update(valor=valor, fecha=fecha, ts=ahora)
                return valor, fecha
        except Exception:
            continue
    if _DOLAR_CACHE["valor"]:
        return _DOLAR_CACHE["valor"], _DOLAR_CACHE["fecha"]
    return 950.0, ""


# --------------------------------------------------------------------------- #
# TCGmatch: fuente primaria de precios en CLP, con fallback a las demás
# --------------------------------------------------------------------------- #
_TCGMATCH_JUEGOS_TTL = 6 * 3600  # la API también cachea /marketplace/games 6h
_TCGMATCH_JUEGOS_CACHE = {"juegos": None, "ts": 0.0}

# Juegos que el identificador devuelve y que TCGmatch publica en su catálogo.
_ALIAS_JUEGOS_TCGMATCH = {
    "mtg": ("magic", "magicthegathering", "mtg"),
    "pokemon": ("pokemon",),
    "yugioh": ("yugioh",),
    "onepiece": ("onepiece",),
    "lorcana": ("lorcana",),
}


def _normalizar_token(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", texto.lower())


def _tcgmatch_catalogo_juegos():
    """Lista de juegos del catálogo, cacheada en memoria 6h (1 crédito por ciclo)."""
    ahora = time.time()
    cacheado = _TCGMATCH_JUEGOS_CACHE["juegos"]
    if cacheado is not None and ahora - _TCGMATCH_JUEGOS_CACHE["ts"] < _TCGMATCH_JUEGOS_TTL:
        return cacheado
    juegos = list(TCGMATCH_CLIENT.list_games())
    _TCGMATCH_JUEGOS_CACHE.update(juegos=juegos, ts=ahora)
    return juegos


def _tcgmatch_juego_id(juego: str) -> Optional[str]:
    """Traduce el juego detectado ('mtg', 'pokemon', ...) al id del catálogo TCGmatch."""
    objetivo = _normalizar_token(juego)
    if objetivo not in _ALIAS_JUEGOS_TCGMATCH:
        return None  # 'otro' y compañía: ni se consulta, ni se gastan créditos
    candidatos = [c for c in _ALIAS_JUEGOS_TCGMATCH[objetivo] if c] + [objetivo]
    for juego_api in _tcgmatch_catalogo_juegos():
        gid = _normalizar_token(juego_api.id)
        gname = _normalizar_token(juego_api.name)
        for candidato in candidatos:
            if candidato == gid or candidato == gname or candidato in gname:
                return juego_api.id
    return None


def _extraer_numero_carta(numero: str) -> Optional[str]:
    """'SSP 057', '4/102' o 'BT3-092' -> '57', '4' o '92' (sin ceros a la izquierda)."""
    numero = (numero or "").strip()
    if not numero:
        return None
    fragmento = numero.split("/")[0]
    digitos = re.findall(r"\d+", fragmento)
    if not digitos:
        return None
    normalizado = digitos[-1].lstrip("0")
    return normalizado or "0"


def _numero_coincide(carta: CardSummary, numero_buscado: Optional[str]) -> bool:
    if not numero_buscado:
        return False
    tokens = (carta.code or "").split()
    candidatos = [carta.code or "", tokens[-1] if tokens else ""]
    for candidato in candidatos:
        digitos = re.findall(r"\d+", candidato)
        if not digitos:
            continue
        normalizado = digitos[-1].lstrip("0") or "0"
        if normalizado == numero_buscado:
            return True
    return False


def _partes_codigo(codigo: str) -> tuple:
    """('SSP', '57') for 'SSP 057', (None, '4') for '4/102', ('BT3-092', None)."""
    texto = (codigo or "").strip().upper()
    if not texto:
        return (None, None)
    particula = texto.split()[0]
    if particula.replace("/", "").isdigit():
        digitos = re.findall(r"\d+", texto)
        return (None, digitos[0].lstrip("0") or "0" if digitos else None)
    resto = " ".join(texto.split()[1:])
    digitos = re.findall(r"\d+", resto)
    return (particula, digitos[0].lstrip("0") or "0" if digitos else None)


def _codigos_coinciden(codigo_api: Optional[str], codigo_detectado: str) -> bool:
    """True when a TCGmatch ``code`` is the card the vision model reported.

    Set codes are compared case-insensitively and collector numbers ignoring
    leading zeros ('SSP 057' == 'SSP 057/191'). Two different set codes never
    match, even when the collector number happens to be the same.
    """
    if not codigo_api or not codigo_detectado:
        return False
    izq, der = codigo_api.strip().upper(), codigo_detectado.strip().upper()
    if izq == der:
        return True
    sigla_izq, num_izq = _partes_codigo(izq)
    sigla_der, num_der = _partes_codigo(der)
    if sigla_izq and sigla_der:
        if sigla_izq != sigla_der:
            return False
        return num_izq is None or num_der is None or num_izq == num_der
    # One side carries no set code ('4/102'): only the collector number is left.
    if num_izq is None or num_der is None:
        return False
    return num_izq == num_der


def _tcgmatch_mejor_carta(carts, nombre: str, numero: str, sigla: Optional[str] = None,
                          edicion: str = "") -> Optional[CardSummary]:
    """Elige la carta más probable de un resultado de búsqueda. Vacío si no hay candidato.

    The edition filter runs FIRST: the regular printing and the catch-all
    'Miscellaneous' product share a name and a collector number, so name
    matching alone would always drop the variant. Then ``sigla`` picks the
    expansion. A filter that matches nothing leaves the pool untouched.
    """
    lista = list(carts)
    if not lista:
        return None
    if edicion:
        es_producto = _edicion_es_producto(edicion)
        misma_edicion = [c for c in lista if _ficha_es_producto(c) == es_producto]
        if misma_edicion:
            lista = misma_edicion
    objetivo = _normalizar_token(nombre)
    if not objetivo:
        return None
    exactas = [c for c in lista if _normalizar_token(c.name) == objetivo]
    if exactas:
        pool = exactas
    else:
        pool = [c for c in lista if objetivo in _normalizar_token(c.name) or _normalizar_token(c.name) in objetivo]
    if not pool:
        return None
    numero_buscado = _extraer_numero_carta(numero)
    if numero_buscado:
        con_numero = [c for c in pool if _numero_coincide(c, numero_buscado)]
        if con_numero:
            pool = con_numero
    solo_cartas = [c for c in pool if c.type == "card"]
    pool = solo_cartas or pool
    if sigla:
        de_la_sigla = [c for c in pool if _set_coincide(c, sigla)]
        if de_la_sigla:
            pool = de_la_sigla
    return pool[0]


def _set_coincide(carta: CardSummary, sigla: str) -> bool:
    """True when the ficha is filed under the detected expansion code."""
    codigo_set = (carta.set.code if carta.set else None) or ""
    if codigo_set:
        return codigo_set.strip().upper() == sigla.strip().upper()
    # No set code exposed: fall back to the card code's own sigla.
    sigla_carta, _ = _partes_codigo(carta.code or "")
    return bool(sigla_carta) and sigla_carta == sigla.strip().upper()


# TCGmatch files every printing that is not part of an expansion (prerelease
# kits, league decks, tins, blisters) under a catch-all set. Those fichas can
# cost an order of magnitude more than the regular printing of the same number.
_SET_GENERICO = "miscellaneous"
_NOMBRES_PRODUCTO = ("prerelease", "pre release", "build and battle", "league", "battle deck", "staff")


def _ficha_es_producto(carta: CardSummary) -> bool:
    """True for a printing kept outside the expansion (prerelease, league, tin)."""
    if any(marca in _normalizar_dato(carta.name) for marca in _NOMBRES_PRODUCTO):
        return True
    return _SET_GENERICO in _normalizar_dato(carta.set.name if carta.set else "")


def _edicion_es_producto(tipo_edicion: str) -> bool:
    """True when the vision model read a non-expansion printing.

    ``Promo`` is excluded: promos carry their own set code (SVP, SWSH...), so
    they are matched by sigla, not by the catch-all set.
    """
    texto = _normalizar_dato(tipo_edicion)
    if not texto or texto == "estandar" or texto == "promo":
        return False
    return True


def _tcgmatch_buscar(nombre: str, codigo_set: str, game_id: str) -> list:
    """Two-step search per the TCGmatch recipe.

    1. ``q='{nombre} {codigo_set}'`` (limit 10) — the exact hit.
    2. If that yields no card whose ``code`` matches the detected set code,
       retry with ``q='{nombre}'`` and filter locally by ``code``.

    Returns [] when a set code was detected but nothing matches it: quoting a
    different printing under the user's code would be a lie, and the other price
    sources (TCGdex / Scryfall / YGOPRODeck) pick the query up from there.
    """
    sigla, _ = _partes_codigo(codigo_set)
    # The model read a product stamp as the set code: the combined query can
    # only return nothing (production: 'PRI 087/182' -> 0 results -> a wasted
    # credit and a second call). Search by name — filtering still runs on the
    # collector number below, so only this code's fichas survive.
    es_estampa = bool(sigla and sigla in SIGLAS_EDICION)
    consulta = nombre if es_estampa else (f"{nombre} {codigo_set}".strip() if codigo_set else nombre)
    candidatos = list(TCGMATCH_CLIENT.search_cards(consulta, game=game_id, limit=10).cards)
    if not codigo_set:
        return candidatos
    if candidatos and not any(c.code for c in candidatos):
        return candidatos  # the API exposed no ``code``: there is nothing to filter on

    exactos = [c for c in candidatos if _codigos_coinciden(c.code, codigo_set)]
    if exactos:
        return exactos
    if es_estampa:
        return []  # the name query already ran: repeating it changes nothing

    candidatos = list(TCGMATCH_CLIENT.search_cards(nombre, game=game_id, limit=10).cards)
    exactos = [c for c in candidatos if _codigos_coinciden(c.code, codigo_set)]
    if exactos:
        return exactos
    if candidatos and not any(c.code for c in candidatos):
        return candidatos
    return []


def _clp(valor) -> str:
    return f"${int(round(valor)):,}".replace(",", ".")


def _md(texto) -> str:
    """Escapa los caracteres reservados de Markdown legacy de Telegram."""
    if not texto:
        return ""
    return re.sub(r"([_*`\[\]\\])", r"\\\1", str(texto))


def _normalizar_dato(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", texto.lower()).strip()


def _mismo_dato(izquierdo: str, derecho: str) -> bool:
    """True when two labels say the same thing in different vocabularies."""
    a, b = _normalizar_dato(izquierdo), _normalizar_dato(derecho)
    if not a or not b:
        return False
    return a == b or a in b or b in a


def _codigo_de_ficha(carta: CardSummary) -> str:
    """'DRI 087/182' built from the API's own ``set.code`` + ``code``.

    The search payload is the source of truth for the printed code; the
    model's ``codigo_set`` is only the search key (it read a prerelease
    stamp as 'PRI 087/182' in production). A ``code`` that already carries
    the sigla ('SSP 057') is returned as is.
    """
    numero = (carta.code or "").strip()
    if not numero:
        return ""
    sigla = ((carta.set.code if carta.set else None) or "").strip()
    if sigla and not numero.upper().startswith(sigla.upper()):
        return f"{sigla} {numero}"
    return numero


def _tcgmatch_bloque(carta: CardSummary, precio: CardPrice, recon: Optional[Reconocimiento] = None,
                     alternativas: Optional[list] = None,
                     desglose: Optional[Tuple[PrecioIdioma, ...]] = None) -> str:
    """Structured card sheet: what was detected, then the CLP price of today."""
    recon = recon or Reconocimiento(juego=carta.game.id, nombre=carta.name, codigo_set=carta.code or "")
    nombre = recon.nombre or carta.name
    codigo = _codigo_de_ficha(carta) or recon.codigo_set or ""

    lineas = [f"🃏 *Carta detectada:* {_md(nombre)}" + (f" ({_md(codigo)})" if codigo else "")]
    if carta.set:
        lineas.append(f"🗂️ _Set:_ {_md(carta.set.name)}")
    # TCGmatch publishes no language field on the API: say what the number is.
    lineas.append(f"🗣 *Idioma detectado:* {recon.idioma_etiqueta}")
    if desglose:
        lineas.append(
            "_El precio de abajo agrupa todos los idiomas; el desglose por idioma está al final._"
        )
    else:
        lineas.append(
            "_TCGmatch no separa por idioma en su catálogo: el precio de abajo agrupa todas las publicaciones de esta ficha._"
        )
    lineas.append(f"🏷️ *Edición / Origen:* {_md(recon.tipo_edicion or 'No detectado')}")
    lineas.append(f"✨ *Acabado / Rareza:* {_md(recon.acabado_rareza or 'No detectado')}")

    detalles = [item for item in recon.diferencias_visuales if item]
    # The catalog rarity is only worth a line when it says something the vision
    # model did not already ("Reverse Holo" vs "Reverse Holo" adds nothing).
    if carta.rarity and not _mismo_dato(recon.acabado_rareza, carta.rarity):
        detalles.append(f"Rareza en catálogo: {carta.rarity}")
    if detalles:
        lineas.append(f"🔍 *Detalles notables:* {_md(' · '.join(detalles))}")

    varias_fichas = bool(alternativas) and len(alternativas) > 1
    if varias_fichas:
        lineas.append("")
        lineas.append(f"⚠️ *TCGmatch tiene {len(alternativas)} fichas para este código:*")
        for alt in alternativas:
            etiqueta = f"*{_md(alt.name)}*" + (f" · {_md(alt.code)}" if alt.code else "")
            if alt.set and alt.set.name:
                etiqueta += f" · {_md(alt.set.name)}"
            # Only one ficha is quoted (see _tcgmatch_precio): mark which one.
            marcada = " 💰" if alt.id == carta.id else ""
            lineas.append(
                f"• {etiqueta}{marcada} — [ver ficha]({alt.url})" if alt.url else f"• {etiqueta}{marcada}"
            )

    lineas.append("")
    lineas.append("💰 *Precio de hoy en TCGmatch (CLP):*")
    if varias_fichas:
        cotizada = f"*{_md(carta.name)}*" + (f" · {_md(carta.code)}" if carta.code else "")
        if carta.set and carta.set.name:
            cotizada += f" — {_md(carta.set.name)}"
        lineas.append(f"↳ _Precio de:_ {cotizada}")
    if precio.market is not None:
        lineas.append(f"• *Mercado:* {_clp(precio.market)} CLP")
        lineas.append(f"  ↳ _Trade 80%:_ {_clp(precio.market * 0.8)} CLP")
    if precio.low is not None:
        lineas.append(f"• *Mínimo:* {_clp(precio.low)} CLP")
    if precio.high is not None:
        lineas.append(f"• *Máximo:* {_clp(precio.high)} CLP")
    lineas.append(f"• _Publicaciones:_ {precio.listings}")
    if precio.market is None and precio.low is None and precio.high is None:
        lineas.append("_Sin publicaciones activas en TCGmatch hoy._")

    if desglose:
        lineas.append("")
        lineas.append("💱 *Precio por idioma en TCGmatch:*")
        for fila in desglose:
            partes = []
            if fila.mercado is not None:
                partes.append(f"Mercado {_clp(fila.mercado)}")
            if fila.minimo is not None:
                partes.append(f"Mín {_clp(fila.minimo)}")
            if fila.maximo is not None:
                partes.append(f"Máx {_clp(fila.maximo)}")
            vendedores = ""
            if fila.vendedores:
                vendedores = f" · {fila.vendedores} vendedor" + ("es" if fila.vendedores != 1 else "")
            marca = " ← _idioma detectado_" if fila.idioma == recon.idioma_etiqueta else ""
            lineas.append(f"• {_md(fila.idioma)}: {' · '.join(partes)}{vendedores}{marca}")

    if carta.url:
        lineas.extend(["", f"🔗 [Ver publicaciones en TCGmatch]({carta.url})"])
    return "\n".join(lineas)


def _tcgmatch_precio(juego: str, nombre: str, numero: str, *, codigo_set: str = "", recon: Optional[Reconocimiento] = None) -> Optional[str]:
    """Precio TCGmatch en CLP. Devuelve None cuando hay que usar las otras fuentes."""
    if not TCGMATCH_CLIENT.is_configured or not nombre:
        return None
    if recon is None:
        recon = Reconocimiento(juego=juego, nombre=nombre, numero=numero, codigo_set=codigo_set)
    codigo_set = codigo_set or recon.codigo_set
    try:
        game_id = _tcgmatch_juego_id(recon.juego or juego)
        if not game_id:
            return None
        candidatos = _tcgmatch_buscar(nombre, codigo_set, game_id)
        if not candidatos:
            return None  # 1-2 créditos gastados en buscar; sin candidato no se paga el precio
        sigla, _ = _partes_codigo(codigo_set)
        carta = _tcgmatch_mejor_carta(candidatos, nombre, numero, sigla, recon.tipo_edicion)
        if carta is None:
            return None
        precio = TCGMATCH_CLIENT.get_card_price(carta.id)
        if precio.market is None and precio.low is None and precio.high is None:
            return None  # nadie publica en TCGmatch: siguen las otras fuentes
        # Every candidate already matched the detected code (tolerantly, see
        # _codigos_coinciden): show them all instead of picking a printing in
        # silence. Without a detected code there is no "same code" claim to make.
        alternativas = candidatos if (codigo_set and carta.code and len(candidatos) > 1) else None
        # 0 credits, one GET to the same page we link to; None on any failure.
        desglose = leer_precios_por_idioma(carta.url)
        return _tcgmatch_bloque(carta, precio, recon, alternativas, desglose)
    except (TCGMatchError, ValueError) as exc:
        # Nunca corta la consulta: fallback a Scryfall / TCGdex / YGOPRODeck.
        print(f"[tcgmatch] fallback a otras fuentes: {exc}")
        return None


def _preparar_imagen(img) -> str:
    """RGB JPEG capped at LADO_MAXIMO_IMAGEN px, returned as base64."""
    foto = img.convert("RGB")
    if max(foto.size) > LADO_MAXIMO_IMAGEN:
        foto.thumbnail((LADO_MAXIMO_IMAGEN, LADO_MAXIMO_IMAGEN), Image.LANCZOS)
    buffer = BytesIO()
    foto.save(buffer, format="JPEG", quality=85)
    return base64.b64encode(buffer.getvalue()).decode("utf-8")


def identificar_carta(contenido, es_imagen=False) -> Reconocimiento:
    """Ask the model for a structured sighting and validate it before pricing.

    Returns a :class:`Reconocimiento`. When no model can name the card, falls
    back to the raw text query (so the user still gets a search) and only
    raises when there is nothing to search for at all.
    """
    prompt = PROMPT_RECONOCIMIENTO
    
    if es_imagen:
        img_b64 = _preparar_imagen(contenido)
        modelos_candidatos = MODELOS_IMAGEN
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}
                ]
            }
        ]
    else:
        modelos_candidatos = MODELOS_TEXTO
        messages = [
            {"role": "system", "content": "Devuelve únicamente un objeto JSON válido sin explicaciones."},
            {"role": "user", "content": f"{prompt}\nCarta consultada: {contenido}"}
        ]

    ultimo_error = None
    for modelo, sin_reasoning in modelos_candidatos:
        try:
            kwargs = {
                "model": modelo,
                "messages": messages,
                "temperature": 0.1,
                "max_tokens": 1500
            }
            if sin_reasoning:
                kwargs["extra_body"] = {"reasoning": {"effort": "none"}}

            response = client.chat.completions.create(**kwargs)
            msg = response.choices[0].message
            texto = (msg.content or "").strip()
            if not texto and hasattr(msg, "reasoning") and msg.reasoning:
                texto = str(msg.reasoning).strip()

            payload = extraer_json(texto)
            if payload is None:
                print(f"[identificar] {modelo}: sin JSON en la respuesta -> {texto[:160]!r}", flush=True)
                ultimo_error = ValueError("No se pudo interpretar el formato de la carta.")
                continue

            recon = Reconocimiento.desde_payload(payload)
            if nombre_usable(recon.nombre):
                return recon
            # Structured but nameless (or a schema echo): try the next model.
            print(f"[identificar] {modelo}: JSON sin nombre usable -> {texto[:160]!r}", flush=True)
            ultimo_error = ReconocimientoInvalido("el modelo no devolvio un nombre de carta")
        except Exception as e:
            print(f"[identificar] {modelo}: {type(e).__name__}: {e}", flush=True)
            ultimo_error = e
            continue

    print(
        f"[identificar] sin resultado tras {len(modelos_candidatos)} modelos "
        f"(imagen={es_imagen}): {type(ultimo_error).__name__}: {ultimo_error}",
        flush=True,
    )

    # No model produced a usable sighting. For text queries the user's own
    # words are still searchable; for photos there is nothing to fall back to.
    if not es_imagen:
        texto_usuario = str(contenido).strip()
        if nombre_usable(texto_usuario):
            return Reconocimiento(nombre=texto_usuario)

    raise ultimo_error

def consultar_precios(info) -> str:
    recon = info if isinstance(info, Reconocimiento) else Reconocimiento.desde_payload(info)
    juego = (recon.juego or "otro").lower()
    nombre = recon.nombre.strip()
    numero = recon.numero.strip()

    bloque_tcgmatch = _tcgmatch_precio(juego, nombre, numero, codigo_set=recon.codigo_set, recon=recon)
    if bloque_tcgmatch:
        return bloque_tcgmatch

    dolar, fecha_dolar = obtener_dolar_info()
    dolar_str = f"{int(round(dolar)):,}".replace(",", ".")
    fecha_str = f" · {fecha_dolar[8:10]}-{fecha_dolar[5:7]}-{fecha_dolar[0:4]}" if len(fecha_dolar) == 10 else ""
    linea_dolar = f"💵 _Dólar ref.: {dolar_str} CLP{fecha_str}_"

    if juego == "mtg":
        r = requests.get(
            f"https://api.scryfall.com/cards/named?fuzzy={requests.utils.quote(nombre)}",
            headers={"User-Agent": "BotTCGCompare/1.0 (+https://bot-tcg-compare.onrender.com)"},
            timeout=10
        )
        if r.status_code == 200 and r.text.strip():
            data = r.json()
            p = data.get("prices", {})
            usd = float(p.get("usd") or 0)
            usd_foil = float(p.get("usd_foil") or 0)
            
            lineas = [
                f"🃏 *{data.get('name')}*",
                f"📦 _Edición:_ {data.get('set_name')} ({data.get('set', '').upper()})",
                "",
                "💰 *Precio de mercado (TCGplayer):*"
            ]
            if usd > 0:
                lineas.append(f"• *Normal:* ${usd:.2f} USD → *{formato_clp(usd, dolar)} CLP*")
                lineas.append(f"  ↳ _Trade 80%:_ {formato_clp(usd * 0.8, dolar)} CLP")
            if usd_foil > 0:
                lineas.append(f"• *Foil:* ${usd_foil:.2f} USD → *{formato_clp(usd_foil, dolar)} CLP*")
                lineas.append(f"  ↳ _Trade 80%:_ {formato_clp(usd_foil * 0.8, dolar)} CLP")
            if usd == 0 and usd_foil == 0:
                lineas.append("• Sin precio USD listado para esta edición.")
            lineas.extend([
                linea_dolar,
                f"🔗 [Ver carta en Scryfall]({data.get('scryfall_uri')})"
            ])
            return "\n".join(lineas)

    elif juego == "yugioh":
        r = requests.get(f"https://db.ygoprodeck.com/api/v7/cardinfo.php?fname={requests.utils.quote(nombre)}", timeout=10)
        if r.status_code == 200 and r.text.strip():
            carta = r.json()["data"][0]
            p = carta["card_prices"][0]
            tcg = float(p.get("tcgplayer_price") or 0)
            
            lineas = [
                f"🐉 *{carta['name']}*",
                f"🏷️ _Tipo:_ {carta.get('type', 'Carta Yu-Gi-Oh!')}",
                "",
                "💰 *Precio de mercado (TCGplayer):*",
                f"• ${tcg:.2f} USD → *{formato_clp(tcg, dolar)} CLP*",
                f"  ↳ _Trade 80%:_ {formato_clp(tcg * 0.8, dolar)} CLP",
                "",
                linea_dolar,
                f"🔗 [Comparar precios en TCGplayer](https://www.tcgplayer.com/search/all/product?q={requests.utils.quote(carta['name'])})"
            ]
            return "\n".join(lineas)

    elif juego == "pokemon":
        try:
            r = requests.get(
                f"https://api.tcgdex.net/v2/en/cards?name={requests.utils.quote(nombre)}",
                timeout=10
            )
            if r.status_code == 200 and r.text.strip():
                lista = r.json()
                if isinstance(lista, list) and lista:
                    num_buscado = numero.split("/")[0].lstrip("0") if "/" in numero else numero.lstrip("0")
                    denominador = int(numero.split("/")[1]) if "/" in numero else 0
                    exactos = [c for c in lista if c.get("name", "").strip().lower() == nombre.lower()]
                    candidatos = [c for c in lista if num_buscado and str(c.get("localId", "")).lstrip("0") == num_buscado]
                    if candidatos:
                        prioridad = [c for c in candidatos if c in exactos] or candidatos
                        seleccion = prioridad[0]
                        if denominador:
                            for c in prioridad[:5]:
                                det_c = requests.get(f"https://api.tcgdex.net/v2/en/cards/{c['id']}", timeout=10)
                                if det_c.status_code == 200 and det_c.text.strip():
                                    total = det_c.json().get("set", {}).get("cardCount", {}).get("total")
                                    if total == denominador:
                                        seleccion = c
                                        break
                    else:
                        seleccion = exactos[0] if exactos else lista[-1]

                    det = requests.get(f"https://api.tcgdex.net/v2/en/cards/{seleccion['id']}", timeout=10)
                    if det.status_code == 200 and det.text.strip():
                        carta = det.json()
                        pricing = carta.get("pricing", {})
                        tcg = pricing.get("tcgplayer", {})
                        
                        nombres_variantes = {
                            "normal": "Normal",
                            "holofoil": "Holofoil ✨",
                            "reverse-holofoil": "Reverse Holo",
                            "1st-edition-holofoil": "1st Edition Holo 🌟",
                            "unlimited-holofoil": "Unlimited Holo"
                        }

                        lineas = [
                            f"⚡ *{carta.get('name')}*",
                            f"📦 _Set:_ {carta.get('set', {}).get('name', 'Desconocido')} (#{carta.get('localId')})",
                            "",
                            "💰 *Precio de mercado (TCGplayer):*"
                        ]
                        tiene_precios = False
                        for variante, vals in tcg.items():
                            if isinstance(vals, dict):
                                market = float(vals.get("marketPrice") or vals.get("midPrice") or 0)
                                if market > 0:
                                    tiene_precios = True
                                    etiqueta = nombres_variantes.get(variante, variante.replace("-", " ").title())
                                    lineas.append(f"• *{etiqueta}:* ${market:.2f} USD → *{formato_clp(market, dolar)} CLP*")
                                    lineas.append(f"  ↳ _Trade 80%:_ {formato_clp(market * 0.8, dolar)} CLP")

                        if tiene_precios:
                            busqueda_url = requests.utils.quote(f"{carta.get('name')} {carta.get('localId')}".strip())
                            lineas.extend([
                                "",
                                linea_dolar,
                                f"🔗 [Comparar publicaciones en TCGplayer](https://www.tcgplayer.com/search/all/product?q={busqueda_url})"
                            ])
                            return "\n".join(lineas)
        except Exception:
            pass

    busqueda_url = requests.utils.quote(f"{nombre} {numero}".strip())
    etiqueta_num = f" (#{numero})" if numero else ""
    return (
        f"🔍 *Carta detectada:* {nombre}{etiqueta_num}\n"
        f"🎮 *Juego:* {juego.upper()}\n\n"
        f"ℹ️ Esta edición o juego aún no tiene cotización automática directa, pero puedes revisar su precio real al instante aquí:\n"
        f"👉 [Ver precios en TCGplayer](https://www.tcgplayer.com/search/all/product?q={busqueda_url})"
    )

def _ids_admin_tcgmatch() -> set:
    """Telegram user ids autorizados para /tcg_usage (TCGMATCH_ADMIN_USER_IDS)."""
    crudo = os.environ.get("TCGMATCH_ADMIN_USER_IDS") or ""
    ids = set()
    for parte in crudo.split(","):
        parte = parte.strip()
        if parte.isdigit():
            ids.add(int(parte))
    return ids


async def tcg_usage(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Comando administrativo /tcg_usage: consumo del mes (0 créditos de TCGmatch)."""
    usuario = update.effective_user
    if not usuario or usuario.id not in _ids_admin_tcgmatch():
        await update.message.reply_text("⛔ Este comando está reservado para administradores.")
        return
    if not TCGMATCH_CLIENT.is_configured:
        await update.message.reply_text(
            "⚠️ *TCGmatch no está configurado.*\nDefine `TCGMATCH_API_KEY` para activarlo.",
            parse_mode="Markdown",
        )
        return
    try:
        uso = TCGMATCH_CLIENT.get_usage()
    except TCGMatchError as exc:
        await update.message.reply_text(
            f"⚠️ *No pude leer el consumo de TCGmatch.*\n`{exc.code or 'error'}` · request `{exc.request_id or '—'}`",
            parse_mode="Markdown",
        )
        return

    plan = uso.plan
    porcentaje = (100.0 * uso.credits_used / plan.credits_included) if plan.credits_included else 0.0
    lineas = [
        "📊 *Consumo TCGmatch*",
        f"• _Plan:_ {plan.name} (`{plan.code}`)",
        f"• _Período:_ {uso.period}",
        f"• _Usados:_ {uso.credits_used:,} de {plan.credits_included:,} ({porcentaje:.1f}%)".replace(",", "."),
        f"• _Disponibles:_ {uso.credits_remaining:,}".replace(",", "."),
    ]
    if uso.credits_over:
        lineas.append(f"• _Excedido:_ {uso.credits_over:,}".replace(",", "."))
    lineas.append(f"• _Llamadas por segundo:_ {plan.rate_limit_per_sec}")
    await update.message.reply_text("\n".join(lineas), parse_mode="Markdown")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mensaje_bienvenida = (
        "👋 *¡Bienvenido a Bot TCG Compare!*\n\n"
        "Consulta el valor de mercado de tus cartas en segundos y convertido a *pesos chilenos (CLP)*.\n\n"
        "📌 *¿Cómo usarlo?*\n"
        "• *Por texto:* Escribe el nombre y número de la carta _(ej: Charizard 4/102 o Lightning Bolt)_.\n"
        "• *Por foto:* Envía una imagen clara y centrada de tu carta.\n\n"
        "🃏 _Soporta Pokémon, Magic (MTG), Yu-Gi-Oh! y búsquedas directas para One Piece y Lorcana._"
    )
    await update.message.reply_text(mensaje_bienvenida, parse_mode="Markdown")

async def manejar_mensaje(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texto_espera = "📸 _Escaneando imagen y buscando precios..._" if update.message.photo else "🔎 _Buscando carta en el mercado..._"
    msg_espera = await update.message.reply_text(texto_espera, parse_mode="Markdown")
    try:
        if update.message.photo:
            foto = await update.message.photo[-1].get_file()
            bytes_foto = await foto.download_as_bytearray()
            img = Image.open(BytesIO(bytes_foto))
            info = identificar_carta(img, es_imagen=True)
        else:
            info = identificar_carta(update.message.text, es_imagen=False)

        respuesta = consultar_precios(info)
        await msg_espera.edit_text(respuesta, parse_mode="Markdown", disable_web_page_preview=True)
    except Exception as exc:
        print(f"[bot] fallo al atender el mensaje: {type(exc).__name__}: {exc}", flush=True)
        mensaje_error = (
            "⚠️ *No pude identificar la carta en este intento.*\n\n"
            "💡 *Consejos para lograrlo:*\n"
            "• Si enviaste una foto, asegúrate de que tenga buena luz, sin reflejos sobre el nombre o el número inferior.\n"
            "• Si escribiste el nombre, prueba agregando el código de colección _(ej: Pikachu 58/102)_.\n\n"
            "🔁 _Si el problema sigue, el servicio de reconocimiento puede estar saturado: intenta de nuevo en unos minutos._"
        )
        await msg_espera.edit_text(mensaje_error, parse_mode="Markdown")

def main():
    threading.Thread(target=iniciar_servidor_web, daemon=True).start()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("tcg_usage", tcg_usage))
    app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO, manejar_mensaje))
    print("Agente TCG (OpenRouter + TCGdex + TCGmatch) iniciado correctamente...")
    app.run_polling()

if __name__ == "__main__":
    main()
