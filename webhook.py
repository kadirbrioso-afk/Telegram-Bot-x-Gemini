"""
Bot de Telegram + Gemini como función serverless para Vercel.

DIFERENCIA CLAVE respecto a la versión de Render/Koyeb:
- Ahí el proceso corría 24/7 con python-telegram-bot manejando su propio
  servidor (run_webhook), escuchando indefinidamente.
- Aquí NO hay proceso persistente. Vercel ejecuta esta función una sola vez
  por cada mensaje que llega, y la apaga al terminar. Por eso usamos Flask
  (WSGI) en vez de la librería completa de python-telegram-bot, y llamamos
  a la API de Telegram directamente por HTTP (más simple y sin necesidad
  de manejar un event loop asíncrono, que complica las funciones serverless).
"""

import os
import logging
import requests
from flask import Flask, request, jsonify
import google.generativeai as genai
import psycopg2
from psycopg2.extras import Json

# -----------------------------------------------------------------------
# 1. LOGGING (Vercel captura esto automáticamente en su panel de Logs)
# -----------------------------------------------------------------------
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# 2. VARIABLES DE ENTORNO
#    Se configuran en Vercel: Project Settings -> Environment Variables
# -----------------------------------------------------------------------
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
DATABASE_URL = os.environ["DATABASE_URL"]

TELEGRAM_API_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
MAX_HISTORY = 20  # Igual que en la versión de Render/Koyeb

# -----------------------------------------------------------------------
# 3. CONFIGURAR GEMINI
# -----------------------------------------------------------------------
genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-2.0-flash")

# -----------------------------------------------------------------------
# 4. BASE DE DATOS (idéntico a la versión anterior)
# -----------------------------------------------------------------------

def get_connection():
    return psycopg2.connect(DATABASE_URL, sslmode="require")

def init_db():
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

def load_history(chat_id: int):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT history FROM chat_history WHERE chat_id = %s;",
                (chat_id,),
            )
            row = cur.fetchone()
            return row[0] if row else []

def save_history(chat_id: int, history: list):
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
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM chat_history WHERE chat_id = %s;", (chat_id,))
        conn.commit()

def trim_history(history: list, max_items: int = MAX_HISTORY):
    return history[-max_items:] if len(history) > max_items else history

# -----------------------------------------------------------------------
# 5. CONVERSIÓN de formato Gemini <-> JSON (igual que antes)
# -----------------------------------------------------------------------

def gemini_history_to_json(chat_session):
    return [
        {"role": c.role, "parts": [p.text for p in c.parts]}
        for c in chat_session.history
    ]

def json_to_gemini_history(data: list):
    return [{"role": item["role"], "parts": item["parts"]} for item in data]

# -----------------------------------------------------------------------
# 6. ENVÍO DE MENSAJES A TELEGRAM
#    En vez de usar la librería python-telegram-bot (async), llamamos
#    directamente al endpoint HTTP sendMessage de la API de Telegram.
# -----------------------------------------------------------------------

def send_telegram_message(chat_id: int, text: str):
    try:
        resp = requests.post(
            f"{TELEGRAM_API_URL}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=8,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f"Error enviando mensaje a Telegram: {e}")

# -----------------------------------------------------------------------
# 7. APP DE FLASK
#    Vercel detecta la variable `app` y la sirve como función serverless.
#    Esta ruta debe coincidir con la URL que le des a setWebhook en Telegram.
# -----------------------------------------------------------------------
app = Flask(__name__)

@app.route("/api/webhook", methods=["POST"])
def webhook():
    update = request.get_json(silent=True) or {}
    message = update.get("message")

    # Ignoramos actualizaciones que no sean mensajes de texto
    # (ediciones, stickers, etc.) para mantenerlo simple.
    if not message or "text" not in message:
        return jsonify({"ok": True})

    chat_id = message["chat"]["id"]
    user_text = message["text"]

    # --- Comandos ---
    if user_text == "/start":
        send_telegram_message(
            chat_id,
            "¡Hola! Soy un bot conectado a Gemini 🤖\n"
            "Recuerdo nuestra conversación (hasta los últimos 20 mensajes).\n"
            "Usa /reset para borrar el historial.",
        )
        return jsonify({"ok": True})

    if user_text == "/reset":
        delete_history(chat_id)
        send_telegram_message(chat_id, "Historial borrado 🧹")
        return jsonify({"ok": True})

    # --- Conversación normal con Gemini ---
    try:
        saved_history = trim_history(load_history(chat_id))
        gemini_history = json_to_gemini_history(saved_history)

        chat_session = model.start_chat(history=gemini_history)
        response = chat_session.send_message(user_text)
        reply_text = response.text

        updated_history = trim_history(gemini_history_to_json(chat_session))
        save_history(chat_id, updated_history)

    except Exception as e:
        logger.error(f"Error al procesar el mensaje: {e}")
        reply_text = "⚠️ Ocurrió un error al procesar tu mensaje. Intenta de nuevo."

    send_telegram_message(chat_id, reply_text)

    # Siempre respondemos 200 OK a Telegram para que no reintente el envío.
    return jsonify({"ok": True})

# -----------------------------------------------------------------------
# 8. ENDPOINT AUXILIAR: inicializa la tabla en la base de datos.
#    Vercel no ejecuta código "al arrancar" como Render, así que
#    visitamos esta URL una vez manualmente después del primer deploy.
#    Ej: https://tu-proyecto.vercel.app/api/webhook?init=true (GET)
# -----------------------------------------------------------------------
@app.route("/api/webhook", methods=["GET"])
def setup():
    init_db()
    return jsonify({"ok": True, "message": "Base de datos inicializada."})
