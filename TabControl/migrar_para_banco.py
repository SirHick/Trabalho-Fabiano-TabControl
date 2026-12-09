"""
Copia os dados do TabControl para o banco em servidor definido em DATABASE_URL
(PostgreSQL).

A origem pode ser o arquivo SQLite local ou outro banco MySQL (por exemplo, o da Aiven que sera desligado):

    python migrar_para_banco.py tabcontrol.db
    python migrar_para_banco.py "mysql://avnadmin:SENHA@host:porta/defaultdb"

Antes, defina o DESTINO no arquivo .env (ou na variavel de ambiente):
    DATABASE_URL=postgres://avnadmin:SENHA@host:porta/defaultdb?sslmode=require
    DB_CA=ca.pem        (certificado do destino; para ler um MySQL de origem use MYSQL_CA)

Cria as tabelas, preserva os ids e as senhas (hash) dos usuarios. Pode ser executado de novo:
so copia para tabelas que ainda estao vazias no destino.
"""
import os
import sqlite3
import ssl
import sys
from urllib.parse import unquote, urlparse

import auth
import banco
import tabcontrol as tc

if not banco.REMOTO:
    sys.exit("Defina DATABASE_URL (postgres://...) para o DESTINO antes de executar.")

origem_txt = sys.argv[1] if len(sys.argv) > 1 else "tabcontrol.db"
# ordem respeita as chaves estrangeiras
TABELAS = ["professores", "tablets", "usuarios", "fotos_usuario", "reservas", "emprestimos",
           "leituras_bateria", "acessos_armario", "observacoes"]


def ler_sqlite(arquivo):
    if not os.path.exists(arquivo):
        sys.exit(f"Arquivo nao encontrado: {arquivo}")
    con = sqlite3.connect(arquivo)
    con.row_factory = sqlite3.Row

    def ler(tabela):
        try:
            linhas = con.execute(f"SELECT * FROM {tabela}").fetchall()
        except sqlite3.OperationalError:
            return None
        return [dict(l) for l in linhas]
    return ler


def ler_mysql(url):
    import pymysql
    from pymysql.cursors import DictCursor
    u = urlparse(url)
    ca = os.getenv("MYSQL_CA", "").strip()
    if os.getenv("MYSQL_SSL", "1") == "0":   # so para teste local
        contexto = None
    else:
        contexto = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
        contexto.check_hostname = False
        if not ca:
            contexto.verify_mode = ssl.CERT_NONE
    con = pymysql.connect(host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
                          password=unquote(u.password or ""), database=(u.path or "/").lstrip("/"),
                          charset="utf8mb4", cursorclass=DictCursor, ssl=contexto, connect_timeout=15)

    def ler(tabela):
        try:
            with con.cursor() as cur:
                cur.execute(f"SELECT * FROM {tabela}")
                return list(cur.fetchall())
        except pymysql.err.ProgrammingError:
            return None
    return ler


if origem_txt.lower().startswith(("mysql://", "mysql+pymysql://")):
    ler = ler_mysql(origem_txt)
else:
    ler = ler_sqlite(origem_txt)

tc.criar_tabelas()
auth.criar_tabela()

with tc.conectar() as destino:
    for t in TABELAS:
        linhas = ler(t)
        if linhas is None:
            print(f"{t:18} (nao existe na origem, ignorada)")
            continue
        if destino.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone():
            print(f"{t:18} ja tem dados no destino, ignorada")
            continue
        if not linhas:
            print(f"{t:18} 0 linhas")
            continue
        existentes = banco.colunas(destino, t)
        colunas = [c for c in linhas[0].keys() if c in existentes]
        sql = f"INSERT INTO {t} ({', '.join(colunas)}) VALUES ({', '.join('?' * len(colunas))})"
        for l in linhas:
            destino.execute(sql, tuple(l[c] for c in colunas))
        print(f"{t:18} {len(linhas)} linhas copiadas")
    if banco.POSTGRES:
        # os ids foram copiados explicitamente: o contador automatico precisa seguir do maior id
        for t in TABELAS:
            if "id" in banco.colunas(destino, t):
                destino.execute(
                    f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), COALESCE((SELECT MAX(id) FROM {t}), 1), "
                    f"(SELECT COUNT(*) FROM {t}) > 0)")
print("Migracao concluida.")
