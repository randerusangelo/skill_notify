from flask import Flask, request, jsonify
from dotenv import load_dotenv
import os
import traceback
import json
import logging
from logging.handlers import RotatingFileHandler

from notify_db import (
    get_or_register_device,
    buscar_mensagens_nao_lidas,
    marcar_mensagens_como_lidas
)

load_dotenv()

app = Flask(__name__)

SKILLS = {
    "amzn1.ask.skill.1d6ba518-1c5f-4179-8f82-5b0d2cd12ddd": {
        "desc": "Notificacoes",
    },
    "amzn1.ask.skill.e55de150-dd14-46c0-90db-82f0122320aa": {
        "desc": "Notify",
    }
}

def _is_debug() -> bool:
    return str(os.getenv("DEBUG", "0")).lower() in ("1", "true", "yes", "on")

def _configure_logging():
    """
    - DEBUG=1: log em console (Flask já mostra bastante)
    - DEBUG=0: log em arquivo logs/app.log (rotativo)
    """
    debug_flag = _is_debug()
    if debug_flag:
        app.logger.setLevel(logging.DEBUG)
        return

    os.makedirs("logs", exist_ok=True)
    handler = RotatingFileHandler(
        "logs/app.log",
        maxBytes=1_000_000,
        backupCount=3,
        encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler.setLevel(logging.INFO)

    # evita duplicar handlers se reiniciar
    if not any(isinstance(h, RotatingFileHandler) for h in app.logger.handlers):
        app.logger.addHandler(handler)

    app.logger.setLevel(logging.INFO)

def _sanitize_payload(payload: dict) -> dict:
    try:
        p = json.loads(json.dumps(payload))
        token = p.get("context", {}).get("System", {}).get("apiAccesToken")
        if token:
            p["context"]["System"]["apiAccessToken"] = token[:20] + "...(masked)"
        return p
    except Exception:
        return payload
    
def build_response(text, end_session=True, reprompt=None):
    resp = {
        "version": "1.0",
        "response": {
            "outputSpeech": {"type": "SSML", "ssml": f"<speak>{text}</speak>"},
            "shouldEndSession": end_session
        }
    }
    if reprompt:
        resp["response"]["reprompt"] = {
            "outputSpeech": {"type": "SSML", "ssml": f"<speak>{reprompt}</speak>"}
        }
    return resp

def get_device_id(payload) -> str | None:
    try:
        return payload["context"]["System"]["device"]["deviceId"]
    except Exception:
        return None

def get_application_id(payload) -> str | None:
    try:
        return payload["context"]["System"]["application"]["applicationId"]
    except Exception:
        return None

@app.route("/health", methods=["GET"])
def health():
    return "OK", 200

@app.route("/alexa", methods=["POST"])
def alexa_webhook():
    payload = request.get_json(force=True, silent=True)

    if not payload or "request" not in payload:
        app.logger.warning("Requisição inválida: payload vazio ou sem 'request' ")
        return jsonify(build_response("Requisição inválida.")), 400
    
    try:
        app.logger.info("=== PAYLOAD RECEBIDO DA ALEXA ===\n%s",
                        json.dumps(_sanitize_payload(payload), ensure_ascii=False, indent=2))
        
    except Exception:
        app.logger.info("=== PAYLOAD RECEBIDO DA ALEXA (falha ao serializar )===")
    

    app_id = get_application_id(payload)

    skill_cfg = SKILLS.get(app_id)
    if not skill_cfg:
        app.logger.warning("Skill inválida: applicationId=%s", app_id)
        return jsonify(build_response("Skill inválida")), 403
    
    SKILL_DESC = skill_cfg["desc"]

    r_type = payload["request"]["type"]

    device_id = get_device_id(payload)
    if not device_id:
        app.logger.warning("Sem deviceId no payload. app_id=%s", app_id)
        return jsonify(build_response("Não consegui identificar seu dispositivo.")), 200

    try:
        identificacao = get_or_register_device(device_id=device_id, descricao=SKILL_DESC)

        app.logger.info("REQ: type=%s app_id=%s desc=%s device_id=%s identificacao=%s",
                        r_type, app_id, SKILL_DESC, device_id, identificacao)

        if r_type == "LaunchRequest":
            msgs = buscar_mensagens_nao_lidas(identificacao)
            if not msgs:
                return jsonify(build_response("Você não tem novas mensagens.", end_session=True))

            ids = [m["ID"] for m in msgs]
            total = len(msgs)

            speech = f"Você tem {total} " + ("novas mensagens." if total > 1 else "nova mensagem.")
            for m in msgs:
                speech += " " + (m["MENSAGEM"] or "")

            marcar_mensagens_como_lidas(ids)
            return jsonify(build_response(speech, end_session=True))

        if r_type == "IntentRequest":
            intent_obj = payload["request"].get("intent", {}) or {}
            intent_name = intent_obj.get("name", "")
            print("INTENT NAME:", intent_name)

            if intent_name in ("ReadMessagesIntent", "GetNotificationsIntent", "HelloWorldIntent"):
                msgs = buscar_mensagens_nao_lidas(identificacao)
                if not msgs:
                    return jsonify(build_response("Você não tem novas mensagens.", end_session=True))

                ids = [m["ID"] for m in msgs]
                total = len(msgs)

                speech = f"Você tem {total} " + ("novas mensagens." if total > 1 else "nova mensagem.")
                for m in msgs:
                    speech += " " + (m["MENSAGEM"] or "")

                marcar_mensagens_como_lidas(ids)

                return jsonify(build_response(speech, end_session=True))

            if intent_name in ("AMAZON.HelpIntent",):
                return jsonify(build_response(
                    "Você pode dizer: leia minhas mensagens.",
                    end_session=False,
                    reprompt="Diga: leia minhas mensagens."
                ))

            if intent_name in ("AMAZON.CancelIntent", "AMAZON.StopIntent"):
                return jsonify(build_response("Ok, até a próxima!", end_session=True))

            return jsonify(build_response("Desculpe, não entendi o pedido.", end_session=False))

        if r_type == "SessionEndedRequest":
            return jsonify({"version": "1.0"}), 200

        return jsonify(build_response("Requisição não suportada.", end_session=True))

    except Exception :
        app.logger.exception("Erro no processamento do webhook")
        return jsonify(build_response("Ocorreu um erro ao processar sua solicitação.")), 200

if __name__ == "__main__":
    _configure_logging()

    HOST = os.getenv("HOST", "0.0.0.0")
    PORT = int(os.getenv("PORT", "5000"))

    if _is_debug():
        app.run(host=HOST, port=PORT, debug=True)
    
    else:
        from waitress import serve

        THREADS             = int(os.getenv("THREADS", "4"))
        CONNECTION_LIMIT    = int(os.getenv("CONNECTION_LIMIT", "100"))
        CHANNEL_TIMEOUT     = int(os.getenv("CHANNEL_TIMEOUT", "30"))

        app.logger.info(
            "Iniciando Waitress em %s:%s (threads=%s, conn_limit=%s, timeout=%ss)",
            HOST, PORT, THREADS, CONNECTION_LIMIT, CHANNEL_TIMEOUT
        )

        serve(
            app,
            host=HOST,
            port=PORT,
            threads=THREADS,
            connection_limit=CONNECTION_LIMIT,
            channel_timeout=CHANNEL_TIMEOUT,
            ident="alexa-notify"
        )

