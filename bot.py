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
        # Tupla: (modelo, desactivar_reasoning)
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
            ultimo_error = ValueError(f"Sin JSON en {modelo}: '{texto[:60]}'")
        except Exception as e:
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
        try:
            r = requests.get(
                f"https://api.tcgdex.net/v2/en/cards?name={requests.utils.quote(nombre)}",
                timeout=10
            )
            if r.status_code == 200 and r.text.strip():
                lista = r.json()
                if isinstance(lista, list) and lista:
                    num_buscado = numero.split("/")[0].lstrip("0") if "/" in numero else numero.lstrip("0")
                    candidatos = [c for c in lista if num_buscado and str(c.get("localId", "")).lstrip("0") == num_buscado]
                    seleccion = candidatos[0] if candidatos else lista[-1]

                    det = requests.get(f"https://api.tcgdex.net/v2/en/cards/{seleccion['id']}", timeout=10)
                    if det.status_code == 200 and det.text.strip():
                        carta = det.json()
                        pricing = carta.get("pricing", {})
                        tcg = pricing.get("tcgplayer", {})
                        cm = pricing.get("cardmarket", {})

                        lineas = [f"⚡ *{carta.get('name')}* ({carta.get('set', {}).get('name', 'Set')} - {carta.get('localId')})"]
                        for variante, vals in tcg.items():
                            if isinstance(vals, dict):
                                market = float(vals.get("marketPrice") or vals.get("midPrice") or 0)
                                low = float(vals.get("lowPrice") or 0)
                                if market > 0:
                                    lineas.append(
                                        f"🇺🇸 *TCGplayer ({variante}):* Market ${market:.2f} (~${int(market * dolar):,} CLP) | Low ${low:.2f}"
                                    )
                        if isinstance(cm, dict) and cm.get("trend"):
                            trend_eur = float(cm.get("trend") or 0)
                            if trend_eur > 0:
                                lineas.append(f"🇪🇺 *Cardmarket Trend:* €{trend_eur:.2f}")

                        if len(lineas) > 1:
                            busqueda_url = requests.utils.quote(f"{carta.get('name')} {carta.get('localId')}".strip())
                            lineas.append(f"🔗 [Ver en TCGplayer](https://www.tcgplayer.com/search/all/product?q={busqueda_url})")
                            return "\n".join(lineas)
        except Exception:
            pass

    busqueda_url = requests.utils.quote(f"{nombre} {numero}".strip())
    return (
        f"🔍 *Carta detectada:* {nombre} ({juego.upper()})\n"
        f"No encontré precios listados para esta edición exacta, pero puedes verlos aquí:\n"
        f"👉 [Buscar en TCGplayer](https://www.tcgplayer.com/search/all/product?q={busqueda_url})"
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 ¡Listo para tradear! Envíame el **nombre de una carta** o una **foto** y te daré los precios de mercado convertidos a CLP.",
        parse_mode="Markdown"
    )

async def manejar_mensaje(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_espera = await update.message.reply_text("⏳ Analizando carta y consultando mercado...")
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
    print("Agente TCG (OpenRouter + TCGdex) iniciado correctamente...")
    app.run_polling()

if __name__ == "__main__":
    main()
