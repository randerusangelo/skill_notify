import pyodbc
import os
from dotenv import load_dotenv

load_dotenv()

def _conn():
    return pyodbc.connect(
        f"DRIVER={{{os.getenv('DB_DRIVER', 'ODBC Driver 17 for SQL Server')}}};"
        f"SERVER={os.getenv('DB_SERVER')};"
        f"DATABASE={os.getenv('DB_NAME')};"
        f"UID={os.getenv('DB_USER')};"
        f"PWD={os.getenv('DB_PASSWORD')};"
        "Trusted_Connection=no;Network=DBMSSOCN;"
    )

def get_or_register_device(device_id: str, descricao: str) -> str:
    cn = _conn()
    try:
        cur = cn.cursor()
        cur.execute("""
            SELECT TOP (1) IDENTIFICACAO
              FROM dbo.SMS_TOKENS_ALEXA
             WHERE TOKEN = ?
               AND DESCRICAO = ?
             ORDER BY UPDATED_AT DESC
        """, (device_id, descricao))

        row = cur.fetchone()
        if row and row[0]:
            return str(row[0]).strip()

        auto_ident = os.getenv("AUTO_IDENTIFICACAO_PADRAO", "pendente")
        cur.execute("""
            INSERT INTO dbo.SMS_TOKENS_ALEXA (IDENTIFICACAO, TOKEN, DESCRICAO, CREATED_AT, UPDATED_AT)
            VALUES (?, ?, ?, GETDATE(), GETDATE())
        """, (auto_ident, device_id, descricao))
        cn.commit()
        return str(auto_ident).strip()
    finally:
        cn.close()

def contar_mensagens_nao_lidas(identificacao: str) -> int:
    ident = (identificacao or "").strip()
    cn = _conn()
    try:
        cur = cn.cursor()
        cur.execute("""
            SELECT COUNT(1)
              FROM dbo.SMS_MENSAGENS_ALEXA
             WHERE RTRIM(LTRIM(IDENTIFICACAO)) = ?
               AND READED_AT IS NULL
        """, (ident,))
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        cn.close()

def buscar_mensagens_nao_lidas(identificacao: str, limit: int = 20) -> list[dict]:
    ident = (identificacao or "").strip()
    cn = _conn()
    try:
        cur = cn.cursor()
        cur.execute("""
            SELECT TOP (?) ID, MENSAGEM
              FROM dbo.SMS_MENSAGENS_ALEXA
             WHERE RTRIM(LTRIM(IDENTIFICACAO)) = ?
               AND READED_AT IS NULL
             ORDER BY
                COALESCE(HAPPENED_AT, CREATED_AT, UPDATED_AT) DESC,
                ID DESC
        """, (int(limit), ident))
        rows = cur.fetchall()
        return [{"ID": int(r[0]), "MENSAGEM": r[1]} for r in rows]
    finally:
        cn.close()

def marcar_mensagens_como_lidas(ids: list[int] | None = None, identificacao: str | None = None) -> int:

    cn = _conn()
    try:
        cur = cn.cursor()

        if ids and len(ids) > 0:
            placeholders = ",".join(["?"] * len(ids))
            sql = f"""
                UPDATE dbo.SMS_MENSAGENS_ALEXA
                   SET READED_AT = GETDATE(),
                       UPDATED_AT = GETDATE()
                 WHERE ID IN ({placeholders})
            """
            cur.execute(sql, ids)

        elif identificacao:
            sql = """
                UPDATE dbo.SMS_MENSAGENS_ALEXA
                   SET READED_AT = GETDATE(),
                       UPDATED_AT = GETDATE()
                 WHERE IDENTIFICACAO = ?
                   AND READED_AT IS NULL
            """
            cur.execute(sql, (identificacao,))

        else:
            return 0

        cn.commit()
        return cur.rowcount or 0

    finally:
        cn.close()
