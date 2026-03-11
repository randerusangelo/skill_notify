from flask import Flask, request, jsonify
from dotenv import load_dotenv
import os
import json
import logging
import re
from logging.handlers import RotatingFileHandler
from collections import OrderedDict

from notify_db import (
    get_or_register_device,
    contar_mensagens_nao_lidas,
    buscar_mensagens_nao_lidas,
    marcar_mensagens_como_lidas
)

load_dotenv()

app = Flask(__name__)

SKILLS = {
    "amzn1.ask.skill.1d6ba518-1c5f-4179-8f82-5b0d2cd12ddd": {"desc": "Notificacoes"},
    "amzn1.ask.skill.e55de150-dd14-46c0-90db-82f0122320aa": {"desc": "Notify"},
}

MAX_MESSAGES_TO_READ = int(os.getenv("MAX_MESSAGES_TO_READ", "20"))
MAX_SSML_CHARS = int(os.getenv("MAX_SSML_CHARS", "6000"))

def _is_debug() -> bool:
    return str(os.getenv("DEBUG", "0")).lower() in ("1", "true", "yes", "on")

def _configure_logging():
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

    if not any(isinstance(h, RotatingFileHandler) for h in app.logger.handlers):
        app.logger.addHandler(handler)

    app.logger.setLevel(logging.INFO)

def _sanitize_payload(payload: dict) -> dict:
    try:
        p = json.loads(json.dumps(payload))
        token = p.get("context", {}).get("System", {}).get("apiAccessToken")
        if token:
            p["context"]["System"]["apiAccessToken"] = token[:20] + "...(masked)"
        return p
    except Exception:
        return payload

def ssml_escape(text: str) -> str:
    if text is None:
        return ""
    text = str(text)
    text = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", " ", text)
    text = (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;"))

    text = re.sub(r"\s+", " ", text).strip()
    return text

#teste de normalizar o texto das mensagens, pra tentar padronizar e agrupar posteriormente
def normalize_for_grouping(text: str) -> str:
    if text is None:
        return ""
    t = str(text).strip()
    t = re.sub(r"\s+", " ", t)             
    return t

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

def build_messages_speech(total: int, msgs: list[dict]) -> tuple[str, list[int]]:
    ids_to_mark: list[int] = []

    if total <= 0:
        return "Você não tem novas mensagens.", []

    if total > MAX_MESSAGES_TO_READ:
        speech = (
            f"Você tem {total} novas mensagens. "
            f"Vou ler apenas as {MAX_MESSAGES_TO_READ} mais recentes. "
        )
    else:
        speech = f"Você tem {total} " + ("novas mensagens. " if total > 1 else "nova mensagem. ")

    if not msgs:
        speech += "Não consegui carregar o conteúdo das mensagens agora. Tente novamente em instantes."
        return ssml_escape(speech), []
    
    grouped = OrderedDict()

    for m in msgs:
        raw = (m.get("MENSAGEM") or "").strip()
        key = re.sub(r"\s+", " ", raw) if raw else " "

        if key not in grouped:
            grouped[key] = {"count":1, "text":raw, "ids":[]}
        else:
            grouped[key]["count"] += 1

        if "ID" in m and m["ID"] is not None:
            grouped[key]["ids"].append(int(m["ID"]))

        for key, item in grouped.items():
            count = item["count"]
            texto = (item["text"] or "").strip()              

            if not texto:
                trecho = "Mensagem sem conteúdo. "
            else:
                texto_safe = ssml_escape(texto)
                if count > 1:
                    trecho = f"Você tem {count} mensagens referentes a : {texto_safe}. "
                else:
                    trecho = f"{texto_safe}."

        if len(f"<speak>{speech}{trecho}</speak>") > MAX_SSML_CHARS:
            speech += "Detalhes ocultados para não exceder o limite. "
            break

        speech += trecho
        ids_to_mark.append(item["ids"])

    return speech.strip(), ids_to_mark

@app.route("/health", methods=["GET"])
def health():
    return "OK", 200

@app.route("/alexa", methods=["POST"])
def alexa_webhook():
    payload = request.get_json(force=True, silent=True)

    if not payload or "request" not in payload:
        app.logger.warning("Requisição inválida: payload vazio ou sem 'request'")
        return jsonify(build_response("Requisição inválida.")), 400

    try:
        app.logger.info("=== PAYLOAD RECEBIDO DA ALEXA ===\n%s",
                        json.dumps(_sanitize_payload(payload), ensure_ascii=False, indent=2))
    except Exception:
        app.logger.info("=== PAYLOAD RECEBIDO DA ALEXA (falha ao serializar) ===")

    app_id = get_application_id(payload)
    skill_cfg = SKILLS.get(app_id)
    if not skill_cfg:
        app.logger.warning("Skill inválida: applicationId=%s", app_id)
        return jsonify(build_response("Skill inválida")), 403

    SKILL_DESC = skill_cfg["desc"]
    r_type = payload["request"].get("type", "-")

    device_id = get_device_id(payload)
    if not device_id:
        app.logger.warning("Sem deviceId no payload. app_id=%s", app_id)
        return jsonify(build_response("Não consegui identificar seu dispositivo.")), 200

    intent_name = "-" 

    try:
        identificacao = get_or_register_device(device_id=device_id, descricao=SKILL_DESC)

        app.logger.info(
            "REQ: type=%s app_id=%s desc=%s device_id=%s identificacao=%s",
            r_type, app_id, SKILL_DESC, device_id, identificacao
        )

        if r_type == "LaunchRequest":
            total = contar_mensagens_nao_lidas(identificacao)

            if total <= 0:
                return jsonify(build_response("Você não tem novas mensagens.", end_session=True))

            msgs = buscar_mensagens_nao_lidas(identificacao, limit=MAX_MESSAGES_TO_READ)

            app.logger.info("DB: total=%s, msgs_carregadas=%s", total, len(msgs))

            speech, ids_to_mark = build_messages_speech(total, msgs)
            qtd = marcar_mensagens_como_lidas(identificacao=identificacao)

            app.logger.info("DB: marcadas_como_lidas=%s identificacao=%s", qtd, identificacao)
            if ids_to_mark:
                marcar_mensagens_como_lidas(ids_to_mark)

            app.logger.info(
                "SSML chars=%s total_msgs=%s lendo=%s r_type=%s",
                len(speech), total, len(ids_to_mark), r_type
            )

            return jsonify(build_response(speech, end_session=True))

        if r_type == "IntentRequest":
            intent_obj = payload["request"].get("intent", {}) or {}
            intent_name = intent_obj.get("name", "") or "-"

            if intent_name in ("ReadMessagesIntent", "GetNotificationsIntent", "HelloWorldIntent"):
                total = contar_mensagens_nao_lidas(identificacao)

                if total <= 0:
                    return jsonify(build_response("Você não tem novas mensagens.", end_session=True))

                msgs = buscar_mensagens_nao_lidas(identificacao, limit=MAX_MESSAGES_TO_READ)
                app.logger.info("DB: total=%s, msgs_carregadas=%s", total, len(msgs))

                speech, ids_to_mark = build_messages_speech(total, msgs)
                qtd = marcar_mensagens_como_lidas(identificacao=identificacao)

                app.logger.info("DB: marcadas_como_lidas=%s identificacao=%s", qtd, identificacao)

                if ids_to_mark:
                    marcar_mensagens_como_lidas(ids_to_mark)

                app.logger.info(
                    "SSML chars=%s total_msgs=%s lendo=%s intent=%s",
                    len(speech), total, len(ids_to_mark), intent_name
                )

                return jsonify(build_response(speech, end_session=True))

            if intent_name == "AMAZON.HelpIntent":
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

    except Exception:
        app.logger.exception("Erro no processamento do webhook")
        return jsonify(build_response("Ocorreu um erro ao processar sua solicitação.")), 200

if __name__ == "__main__":
    _configure_logging()
    HOST = os.getenv("HOST", "0.0.0.0")
    PORT = int(os.getenv("PORT", "5000"))
    app.run(host=HOST, port=PORT, debug=_is_debug())
