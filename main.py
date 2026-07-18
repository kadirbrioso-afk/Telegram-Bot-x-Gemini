"""
Bot de Telegram conectado a Gemini (Google AI)
Desplegado en Render con WEBHOOKS + persistencia de historial en PostgreSQL.
"""

import os
import json
import logging
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    filters,
)
import google.generativeai as genai
import psycopg2
from psycopg2.extras import Json

# -----------------------------------------------------------------------
# 1. LOGGING
# -----------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# 2. VARIABLES DE ENTORNO
# -----------------------------------------------------------------------
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

# URL de conexión a Postgres. Render/Neon la generan automáticamente
# al crear la base de datos. Formato: postgresql://user:pass@host/dbname
DATABASE_URL = os.environ["DATABASE_URL"]

# --- Detección de plataforma de hosting ---
# Render define RENDER_EXTERNAL_HOSTNAME automáticamente.
# Koyeb define KOYEB_PUBLIC_DOMAIN automáticamente.
# Si ninguna está presente, asumimos que corre localmente (modo polling).
PUBLIC_HOSTNAME = os.environ.get("RENDER_EXTERNAL_HOSTNAME") or os.environ.get(
    "KOYEB_PUBLIC_DOMAIN"
)

# Ambas plataformas exponen el puerto correcto en la variable PORT.
PORT = int(os.environ.get("PORT", 8080))

# Número máximo de mensajes (entradas de historial) que guardamos por usuario.
# Cada mensaje del usuario y cada respuesta del bot cuentan como 1 entrada,
# así que 20 equivale aproximadamente a los últimos 10 intercambios.
MAX_HISTORY = 20

# -----------------------------------------------------------------------
# 3. CONFIGURAR GEMINI
# -----------------------------------------------------------------------
genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-2.0-flash")

# -----------------------------------------------------------------------
# 4. BASE DE DATOS: conexión y funciones de persistencia
#    Guardamos el historial de cada chat como JSON en una tabla simple.
# -----------------------------------------------------------------------

def get_connection():
    """Abre una nueva conexión a Postgres. Se abre/cierra por operación
    para evitar problemas de conexiones colgadas en el plan free."""
    return psycopg2.connect(DATABASE_URL, sslmode="require")

def init_db():
    """Crea la tabla de historial si no existe. Se llama una vez al arrancar."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS chat_history (
                    chat_id BIGINT PRIMARY KEY,
                    history JSONB NOT NULL DEFAULT '[]'::jsonb,
                    updated_at TIMESTAMP DEFAULT NOW()
                );
            """)
        conn.commit()
    logger.info("Base de datos lista (tabla chat_history verificada).")

def load_history(chat_id: int):
    """Devuelve el historial guardado de un chat, o [] si no existe."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT history FROM chat_history WHERE chat_id = %s;",
                (chat_id,),
            )
            row = cur.fetchone()
            return row[0] if row else []

def save_history(chat_id: int, history: list):
    """Inserta o actualiza (upsert) el historial de un chat."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO chat_history (chat_id, history, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (chat_id)
                DO UPDATE SET history = EXCLUDED.history, updated_at = NOW();
                """,
                (chat_id, Json(history)),
            )
        conn.commit()

def delete_history(chat_id: int):
    """Borra el historial de un chat (usado en /reset)."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM chat_history WHERE chat_id = %s;", (chat_id,))
        conn.commit()

# -----------------------------------------------------------------------
# 5. CONVERSIÓN entre el formato de historial de Gemini y JSON plano
#    Gemini guarda el historial como objetos Content(role, parts).
#    Para guardarlo en la BD lo convertimos a listas/diccionarios simples.
# -----------------------------------------------------------------------

def gemini_history_to_json(chat_session):
    """Convierte chat_session.history (objetos Gemini) a JSON serializable."""
    serializable = []
    for content in chat_session.history:
        serializable.append({
            "role": content.role,
            "parts": [part.text for part in content.parts],
        })
    return serializable

def trim_history(history: list, max_items: int = MAX_HISTORY):
    """Recorta el historial dejando solo las últimas 'max_items' entradas.
    Se queda con los mensajes más recientes y descarta los más antiguos."""
    if len(history) > max_items:
        return history[-max_items:]
    return history

def json_to_gemini_history(data: list):
    """Convierte el JSON guardado de vuelta al formato que espera
    model.start_chat(history=...)."""
    return [
        {"role": item["role"], "parts": item["parts"]}
        for item in data
    ]

# -----------------------------------------------------------------------
# 6. HANDLERS DE TELEGRAM
# -----------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "¡Hola! Soy un bot conectado a Gemini 🤖\n"
        "Recuerdo nuestra conversación aunque el bot se reinicie.\n"
        "Usa /reset para borrar el historial guardado."
    )

async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    delete_history(chat_id)
    await update.message.reply_text("Historial borrado de la base de datos 🧹")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user_text = update.message.text

    try:
        # 1. Cargamos el historial guardado desde Postgres
        saved_history = trim_history(load_history(chat_id))
        gemini_history = json_to_gemini_history(saved_history)

        # 2. Creamos una sesión de chat de Gemini con ese historial
        chat_session = model.start_chat(history=gemini_history)

        # 3. Mostramos "escribiendo..." y enviamos el mensaje
        await context.bot.send_chat_action(chat_id=chat_id, action="typing")
        response = chat_session.send_message(user_text)
        reply_text = response.text

        # 4. Guardamos el historial actualizado (incluye este intercambio),
        #    recortado a un máximo de MAX_HISTORY entradas.
        updated_history = gemini_history_to_json(chat_session)
        updated_history = trim_history(updated_history)
        save_history(chat_id, updated_history)

    except Exception as e:
        logger.error(f"Error al procesar el mensaje: {e}")
        reply_text = "⚠️ Ocurrió un error al procesar tu mensaje. Intenta de nuevo."

    await update.message.reply_text(reply_text)

# -----------------------------------------------------------------------
# 7. FUNCIÓN PRINCIPAL
# -----------------------------------------------------------------------

def main():
    # Inicializamos la tabla de la base de datos antes de arrancar el bot
    init_db()

    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    if PUBLIC_HOSTNAME:
        # PUBLIC_HOSTNAME ya trae el dominio correcto sin importar si
        # el bot corre en Render o en Koyeb (ver detección más arriba).
        webhook_url = f"https://{PUBLIC_HOSTNAME}/{TELEGRAM_TOKEN}"
        logger.info(f"Iniciando en modo webhook: {webhook_url}")
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=TELEGRAM_TOKEN,
            webhook_url=webhook_url,
        )
    else:
        logger.info("Iniciando en modo polling (local)")
        app.run_polling()

if __name__ == "__main__":
    main()
