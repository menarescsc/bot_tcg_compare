import os
import re
import json
import base64
import asyncio
import threading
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
OPENROUTER_VISION_MODEL = os.environ.get("OPENROUTER_VISION_MODEL") or os.environ.get("NARAROUTER_VISION_MODEL") or "google/gemma-4-26b-a4b-it:free"
OPENROUTER_TEXT_MODEL = os.environ.get("OPENROUTER_TEXT_MODEL") or os.environ.get("NARAROUTER_TEXT_MODEL") or OPENROUTER_VISION_MODEL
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
    return "Bot TCG activo (OpenRouter)", 200

def iniciar_servidor_web():
    app_web.run(host="0.0.0.0", port=PORT)

def obtener_dolar_clp():
    try:
        r = requests.get("https://mindicador.cl/api/dolar", timeout=5)
        if r.status_code == 200 and r.text.strip():
            return float(r.json()["serie"][0]["valor"])
    except Exception:
        pass
    return 950.0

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
        modelos_candidatos = list(dict.fromkeys([
            OPENROUTER_VISION_MODEL,
            "qwen/qwen3-vl-32b-instruct:free",
            "mistralai/mistral-small-3.1-24b-instruct:free",
            "openrouter/free"
        ]))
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
        modelos_candidatos = list(dict.fromkeys([
            OPENROUTER_TEXT_MODEL,
            "meta-llama/llama-3.3-70b-instruct:free",
            "mistralai/mistral-small-3.1-24b-instruct:free",
            "openrouter/free"
        ]))
        messages = [
            {"role": "system", "content": "Devuelve únicamente un objeto JSON válido sin bloques markdown ni explicaciones."},
            {"role": "user", "content": f"{prompt}\nCarta consultada: {contenido}"}
        ]

    ultimo_error = None
    for modelo in modelos_candidatos:
        try:
            response = client.chat.completions.create(
                model=modelo,
                messages=messages,
                temperature=0.1,
                max_tokens=1500
            )
            msg = response.choices[0].message
            texto = (msg.content or "").strip()
            if not texto and hasattr(msg, "reasoning") and msg.reasoning:
                texto = str(msg.reasoning).strip()

            match = re.search(r"\{.*\}", texto, re.DOTALL)
            if match:
                return json.loads(match.group(0))
            ultimo_error = ValueError(f"Respuesta sin JSON ({modelo}): '{texto[:80]}'")
        except Exception as e:
            # Si da 429 (saturado) o 404 (modelo no disponible), salta al siguiente candidato
            ultimo_error = e
            continue

    raise ultimo_error

def consultar_precios(info: dict) -> str:
    juego = info.get("juego", "otro").lower()
    nombre = info.get("nombre", "").strip()
    numero = info.get("numero", "").strip()
    dolar = obtener_dolar_clp()

    if juego == "mtg":
        r = requests.get(f"https://api.scryfall.com/cards/named?fuzzy={requests.utils.quote(nombre)}", timeout=10)
        if r.status_code == 200 and r.text.strip():
            data = r.json()
            p = data.get("prices", {})
            usd = float(p.get("usd") or 0)
            usd_foil = float(p.get("usd_foil") or 0)
            eur = p.get("eur") or "N/A"
            return (
                f"🃏 *{data.get('name')}* ({data.get('set_name')})\n"
                f"🇺🇸 *TCGplayer:*\n"
                f"  • Normal: ${usd:.2f} (~${int(usd * dolar):,} CLP)\n"
                f"  • Foil: ${usd_foil:.2f} (~${int(usd_foil * dolar):,} CLP)\n"
                f"🇪🇺 *Cardmarket:* €{eur}\n"
                f"🔗 [Ver en Scryfall]({data.get('scryfall_uri')})"
            )

    elif juego == "yugioh":
        r = requests.get(f"https://db.ygoprodeck.com/api/v7/cardinfo.php?fname={requests.utils.quote(nombre)}", timeout=10)
        if r.status_code == 200 and r.text.strip():
            carta = r.json()["data"][0]
            p = carta["card_prices"][0]
            tcg = float(p.get("tcgplayer_price") or 0)
            ebay = float(p.get("ebay_price") or 0)
            return (
                f"🐉 *{carta['name']}*\n"
                f"🇺🇸 *TCGplayer:* ${tcg:.2f} (~${int(tcg * dolar):,} CLP)\n"
                f"🛒 *eBay:* ${ebay:.2f} (~${int(ebay * dolar):,} CLP)\n"
                f"🇪🇺 *Cardmarket:* €{p.get('cardmarket_price', 'N/A')}"
            )

    elif juego == "pokemon":
        query = f'name:"{nombre}"'
        if "/" in numero:
            num_limpio = numero.split("/")[0].lstrip("0")
            if num_limpio:
                query += f' number:{num_limpio}'
        url_pkmn = (
            f"https://api.pokemontcg.io/v2/cards?q={requests.utils.quote(query)}"
            f"&pageSize=5&orderBy=-set.releaseDate"
        )
        try:
            r = requests.get(url_pkmn, timeout=15)
            if r.status_code == 200 and r.text.strip():
                data = r.json().get("data", [])
                if data:
                    carta = next((c for c in data if c.get("tcgplayer", {}).get("prices")), data[0])
                    precios = carta.get("tcgplayer", {}).get("prices", {})
                    lineas = [f"⚡ *{carta['name']}* ({carta['set']['name']} - {carta.get('number')}/{carta['set']['printedTotal']})"]
                    for variante, valores in precios.items():
                        market = float(valores.get("market") or 0)
                        low = float(valores.get("low") or 0)
                        if market > 0:
                            lineas.append(f"• *{variante.capitalize()}:* Market ${market:.2f} (~${int(market * dolar):,} CLP) | Low ${low:.2f}")
                    if len(lineas) > 1:
                        lineas.append(f"🔗 [Ver en TCGplayer]({carta.get('tcgplayer', {}).get('url', '')})")
                        return "\n".join(lineas)
        except Exception:
            pass

    busqueda_url = requests.utils.quote(f"{nombre} {numero}".strip())
    return (
        f"🔍 *Carta detectada:* {nombre} ({juego.upper()})\n"
        f"No tengo integración directa de precios para este juego/edición aún, pero puedes ver el precio exacto aquí:\n"
        f"👉 [Buscar en TCGplayer](https://www.tcgplayer.com/search/all/product?q={busqueda_url})"
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 ¡Listo para tradear! Envíame el **nombre de una carta** o una **foto** y te daré los precios de mercado convertidos a CLP.",
        parse_mode="Markdown"
    )

async def manejar_mensaje(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_espera = await update.message.reply_text("⏳ Analizando carta con OpenRouter y consultando mercado...")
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
    except Exception as e:
        await msg_espera.edit_text(f"❌ Error procesando la carta:\n{str(e)}", parse_mode="Markdown")

def main():
    threading.Thread(target=iniciar_servidor_web, daemon=True).start()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO, manejar_mensaje))
    print("Agente TCG (OpenRouter con Fallback) iniciado correctamente...")
    app.run_polling()

if __name__ == "__main__":
    main()
