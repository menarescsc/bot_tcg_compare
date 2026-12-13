"""The per-language table is read from the public page, never from the API.

Every test here pins the degradation contract: any failure must return None
instead of raising, because the price block depends on this being optional.
"""

from __future__ import annotations

import json

import pytest
import requests

import tcgmatch_pagina as pagina

URL = "https://tcgmatch.cl/producto/catalogo/41466"

_PAYLOAD = {
    "props": {
        "pageProps": {
            "catalog": {
                "markets": {
                    "tcgmatch": {
                        "prices": {"low": 5400, "mid": 10000, "high": 16000, "market": 10000},
                        "countSellers": 22,
                        "byLanguage": {
                            "spanish": {
                                "prices": {"low": 5400, "mid": 10000, "high": 16000, "market": 10000},
                                "countSellers": 15,
                            },
                            "english": {
                                "prices": {"low": 8000, "mid": 12999, "high": 15000, "market": 12999},
                                "countSellers": 7,
                            },
                        },
                    }
                }
            }
        }
    }
}

HTML = (
    "<!doctype html><html><body>"
    f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(_PAYLOAD)}</script>'
    "</body></html>"
)


@pytest.fixture(autouse=True)
def _cache_limpio(monkeypatch):
    """The module caches by URL: isolate every test from the shared dict."""
    monkeypatch.setattr(pagina, "_CACHE", {})


def test_lee_el_desglose_de_la_pagina(monkeypatch):
    monkeypatch.setattr(pagina, "_descargar", lambda url: HTML)

    filas = pagina.leer_precios_por_idioma(URL)

    assert filas is not None
    assert [f.idioma for f in filas] == ["Español", "Inglés"]
    espanol, ingles = filas
    assert (espanol.mercado, espanol.minimo, espanol.maximo, espanol.vendedores) == (10000, 5400, 16000, 15)
    assert (ingles.mercado, ingles.minimo, ingles.maximo, ingles.vendedores) == (12999, 8000, 15000, 7)


def test_la_lectura_se_cachea_por_url(monkeypatch):
    llamadas = []

    def _descargar(url):
        llamadas.append(url)
        return HTML

    monkeypatch.setattr(pagina, "_descargar", _descargar)

    pagina.leer_precios_por_idioma(URL)
    pagina.leer_precios_por_idioma(URL)

    assert llamadas == [URL]


def test_un_fallo_no_se_cachea_para_poder_reintentar(monkeypatch):
    llamadas = []

    def _descargar(url):
        llamadas.append(url)
        raise requests.ConnectionError("boom")

    monkeypatch.setattr(pagina, "_descargar", _descargar)

    assert pagina.leer_precios_por_idioma(URL) is None
    assert pagina.leer_precios_por_idioma(URL) is None
    assert len(llamadas) == 2


def test_sin_url_no_descarga_nada(monkeypatch):
    def _descargar(url):  # pragma: no cover - must never run
        raise AssertionError("no debe descargar sin url")

    monkeypatch.setattr(pagina, "_descargar", _descargar)

    assert pagina.leer_precios_por_idioma("") is None


@pytest.mark.parametrize(
    "html",
    [
        "<html><body>sin payload</body></html>",
        '<script id="__NEXT_DATA__">{esto no es json</script>',
        '<script id="__NEXT_DATA__">{"props":{"pageProps":{}}}</script>',
        '<script id="__NEXT_DATA__">[]</script>',
    ],
    ids=["sin-next-data", "json-rotro", "sin-byLanguage", "lista"],
)
def test_payload_inesperado_degrada_a_none(monkeypatch, html):
    monkeypatch.setattr(pagina, "_descargar", lambda url: html)

    assert pagina.leer_precios_por_idioma(URL) is None


def test_un_error_de_red_no_lanza(monkeypatch):
    def _descargar(url):
        raise requests.Timeout("muy lenta")

    monkeypatch.setattr(pagina, "_descargar", _descargar)

    assert pagina.leer_precios_por_idioma(URL) is None


def test_idioma_desconocido_se_etiqueta_en_vez_de_fallar(monkeypatch):
    payload = {
        "props": {
            "pageProps": {
                "catalog": {
                    "markets": {
                        "tcgmatch": {
                            "byLanguage": {
                                "korean": {
                                    "prices": {"market": 5000, "low": 4000, "high": 6000},
                                    "countSellers": 1,
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    html = f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'
    monkeypatch.setattr(pagina, "_descargar", lambda url: html)

    filas = pagina.leer_precios_por_idioma(URL)

    assert filas[0].idioma == "Korean"


def test_valores_no_numericos_no_rompen(monkeypatch):
    payload = {"byLanguage": {"spanish": {"prices": {"market": "n/d"}, "countSellers": None}}}
    html = f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'
    monkeypatch.setattr(pagina, "_descargar", lambda url: html)

    fila = pagina.leer_precios_por_idioma(URL)[0]

    assert fila.mercado is None
    assert fila.vendedores == 0
