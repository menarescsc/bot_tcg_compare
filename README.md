# 🃏 Bot TCG Compare (Telegram)

Bot de Telegram escrito en Python que identifica cartas coleccionables (TCG) mediante **texto o fotografía** usando visión artificial y consulta precios de mercado en tiempo real convertidos a **CLP (Pesos Chilenos)**.

## ✨ Características

- **Identificación Multimodal (Texto y Foto):** Reconoce el juego, nombre exacto y número de colección de la carta mediante **OpenRouter** con rotación automática (*fallback*) entre modelos gratuitos multimodales (`Gemma 4`, `Qwen3-VL`, `Llama 3.3`).
- **Reconocimiento de Variantes (DTO estructurado):** Antes de cotizar, el modelo devuelve un JSON validado (`reconocimiento.py`) con **idioma** (ES/EN/JP/Otro, leído del texto de la carta), **código de set** (`SSP 057`, `SVP 085`, `MEW 151/165`), **edición/origen** (Estándar, Promo, Build & Battle con sello, League/Tin/Colección, Play! Pokémon Prize Pack), **acabado/rareza** (Non-Holo, Reverse, Holo, ex/V, Full Art, IR, SIR, Hyper Rare, Master Ball/Poké Ball) y **detalles notables** (sellos, bordes, números de copyright).
- **Precios en Tiempo Real:**
  - **TCGmatch (fuente primaria):** Integración con la **API de TCGmatch** (`api.tcgmatch.cl`) para el *precio de hoy* en **CLP** directamente del mercado chileno (precio mercado, mínimo, máximo y publicaciones activas). La búsqueda corre en **dos pasos**: primero `q={nombre} {codigo_set}` y, si no hay resultado exacto, `q={nombre}` filtrando localmente por el campo `code`. Si TCGmatch devuelve **varias fichas para el mismo código**, el bot las muestra todas (name, set, code y enlace) y **elige según la edición detectada**: la carta estándar de la expansión frente al producto de *Miscellaneous Cards & Products* (prerelease, league, tin) son fichas distintas del mismo número con precios hasta 44x mayores, y el precio declarará siempre de qué edición sale. Además, al cierre lee la **tabla de precio por idioma** de la página pública del producto (Español/Inglés/Japonés, con vendedores) y marca el idioma detectado — un GET sin créditos de la API, que si falla simplemente omite el desglose. Si TCGmatch no tiene publicaciones, falla o se quedó sin créditos, el bot **cae automáticamente** a las fuentes siguientes.
  - **Pokémon TCG:** Integración con **TCGdex API** (precios *Market/Low* en TCGplayer USD y *Trend* en Cardmarket EUR).
  - **Magic: The Gathering (MTG):** Integración con **Scryfall API** (precios Normal, Foil y Cardmarket).
  - **Yu-Gi-Oh!:** Integración con **YGOPRODeck API** (precios TCGplayer, eBay y Cardmarket).
  - **Otros TCG (One Piece, Lorcana, etc.):** Enlace directo de búsqueda en TCGplayer.
- **Conversión Automática a CLP:** Obtiene el valor diario del dólar observado en Chile mediante `mindicador.cl` (con respaldo automático a `$950 CLP`). Los precios de TCGmatch ya vienen en CLP y no requieren conversión.
- **Disponibilidad 24/7:** Incluye un servidor web ligero en **Flask** (`/` -> `200 OK`) para monitoreo continuo en **Render** mediante **UptimeRobot**.

### 📡 Comandos

| Comando | Descripción |
| :--- | :--- |
| `/start` | Mensaje de bienvenida y modo de uso. |
| `/tcg_usage` | Consumo del mes en TCGmatch (plan, créditos usados/disponibles, período). **0 créditos.** Requiere tu id en `TCGMATCH_ADMIN_USER_IDS`. |

> **Créditos TCGmatch:** el plan *Gratis* incluye 1.000 créditos/mes. Una consulta completa cuesta ~4-5 (1-2 búsquedas — la segunda solo si la primera no encuentra el código detectado — + 1 catálogo cacheado 6h + 3 de precio), y `/tcg_usage` cuesta 0. Al agotarse, la API responde `429 quota_exceeded` y el bot sigue funcionando con las demás fuentes.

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
| `TCGMATCH_API_KEY` | Llave de la [API de TCGmatch](https://developers.tcgmatch.cl/cuenta). Sin ella, TCGmatch queda desactivado *(opcional)* | `tcgm_live_...` |
| `TCGMATCH_ADMIN_USER_IDS` | Ids de Telegram autorizados para `/tcg_usage`, separados por coma *(opcional)* | `11111111,22222222` |
| `PORT` | Puerto HTTP para el health check de Flask *(opcional)* | `10000` |

> 🔐 **Regla de seguridad de TCGmatch:** la llave viaja **exclusivamente** en el header
> `Authorization: Bearer`. Si llega en una URL (query o ruta), la plataforma la **revoca en el
> acto**. Por eso el cliente (`tcgmatch.py`) nunca la mete en `params` y aborta si detecta una
> llave o un parámetro tipo `api_key`/`token` en el destino. La llave vive solo en el entorno:
> `.env` está en `.gitignore` y `.env.example` es la plantilla (nunca lleve la llave real).

## 🚀 Ejecución Local

1. Clonar el repositorio: `git clone https://github.com/menarescsc/bot_tcg_compare.git` e ingresar con `cd bot_tcg_compare`.
2. Instalar dependencias: `pip install -r requirements.txt`.
3. Copiar la plantilla: `copy .env.example .env` y completar tus llaves.
4. Iniciar el bot con `python bot.py`.

## 🧪 Pruebas

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
```

Las pruebas son herméticas: mockean todas las respuestas de TCGmatch y **nunca** tocan la API real ni consumen créditos.

## 📁 Estructura

| Archivo | Qué contiene |
| :--- | :--- |
| `bot.py` | Flujo del bot: identificación, fuentes de precios y comandos. |
| `tcgmatch.py` | Cliente TCGmatch tipado: autenticación por header, reintentos, timeouts y errores tipados. |
| `tcgmatch_pagina.py` | Lee la tabla de precio por idioma del `__NEXT_DATA__` de la página pública del producto (0 créditos, degrada a `None`). |
| `reconocimiento.py` | DTO de la carta detectada: prompt, normalización de idioma, edición y acabado/rareza. |
| `tests/` | Pruebas unitarias del cliente, del DTO y de la integración con el bot. |