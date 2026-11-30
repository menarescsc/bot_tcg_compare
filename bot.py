import os
import re
import json
import base64
import asyncio
import threading
import time
import requests
from io import BytesIO
from PIL import Image
from flask import Flask
from openai import OpenAI
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("NARAROUTER_API_KEY")
OPENROUTER_BASE_URL = os.environ.get("OPENROUTER_BASE_URL") or os.environ.get("NARAROUTER_BASE_URL") or "https://openrouter.ai/api/v1"
PORT = int(os.environ.get("PORT", 10000))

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
    return "Bot TCG activo (OpenRouter + TCGdex)", 200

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
    app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO, manejar_mensaje))
    print("Agente TCG (OpenRouter + TCGdex) iniciado correctamente...")
    app.run_polling()

if __name__ == "__main__":
    main()
