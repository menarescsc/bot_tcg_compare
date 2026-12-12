import os
import re
import json
import base64
import asyncio
import threading
import time
import unicodedata
import requests
from io import BytesIO
from typing import Optional
from PIL import Image
from flask import Flask
from openai import OpenAI
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

from dotenv import load_dotenv

from tcgmatch import CardPrice, CardSummary, TCGMatchClient, TCGMatchError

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


def _tcgmatch_mejor_carta(carts, nombre: str, numero: str) -> Optional[CardSummary]:
    """Elige la carta más probable de un resultado de búsqueda. Vacío si no hay candidato."""
    lista = list(carts)
    if not lista:
        return None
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
    return (solo_cartas or pool)[0]


def _clp(valor) -> str:
    return f"${int(round(valor)):,}".replace(",", ".")


def _md(texto) -> str:
    """Escapa los caracteres reservados de Markdown legacy de Telegram."""
    if not texto:
        return ""
    return re.sub(r"([_*`\[\]\\])", r"\\\1", str(texto))


def _tcgmatch_bloque(carta: CardSummary, precio: CardPrice) -> str:
    lineas = [f"🇨🇱 *{_md(carta.name)}*"]
    if carta.set:
        codigo = f" {_md(carta.code)}" if carta.code else ""
        lineas.append(f"📦 _Set:_ {_md(carta.set.name)}{codigo}")
    if carta.rarity:
        lineas.append(f"🏷️ _Rareza:_ {_md(carta.rarity)}")
    lineas.append("")
    lineas.append("💰 *Precio de hoy en TCGmatch (CLP):*")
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
    if carta.url:
        lineas.extend(["", f"🔗 [Ver carta en TCGmatch]({carta.url})"])
    return "\n".join(lineas)


def _tcgmatch_precio(juego: str, nombre: str, numero: str) -> Optional[str]:
    """Precio TCGmatch en CLP. Devuelve None cuando hay que usar las otras fuentes."""
    if not TCGMATCH_CLIENT.is_configured or not nombre:
        return None
    try:
        game_id = _tcgmatch_juego_id(juego)
        if not game_id:
            return None
        resultado = TCGMATCH_CLIENT.search_cards(nombre, game=game_id, limit=20)
        carta = _tcgmatch_mejor_carta(resultado.cards, nombre, numero)
        if carta is None:
            return None  # 1 crédito gastado en buscar; sin candidato no se paga el precio
        precio = TCGMATCH_CLIENT.get_card_price(carta.id)
        if precio.market is None and precio.low is None and precio.high is None:
            return None  # nadie publica en TCGmatch: siguen las otras fuentes
        return _tcgmatch_bloque(carta, precio)
    except (TCGMatchError, ValueError) as exc:
        # Nunca corta la consulta: fallback a Scryfall / TCGdex / YGOPRODeck.
        print(f"[tcgmatch] fallback a otras fuentes: {exc}")
        return None


def identificar_carta(contenido, es_imagen=False):
    prompt = (
        "Eres un experto en juegos de cartas coleccionables (TCG). Identifica la carta.\n"
        "Responde SOLO con un JSON válido, sin texto adicional ni markdown, con estas claves exactas:\n"
        '{"juego": "mtg|pokemon|yugioh|onepiece|lorcana|otro", "nombre": "nombre exacto en inglés", "numero": "código/número de colección o vacío"}'
    )
    
    if es_imagen:
        buffer = BytesIO()
        contenido.convert("RGB").save(buffer, format="JPEG", quality=85)
        img_b64 = base64.b64encode(buffer.getvalue()).decode("utf-8")
        modelos_candidatos = [
            ("google/gemma-4-26b-a4b-it:free", True),
            ("google/gemma-4-31b-it:free", True),
            ("qwen/qwen3-vl-32b-instruct:free", False),
            ("openrouter/free", False)
        ]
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
        modelos_candidatos = [
            ("meta-llama/llama-3.3-70b-instruct:free", False),
            ("mistralai/mistral-small-3.1-24b-instruct:free", False),
            ("google/gemma-4-26b-a4b-it:free", True),
            ("qwen/qwen3-32b:free", False),
            ("openrouter/free", False)
        ]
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

            match = re.search(r"\{.*\}", texto, re.DOTALL)
            if match:
                return json.loads(match.group(0))
            ultimo_error = ValueError("No se pudo interpretar el formato de la carta.")
        except Exception as e:
            ultimo_error = e
            continue

    raise ultimo_error

def consultar_precios(info: dict) -> str:
    juego = info.get("juego", "otro").lower()
    nombre = info.get("nombre", "").strip()
    numero = info.get("numero", "").strip()

    bloque_tcgmatch = _tcgmatch_precio(juego, nombre, numero)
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
    except Exception:
        mensaje_error = (
            "⚠️ *No pude identificar la carta en este intento.*\n\n"
            "💡 *Consejos para lograrlo:*\n"
            "• Si enviaste una foto, asegúrate de que tenga buena luz, sin reflejos sobre el nombre o el número inferior.\n"
            "• Si escribiste el nombre, prueba agregando el código de colección _(ej: Pikachu 58/102)_."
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
