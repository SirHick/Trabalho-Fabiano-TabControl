"""
Camada de banco do TabControl: SQLite (padrao) ou PostgreSQL (Aiven).

Para usar o PostgreSQL, defina DATABASE_URL, por exemplo:
    postgres://avnadmin:SENHA@meu-servico.aivencloud.com:12345/defaultdb?sslmode=require
e (recomendado) DB_CA com o caminho do arquivo ca.pem baixado no painel da Aiven.
Sem DATABASE_URL, tudo continua funcionando com o arquivo local tabcontrol.db.

Instalacao do driver:  pip install "psycopg[binary]"
"""

import os
import sqlite3
import ssl
from urllib.parse import unquote, urlparse

PASTA = os.path.dirname(os.path.abspath(__file__))


def _carregar_env():
    """Le o arquivo .env da pasta do projeto (linhas NOME=valor). Nao sobrescreve variaveis ja definidas
    no sistema. Assim a senha do banco fica no .env do computador e nunca vai dentro do zip."""
    caminho = os.path.join(PASTA, ".env")
    if not os.path.isfile(caminho):
        return
    with open(caminho, encoding="utf-8-sig") as f:
        for linha in f:
            linha = linha.strip()
            if not linha or linha.startswith("#") or "=" not in linha:
                continue
            nome, _, valor = linha.partition("=")
            nome, valor = nome.strip(), valor.strip()
            if len(valor) >= 2 and valor[0] == valor[-1] and valor[0] in "\"'":
                valor = valor[1:-1]
            if nome and nome not in os.environ:
                os.environ[nome] = valor
    for var in ("DB_CA",):
        ca = os.environ.get(var, "")
        if ca and not os.path.isabs(ca):   # caminho relativo vale a partir da pasta do projeto
            os.environ[var] = os.path.join(PASTA, ca)


_carregar_env()
URL = os.getenv("DATABASE_URL", "").strip()
POSTGRES = URL.lower().startswith(("postgres://", "postgresql://", "postgresql+psycopg://"))
REMOTO = POSTGRES   # banco em servidor (Aiven), em vez do arquivo local
if URL and not REMOTO:
    raise SystemExit("DATABASE_URL invalida: use postgres://... (o MySQL nao e mais suportado). Apague a variavel para usar o SQLite.")

if POSTGRES and (urlparse(URL).hostname or "").upper() in ("HOST", ""):
    raise SystemExit("O arquivo .env ainda tem o endereço de exemplo (HOST). Troque a linha DATABASE_URL pela "
                     "URL real do PostgreSQL da Aiven, ou apague/comente a linha para usar o SQLite local.")

if POSTGRES:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        raise SystemExit('Falta o driver do PostgreSQL. Instale com:  pip install "psycopg[binary]"')
    ErroIntegridade = (sqlite3.IntegrityError, psycopg.errors.IntegrityError)
else:
    ErroIntegridade = (sqlite3.IntegrityError,)


class Linha(dict):
    """Linha de resultado: aceita linha["coluna"] e linha[0], como o sqlite3.Row."""
    def __getitem__(self, chave):
        if isinstance(chave, int):
            return list(self.values())[chave]
        return super().__getitem__(chave)


class _Resultado:
    def __init__(self, cur):
        self._cur = cur
        self.rowcount = cur.rowcount
        self.lastrowid = getattr(cur, "lastrowid", None)

    def fetchone(self):
        r = self._cur.fetchone()
        return Linha(r) if r is not None else None

    def fetchall(self):
        return [Linha(r) for r in self._cur.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


import threading

_POOL = []                      # conexoes ociosas do servidor (PostgreSQL), reaproveitadas entre requisicoes
_POOL_TRAVA = threading.Lock()
_POOL_MAX = 8


class _ConexaoRemota:
    """Envolve a conexao do driver (psycopg) com a mesma interface do sqlite3."""
    def __init__(self, con):
        self._con = con

    def execute(self, sql, params=()):
        sql = sql.replace("%", "%%").replace("?", "%s")
        cur = self._con.cursor()
        cur.execute(sql, tuple(params))
        return _Resultado(cur)

    def commit(self):
        self._con.commit()

    def rollback(self):
        self._con.rollback()

    def close(self):
        """Devolve a conexao ao pool (abrir uma nova na Aiven leva centenas de ms)."""
        try:
            self._con.rollback()     # encerra qualquer transacao pendente
            with _POOL_TRAVA:
                if len(_POOL) < _POOL_MAX:
                    _POOL.append(self._con)
                    return
        except Exception:
            pass
        try:
            self._con.close()
        except Exception:
            pass


def _ca():
    return os.getenv("DB_CA", "").strip()


def _nova_conexao_postgres():
    url = URL.replace("postgresql+psycopg://", "postgresql://", 1)
    extra = {}
    if "sslmode=" not in url:
        if os.getenv("DB_SSL", "1") == "0":   # so para teste local
            extra["sslmode"] = "disable"
        elif _ca():
            extra["sslmode"] = "verify-ca"       # certificado da Aiven vem de uma CA propria do projeto
        else:
            extra["sslmode"] = "require"         # criptografado, mas sem verificar o servidor (defina DB_CA)
    if _ca() and "sslrootcert=" not in url and extra.get("sslmode") != "disable":
        extra["sslrootcert"] = _ca()
    return psycopg.connect(url, row_factory=dict_row, autocommit=False, connect_timeout=15, **extra)


def _conexao_viva(con):
    if con.closed or con.broken:
        return False
    con.execute("SELECT 1")          # confirma que o servidor nao derrubou a conexao ociosa
    con.rollback()
    return True


def abrir(arquivo_sqlite):
    """Devolve uma conexao com .execute/.commit/.rollback/.close."""
    if not REMOTO:
        con = sqlite3.connect(arquivo_sqlite)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con
    while True:
        with _POOL_TRAVA:
            con = _POOL.pop() if _POOL else None
        if con is None:
            return _ConexaoRemota(_nova_conexao_postgres())
        try:
            if _conexao_viva(con):
                return _ConexaoRemota(con)
        except Exception:
            pass
        try:
            con.close()
        except Exception:
            pass


def colunas(con, tabela):
    """Nomes das colunas de uma tabela (SQLite e PostgreSQL)."""
    if REMOTO:
        return {c["nome"] for c in con.execute(
            "SELECT column_name AS nome FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ?", (tabela,)).fetchall()}
    return {c["name"] for c in con.execute(f"PRAGMA table_info({tabela})")}


def sincronizar_sequencias(con):
    """PostgreSQL: alinha os contadores de id com o maior id existente (evita 'chave duplicada'
    depois de importar dados com ids explicitos)."""
    if not POSTGRES:
        return
    for t in ("professores", "tablets", "reservas", "emprestimos", "leituras_bateria", "acessos_armario",
              "observacoes", "usuarios", "alertas", "redefinicoes_senha"):
        con.execute(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {t}), 0) + 1, false)")


def ddl():
    """Lista de comandos CREATE TABLE do banco em servidor em uso."""
    return DDL_POSTGRES


DDL_POSTGRES = [
    """CREATE TABLE IF NOT EXISTS professores (
        id SERIAL PRIMARY KEY,
        nome VARCHAR(255) NOT NULL,
        email VARCHAR(190) NOT NULL UNIQUE,
        tag_rfid VARCHAR(100) NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS tablets (
        id SERIAL PRIMARY KEY,
        codigo VARCHAR(100) NOT NULL UNIQUE,
        tag_rfid VARCHAR(100) NOT NULL UNIQUE,
        bateria INTEGER NOT NULL DEFAULT 100,
        hardware VARCHAR(20) NOT NULL DEFAULT 'ok',
        status VARCHAR(20) NOT NULL DEFAULT 'disponivel',
        bateria_atualizada_em VARCHAR(32) NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reservas (
        id SERIAL PRIMARY KEY,
        professor_id INTEGER NOT NULL REFERENCES professores(id),
        tablet_id INTEGER NOT NULL REFERENCES tablets(id),
        inicio VARCHAR(32) NOT NULL,
        fim VARCHAR(32) NOT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'ativa',
        lembrete_enviado INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS emprestimos (
        id SERIAL PRIMARY KEY,
        professor_id INTEGER NOT NULL REFERENCES professores(id),
        tablet_id INTEGER NOT NULL REFERENCES tablets(id),
        retirada VARCHAR(32) NOT NULL,
        devolucao VARCHAR(32) NULL,
        bateria_retirada INTEGER NULL,
        bateria_devolucao INTEGER NULL
    )""",
    """CREATE TABLE IF NOT EXISTS leituras_bateria (
        id SERIAL PRIMARY KEY,
        tablet_id INTEGER NOT NULL REFERENCES tablets(id) ON DELETE CASCADE,
        nivel INTEGER NOT NULL,
        temperatura DOUBLE PRECISION NULL,
        tensao DOUBLE PRECISION NULL,
        saude VARCHAR(100) NULL,
        horario_tablet VARCHAR(255) NULL,
        recebido_em VARCHAR(32) NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_leituras_tablet ON leituras_bateria (tablet_id, id)",
    """CREATE TABLE IF NOT EXISTS acessos_armario (
        id SERIAL PRIMARY KEY,
        tipo VARCHAR(50) NOT NULL,
        usuario VARCHAR(255) NULL,
        id_cracha VARCHAR(255) NULL,
        professor_id INTEGER NULL REFERENCES professores(id) ON DELETE SET NULL,
        baia INTEGER NOT NULL DEFAULT 0,
        detalhe VARCHAR(255) NULL,
        horario_dispositivo VARCHAR(255) NULL,
        recebido_em VARCHAR(32) NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS observacoes (
        id SERIAL PRIMARY KEY,
        tablet_id INTEGER NOT NULL REFERENCES tablets(id),
        professor_id INTEGER NULL REFERENCES professores(id),
        data VARCHAR(32) NOT NULL,
        texto TEXT NOT NULL,
        tipo VARCHAR(20) NOT NULL DEFAULT 'observacao',
        resolvido INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS usuarios (
        id SERIAL PRIMARY KEY,
        nome VARCHAR(255) NOT NULL,
        email VARCHAR(190) NOT NULL UNIQUE,
        senha_hash VARCHAR(255) NOT NULL,
        criado_em VARCHAR(32) NOT NULL,
        apelido VARCHAR(100) NOT NULL DEFAULT '',
        setor VARCHAR(100) NOT NULL DEFAULT '',
        avatar INTEGER NOT NULL DEFAULT 0,
        cor VARCHAR(20) NOT NULL DEFAULT 'weg',
        tema VARCHAR(20) NOT NULL DEFAULT 'auto',
        animacoes INTEGER NOT NULL DEFAULT 1,
        papel VARCHAR(20) NOT NULL DEFAULT 'admin'
    )""",
    """CREATE TABLE IF NOT EXISTS fotos_usuario (
        usuario_id INTEGER PRIMARY KEY REFERENCES usuarios(id) ON DELETE CASCADE,
        tipo VARCHAR(30) NOT NULL,
        dados BYTEA NOT NULL,
        atualizado_em VARCHAR(32) NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS redefinicoes_senha (
        id SERIAL PRIMARY KEY,
        usuario_id INTEGER NOT NULL,
        token_hash VARCHAR(64) NOT NULL UNIQUE,
        criado_em VARCHAR(32) NOT NULL,
        expira_em VARCHAR(32) NOT NULL,
        usado INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS alertas (
        id SERIAL PRIMARY KEY,
        tipo VARCHAR(30) NOT NULL,
        reserva_id INTEGER NOT NULL,
        professor_id INTEGER NULL,
        tablet_id INTEGER NULL,
        mensagem VARCHAR(500) NOT NULL,
        criado_em VARCHAR(32) NOT NULL,
        resolvido INTEGER NOT NULL DEFAULT 0,
        UNIQUE (tipo, reserva_id)
    )""",
]
