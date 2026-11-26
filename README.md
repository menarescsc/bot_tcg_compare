# 🃏 Bot TCG Compare (Telegram)

Bot de Telegram escrito en Python que identifica cartas coleccionables (TCG) mediante **texto o fotografía** usando visión artificial y consulta precios de mercado en tiempo real convertidos a **CLP (Pesos Chilenos)**.

## ✨ Características

- **Identificación Multimodal (Texto y Foto):** Reconoce el juego, nombre exacto y número de colección de la carta mediante **OpenRouter** con rotación automática (*fallback*) entre modelos gratuitos multimodales (`Gemma 4`, `Qwen3-VL`, `Llama 3.3`).
- **Precios en Tiempo Real:**
  - **Pokémon TCG:** Integración con **TCGdex API** (precios *Market/Low* en TCGplayer USD y *Trend* en Cardmarket EUR).
  - **Magic: The Gathering (MTG):** Integración con **Scryfall API** (precios Normal, Foil y Cardmarket).
  - **Yu-Gi-Oh!:** Integración con **YGOPRODeck API** (precios TCGplayer, eBay y Cardmarket).
  - **Otros TCG (One Piece, Lorcana, etc.):** Enlace directo de búsqueda en TCGplayer.
- **Conversión Automática a CLP:** Obtiene el valor diario del dólar observado en Chile mediante `mindicador.cl` (con respaldo automático a `$950 CLP`).
- **Disponibilidad 24/7:** Incluye un servidor web ligero en **Flask** (`/` -> `200 OK`) para monitoreo continuo en **Render** mediante **UptimeRobot**.

## 🛠️ Stack Tecnológico

- **Lenguaje:** Python 3.14+
- **Bot Framework:** `python-telegram-bot` (v22+)
- **IA / Visión:** SDK de `openai` apuntando a **OpenRouter** (`https://openrouter.ai/api/v1`)
- **Procesamiento de Imágenes:** `Pillow`
- **Health Check HTTP:** `Flask`

## ⚙️ Variables de Entorno

Para ejecutar el bot localmente o desplegarlo en Render, configura las siguientes variables:

| Variable | Descripción | Ejemplo |
| :--- | :--- | :--- |
| `TELEGRAM_TOKEN` | Token generado por `@BotFather` en Telegram | `123456789:ABCdef...` |
| `OPENROUTER_API_KEY` | Clave de API gratuita de [OpenRouter](https://openrouter.ai) | `sk-or-v1-...` |
| `OPENROUTER_BASE_URL` | Endpoint compatible con OpenAI *(opcional)* | `https://openrouter.ai/api/v1` |
| `PORT` | Puerto HTTP para el health check de Flask *(opcional)* | `10000` |

## 🚀 Ejecución Local

1. Clonar el repositorio: `git clone https://github.com/menarescsc/bot_tcg_compare.git` e ingresar con `cd bot_tcg_compare`.
2. Instalar dependencias: `pip install -r requirements.txt`.
3. Definir las variables de entorno e iniciar el bot con `python bot.py`.