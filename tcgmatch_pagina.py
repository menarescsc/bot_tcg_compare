"""Per-language price table read from a public TCGmatch product page.

The v1 API exposes a single blended price per card (``GET /v1/marketplace/
cards/{id}/price``). The per-language breakdown the site shows under
"Referencia de Precio" is not an API field at all: it only lives inside the
page's embedded Next.js payload. This module reads that public page.

Contract:
  * 0 API credits — one plain GET, same page the bot already links to.
  * NOT part of the TCGmatch API. The structure can change without notice, so
    every failure returns ``None`` and the price block keeps working.
  * Successful reads are cached per URL; failures are not (a transient error
    must not stick for the whole process).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import requests

TIMEOUT = 8.0

#: ``byLanguage`` keys used by TCGmatch, mapped to the labels the bot already
#: prints for ``IDIOMA_ETIQUETA`` so both lines read the same.
IDIOMAS: Dict[str, str] = {
    "spanish": "Español",
    "english": "Inglés",
    "japanese": "Japonés",
    "portuguese": "Portugués",
}

_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)

_CACHE: Dict[str, Tuple["PrecioIdioma", ...]] = {}


@dataclass(frozen=True)
class PrecioIdioma:
    """One row of the page's per-language reference table."""

    idioma: str
    mercado: Optional[int]
    minimo: Optional[int]
    maximo: Optional[int]
    vendedores: int


def _descargar(url: str) -> str:
    respuesta = requests.get(
        url,
        timeout=TIMEOUT,
        headers={"User-Agent": "BotTCGCompare/1.0 (+https://bot-tcg-compare.onrender.com)"},
    )
    respuesta.raise_for_status()
    return respuesta.text


def _entero(valor) -> Optional[int]:
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def _buscar_by_language(nodo):
    """First ``byLanguage`` object anywhere in the embedded JSON payload."""
    if isinstance(nodo, dict):
        hijo = nodo.get("byLanguage")
        if isinstance(hijo, dict) and hijo:
            return hijo
        for valor in nodo.values():
            encontrado = _buscar_by_language(valor)
            if encontrado:
                return encontrado
    elif isinstance(nodo, list):
        for item in nodo:
            encontrado = _buscar_by_language(item)
            if encontrado:
                return encontrado
    return None


def leer_precios_por_idioma(url: str) -> Optional[Tuple[PrecioIdioma, ...]]:
    """Rows of the per-language price table, or ``None`` when unavailable.

    Never raises: a missing page, a changed payload or a network error all
    degrade to "no breakdown", because the quote must survive without it.
    """
    if not url:
        return None
    cacheado = _CACHE.get(url)
    if cacheado is not None:
        return cacheado
    try:
        html = _descargar(url)
        coincidencia = _NEXT_DATA.search(html)
        if not coincidencia:
            return None
        datos = json.loads(coincidencia.group(1))
        por_idioma = _buscar_by_language(datos)
        if not por_idioma:
            return None

        filas = []
        for clave, valor in por_idioma.items():
            if not isinstance(valor, dict):
                continue
            precios = valor.get("prices") if isinstance(valor.get("prices"), dict) else {}
            filas.append(
                PrecioIdioma(
                    idioma=IDIOMAS.get(clave, str(clave).capitalize()),
                    mercado=_entero(precios.get("market")),
                    minimo=_entero(precios.get("low")),
                    maximo=_entero(precios.get("high")),
                    vendedores=_entero(valor.get("countSellers")) or 0,
                )
            )
        if not filas:
            return None

        resultado = tuple(filas)
        _CACHE[url] = resultado
        return resultado
    except Exception as exc:  # noqa: BLE001 - degradation is the whole point
        print(f"[tcgmatch.pagina] sin desglose por idioma: {type(exc).__name__}: {exc}")
        return None
