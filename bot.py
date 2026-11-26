import os
import json
import threading
import requests
from io import BytesIO
from PIL import Image
from flask import Flask
from google import genai
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# Variables de entorno
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
PORT = int(os.environ.get("PORT", 10000))

client = genai.Client(api_key=GEMINI_API_KEY)
app_web = Flask(__name__)

# Endpoint para mantener el servicio activo con UptimeRobot
@app_web.route("/")
def health_check():
    return "Bot TCG activo", 200

def iniciar_servidor_web():
    app_web.run(host="0.0.0.0", port=PORT)

def obtener_dolar_clp():
    try:
        r = requests.get("https://mindicador.cl/api/dolar", timeout=5).json()
        return float(r["serie"][0]["valor"])
    except Exception:
        return 950.0  # Valor de respaldo si falla la API

def identificar_carta(contenido, es_imagen=False):
    prompt = """
    Eres un experto en juegos de cartas coleccionables (TCG). Identifica la carta.
    Responde ÚNICAMENTE con un objeto JSON válido (sin bloques markdown) con estas claves:
    {
      "juego": "mtg" | "pokemon" | "yugioh" | "onepiece" | "lorcana" | "otro",
      "nombre": "nombre exacto de la carta en inglés",
      "numero": "código o número de colección si aparece (ej. 199/165 o LOB-001), sino vacío"
    }
    """
    if es_imagen:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[contenido, prompt]
        )
    else:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=f"{prompt}\nConsulta del usuario: {contenido}"
        )
    
    texto = response.text.replace("```json", "").replace("```", "").strip()
    return json.loads(texto)

def consultar_precios(info: dict) -> str:
    juego = info.get("juego", "otro").lower()
    nombre = info.get("nombre", "")
    numero = info.get("numero", "")
    dolar = obtener_dolar_clp()

    if juego == "mtg":
        r = requests.get(f"https://api.scryfall.com/cards/named?fuzzy={nombre}", timeout=8)
        if r.status_code == 200:
            data = r.json()
            p = data.get("prices", {})
            usd = float(p.get("usd") or 0)
            usd_foil = float(p.get("usd_foil") or 0)
            eur = p.get("eur") or "N/A"
            return (
                f"🃏 *{data.get('name')}* ({data.get('set_name')})\n"
                f"🇺🇸 *TCGplayer:*\n"
                f"  • Normal: `${usd:.2f}` (~`${int(usd * dolar):,}` CLP)\n"
                f"  • Foil: `${usd_foil:.2f}` (~`${int(usd_foil * dolar):,}` CLP)\n"
                f"🇪🇺 *Cardmarket:* `€{eur}`\n"
                f"🔗 [Ver en Scryfall]({data.get('scryfall_uri')})"
            )

    elif juego == "yugioh":
        r = requests.get(f"https://db.ygoprodeck.com/api/v7/cardinfo.php?fname={nombre}", timeout=8)
        if r.status_code == 200:
            carta = r.json()["data"][0]
            p = carta["card_prices"][0]
            tcg = float(p.get("tcgplayer_price") or 0)
            ebay = float(p.get("ebay_price") or 0)
            return (
                f"🐉 *{carta['name']}*\n"
                f"🇺🇸 *TCGplayer:* `${tcg:.2f}` (~`${int(tcg * dolar):,}` CLP)\n"
                f"🛒 *eBay:* `${ebay:.2f}` (~`${int(ebay * dolar):,}` CLP)\n"
                f"🇪🇺 *Cardmarket:* `€{p.get('cardmarket_price', 'N/A')}`"
            )

    elif juego == "pokemon":
        query = f'name:"{nombre}"'
        if "/" in numero:
            num_limpio = numero.split("/")[0].lstrip("0")
            query += f' number:{num_limpio}'
        r = requests.get(f"https://api.pokemontcg.io/v2/cards?q={query}", timeout=10)
        data = r.json().get("data", [])
        if data:
            carta = data[0]
            precios = carta.get("tcgplayer", {}).get("prices", {})
            lineas = [f"⚡ *{carta['name']}* ({carta['set']['name']} - {carta.get('number')}/{carta['set']['printedTotal']})"]
            for variante, valores in precios.items():
                market = float(valores.get("market") or 0)
                low = float(valores.get("low") or 0)
                if market > 0:
                    lineas.append(f"• *{variante.capitalize()}:* Market `${market:.2f}` (~`${int(market * dolar):,}` CLP) | Low `${low:.2f}`")
            if len(lineas) > 1:
                lineas.append(f"🔗 [Ver en TCGplayer]({carta.get('tcgplayer', {}).get('url', '')})")
                return "\n".join(lineas)

    # Respaldo para otros juegos (One Piece, Lorcana, etc.) o cartas no halladas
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
        await msg_espera.edit_text(f"❌ No pude procesar la carta. Intenta con una foto más clara o escribe el nombre en inglés.\nDetalle: `{str(e)}`", parse_mode="Markdown")

def main():
    # Inicia el servidor web en un hilo separado para Render
    threading.Thread(target=iniciar_servidor_web, daemon=True).start()
    
    # Inicia el bot de Telegram
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO, manejar_mensaje))
    print("Agente TCG iniciado correctamente...")
    app.run_polling()

if __name__ == "__main__":
    main()