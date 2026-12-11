"""
TabControl - controle e gerenciamento dos tablets do armario (Centro WEG)
Equipe Brokers - Implementacao de Negocios Inovadores

Roda direto no PyCharm. Usa SQLite (tabcontrol.db, criado sozinho) ou PostgreSQL (Aiven) se a
variavel DATABASE_URL estiver definida (veja banco.py).

A leitura da tag RFID e simulada: voce digita o codigo da tag no console.
Quando o ESP32 + leitor RFID estiverem prontos, e so trocar o input()
da funcao ler_tag() pela leitura real (serial, MQTT, HTTP, etc).
"""

import os
import threading
import banco
import emailer
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

# ------------------------------------------------------------------
# Configuracoes
# ------------------------------------------------------------------
DB_ARQUIVO = "tabcontrol.db"

BATERIA_MINIMA = 50          # abaixo disso (49% ou menos) bloqueia a retirada; 50% ainda libera (%)
DIAS_MAX_ANTECEDENCIA = 7    # evita "reserva muito antecipada"
TOLERANCIA_RETIRADA_MIN = 5 # pode retirar ate 5 min antes do horario reservado

# E-mail: configurado no arquivo .env (GMAIL_USUARIO e GMAIL_SENHA_APP) - veja emailer.py.
# Sem isso, os e-mails ficam simulados (aparecem so no console).
EMAIL_ADMIN = os.getenv("EMAIL_ADMIN", "").strip()   # opcional: recebe avisos de tablet com problema

# Alertas de reserva (em minutos). Podem ser mudados no .env.
ATRASO_RETIRADA_MIN = int(os.getenv("ATRASO_RETIRADA_MIN", "30"))     # reserva nao retirada apos o inicio
ATRASO_DEVOLUCAO_MIN = int(os.getenv("ATRASO_DEVOLUCAO_MIN", "15"))   # tablet nao devolvido apos o fim

LEITURA_MAX_IDADE_MIN = 30   # leitura de bateria mais velha que isso e considerada "desatualizada" (so aviso)

FMT_BANCO = "%Y-%m-%d %H:%M"
FMT_TELA = "%d/%m/%Y %H:%M"


# ------------------------------------------------------------------
# Banco de dados
# ------------------------------------------------------------------
@contextmanager
def conectar():
    con = banco.abrir(DB_ARQUIVO)   # SQLite (padrao) ou PostgreSQL se DATABASE_URL estiver definida
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def criar_tabelas():
    with conectar() as con:
        if banco.REMOTO:
            for ddl in banco.ddl():
                con.execute(ddl)
            if "lembrete_enviado" not in banco.colunas(con, "reservas"):   # banco criado antes do lembrete
                con.execute("ALTER TABLE reservas ADD COLUMN lembrete_enviado INTEGER NOT NULL DEFAULT 0")
                con.execute("UPDATE reservas SET lembrete_enviado = 1")
            banco.sincronizar_sequencias(con)
            return
        con.executescript("""
        CREATE TABLE IF NOT EXISTS professores (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            nome      TEXT NOT NULL,
            email     TEXT NOT NULL UNIQUE,
            tag_rfid  TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS tablets (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo     TEXT NOT NULL UNIQUE,
            tag_rfid   TEXT NOT NULL UNIQUE,
            bateria    INTEGER NOT NULL DEFAULT 100,
            hardware   TEXT NOT NULL DEFAULT 'ok',          -- ok / defeito
            status     TEXT NOT NULL DEFAULT 'disponivel'   -- disponivel / emprestado / manutencao
        );

        CREATE TABLE IF NOT EXISTS reservas (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            professor_id  INTEGER NOT NULL REFERENCES professores(id),
            tablet_id     INTEGER NOT NULL REFERENCES tablets(id),
            inicio        TEXT NOT NULL,
            fim           TEXT NOT NULL,
            status        TEXT NOT NULL DEFAULT 'ativa',    -- ativa / concluida / cancelada
            lembrete_enviado INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS emprestimos (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            professor_id        INTEGER NOT NULL REFERENCES professores(id),
            tablet_id           INTEGER NOT NULL REFERENCES tablets(id),
            retirada            TEXT NOT NULL,
            devolucao           TEXT,
            bateria_retirada    INTEGER,
            bateria_devolucao   INTEGER
        );

        -- historico de leituras enviadas pelos tablets (API de bateria)
        CREATE TABLE IF NOT EXISTS leituras_bateria (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            tablet_id      INTEGER NOT NULL REFERENCES tablets(id) ON DELETE CASCADE,
            nivel          INTEGER NOT NULL,
            temperatura    REAL,
            tensao         REAL,
            saude          TEXT,
            horario_tablet TEXT,
            recebido_em    TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_leituras_tablet ON leituras_bateria (tablet_id, id);

        -- registro da fechadura (ESP32): quem passou o cracha, retiradas, devolucoes e alertas
        CREATE TABLE IF NOT EXISTS acessos_armario (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo                TEXT NOT NULL,
            usuario             TEXT,                 -- nome enviado pela fechadura
            id_cracha           TEXT,                 -- UID do cracha / PIN usado
            professor_id        INTEGER REFERENCES professores(id) ON DELETE SET NULL,
            baia                INTEGER NOT NULL DEFAULT 0,
            detalhe             TEXT,
            horario_dispositivo TEXT,
            recebido_em         TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_acessos_data ON acessos_armario (id);

        CREATE TABLE IF NOT EXISTS observacoes (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            tablet_id     INTEGER NOT NULL REFERENCES tablets(id),
            professor_id  INTEGER REFERENCES professores(id),
            data          TEXT NOT NULL,
            texto         TEXT NOT NULL,
            tipo          TEXT NOT NULL DEFAULT 'observacao',  -- observacao / defeito
            resolvido     INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS redefinicoes_senha (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id  INTEGER NOT NULL,
            token_hash  TEXT NOT NULL UNIQUE,
            criado_em   TEXT NOT NULL,
            expira_em   TEXT NOT NULL,
            usado       INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS alertas (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo          TEXT NOT NULL,
            reserva_id    INTEGER NOT NULL,
            professor_id  INTEGER,
            tablet_id     INTEGER,
            mensagem      TEXT NOT NULL,
            criado_em     TEXT NOT NULL,
            resolvido     INTEGER NOT NULL DEFAULT 0,
            UNIQUE (tipo, reserva_id)
        );
        """)
        # bancos criados antes dessa versao: acrescenta as colunas novas
        colunas = banco.colunas(con, "observacoes")
        if "tipo" not in colunas:
            con.execute("ALTER TABLE observacoes ADD COLUMN tipo TEXT NOT NULL DEFAULT 'observacao'")
        if "resolvido" not in colunas:
            con.execute("ALTER TABLE observacoes ADD COLUMN resolvido INTEGER NOT NULL DEFAULT 0")
        if "lembrete_enviado" not in banco.colunas(con, "reservas"):
            con.execute("ALTER TABLE reservas ADD COLUMN lembrete_enviado INTEGER NOT NULL DEFAULT 0")
            con.execute("UPDATE reservas SET lembrete_enviado = 1")   # reservas antigas nao recebem lembrete
        colunas_tab = banco.colunas(con, "tablets")
        if "bateria_atualizada_em" not in colunas_tab:
            con.execute("ALTER TABLE tablets ADD COLUMN bateria_atualizada_em TEXT")


# ------------------------------------------------------------------
# Utilidades
# ------------------------------------------------------------------
def agora():
    return datetime.now().strftime(FMT_BANCO)


def para_tela(texto_banco):
    if not texto_banco:
        return "-"
    return datetime.strptime(texto_banco, FMT_BANCO).strftime(FMT_TELA)


def ler_data(texto):
    """Converte 'dd/mm/aaaa hh:mm' em datetime. Retorna None se estiver errado."""
    try:
        return datetime.strptime(texto.strip(), FMT_TELA)
    except ValueError:
        return None


def ler_tag(msg):
    # Aqui entra a leitura real do RFID depois. Por enquanto, digita.
    return input(msg).strip()


def enviar_email(destino, assunto, corpo, html=None):
    """Envia em segundo plano pelo Gmail (ou simula no console se nao estiver configurado)."""
    if destino:
        emailer.enviar(destino, assunto, corpo, html)


# ------------------------------------------------------------------
# Cadastros
# ------------------------------------------------------------------
def cadastrar_professor(nome, email, tag):
    nome, email, tag = str(nome or "").strip(), str(email or "").strip().lower(), str(tag or "").strip()
    if not nome or not email or not tag:
        return False, "Preencha nome, e-mail e tag RFID."
    try:
        with conectar() as con:
            if con.execute("SELECT 1 FROM professores WHERE LOWER(email) = ?", (email,)).fetchone():
                return False, "Já existe um professor cadastrado com esse e-mail."
            if con.execute("SELECT 1 FROM professores WHERE tag_rfid = ?", (tag,)).fetchone():
                return False, "Essa tag RFID já está cadastrada para outro professor."
            con.execute("INSERT INTO professores (nome, email, tag_rfid) VALUES (?, ?, ?)",
                        (nome, email, tag))
        return True, f"Professor {nome} cadastrado."
    except banco.ErroIntegridade:
        return False, "Não foi possível cadastrar: já existe um registro com esses dados."


def cadastrar_tablet(codigo, tag):
    codigo, tag = str(codigo or "").strip(), str(tag or "").strip()
    if not codigo or not tag:
        return False, "Preencha o código e a tag RFID."
    try:
        with conectar() as con:
            if con.execute("SELECT 1 FROM tablets WHERE codigo = ?", (codigo,)).fetchone():
                return False, "Já existe um tablet com esse código."
            if con.execute("SELECT 1 FROM tablets WHERE tag_rfid = ?", (tag,)).fetchone():
                return False, "Essa tag RFID já está cadastrada para outro tablet."
            con.execute("INSERT INTO tablets (codigo, tag_rfid) VALUES (?, ?)", (codigo, tag))
        return True, f"Tablet {codigo} cadastrado."
    except banco.ErroIntegridade:
        return False, "Não foi possível cadastrar: já existe um registro com esses dados."


def atualizar_status_tablet(codigo, bateria, hardware):
    """Simula o que o ESP32 vai mandar (bateria e estado do hardware)."""
    if not 0 <= bateria <= 100:
        return False, "Bateria tem que estar entre 0 e 100."
    if hardware not in ("ok", "defeito"):
        return False, "Hardware tem que ser 'ok' ou 'defeito'."
    with conectar() as con:
        tablet = con.execute("SELECT * FROM tablets WHERE codigo = ?", (codigo,)).fetchone()
        if not tablet:
            return False, "Tablet nao encontrado."
        novo_status = tablet["status"]
        if hardware == "defeito" and tablet["status"] == "disponivel":
            novo_status = "manutencao"
        elif hardware == "ok" and tablet["status"] == "manutencao":
            novo_status = "disponivel"
        con.execute("UPDATE tablets SET bateria = ?, hardware = ?, status = ? WHERE id = ?",
                    (bateria, hardware, novo_status, tablet["id"]))
        if hardware == "ok" and tablet["hardware"] != "ok":
            # tablet consertado: os defeitos em aberto passam a "resolvidos"
            con.execute("""UPDATE observacoes SET resolvido = 1
                           WHERE tablet_id = ? AND tipo = 'defeito' AND resolvido = 0""", (tablet["id"],))
    return True, f"{codigo}: bateria {bateria}%, hardware {hardware}, status {novo_status}."


# ------------------------------------------------------------------
# Leituras de bateria enviadas pelos tablets (API)
# ------------------------------------------------------------------
def registrar_leitura_bateria(codigo, nivel, temperatura=None, tensao=None,
                              saude=None, horario_tablet=None):
    """Chamada pela API quando um tablet envia a bateria.
    Guarda no historico e atualiza tablets.bateria (o que o painel e o bloqueio de retirada usam).
    NAO mexe em hardware/status: isso continua sendo decidido por defeito/devolucao."""
    try:
        nivel = int(nivel)
    except (TypeError, ValueError):
        return False, "Bateria invalida."
    if not 0 <= nivel <= 100:
        return False, "Bateria tem que estar entre 0 e 100."
    recebido = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with conectar() as con:
        tablet = con.execute("SELECT * FROM tablets WHERE codigo = ?", (codigo,)).fetchone()
        if not tablet:
            return False, f"Tablet '{codigo}' nao esta cadastrado."
        con.execute(
            """INSERT INTO leituras_bateria
               (tablet_id, nivel, temperatura, tensao, saude, horario_tablet, recebido_em)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (tablet["id"], nivel, temperatura, tensao, saude, horario_tablet, recebido))
        con.execute("UPDATE tablets SET bateria = ?, bateria_atualizada_em = ? WHERE id = ?",
                    (nivel, recebido, tablet["id"]))
        # mantem so as ultimas 1000 leituras de cada tablet (o banco nao cresce pra sempre)
        con.execute("""DELETE FROM leituras_bateria WHERE tablet_id = ? AND id <
                       (SELECT MIN(id) FROM (SELECT id FROM leituras_bateria WHERE tablet_id = ? ORDER BY id DESC LIMIT 1000) AS ult)""",
                    (tablet["id"], tablet["id"]))
    return True, f"{codigo}: bateria {nivel}% registrada."


def _como_api_antiga(l):
    """Converte uma leitura para o formato que o main.py devolvia (usado pelo dashboard.py)."""
    recebido = datetime.strptime(l["recebido_em"], "%Y-%m-%d %H:%M:%S").astimezone(timezone.utc)
    return {
        "id": l["id"],
        "device_id": l["codigo"],
        "level": l["nivel"],
        "temperature": l["temperatura"],
        "voltage": l["tensao"],
        "health": l["saude"],
        "device_time": l["horario_tablet"],
        "received_at": recebido.isoformat(),   # UTC com fuso, igual ao main.py
    }


def dispositivos_api_antiga():
    """Ultima leitura de cada tablet que ja enviou algo (equivale ao GET /devices do main.py)."""
    with conectar() as con:
        linhas = con.execute(
            """SELECT l.*, t.codigo FROM leituras_bateria l JOIN tablets t ON t.id = l.tablet_id
               WHERE l.id IN (SELECT MAX(id) FROM leituras_bateria GROUP BY tablet_id)
               ORDER BY t.codigo""").fetchall()
    return [_como_api_antiga(l) for l in linhas]


def leituras_api_antiga(codigo, limite=1):
    with conectar() as con:
        linhas = con.execute(
            """SELECT l.*, t.codigo FROM leituras_bateria l JOIN tablets t ON t.id = l.tablet_id
               WHERE t.codigo = ? ORDER BY l.id DESC LIMIT ?""", (codigo, limite)).fetchall()
    return [_como_api_antiga(l) for l in linhas]


def historico_bateria(codigo, limite=100):
    with conectar() as con:
        linhas = con.execute(
            """SELECT l.* FROM leituras_bateria l JOIN tablets t ON t.id = l.tablet_id
               WHERE t.codigo = ? ORDER BY l.id DESC LIMIT ?""", (codigo, limite)).fetchall()
    return [dict(l) for l in linhas]


# ------------------------------------------------------------------
# Acessos ao armario (fechadura ESP32)
# ------------------------------------------------------------------
TIPOS_ACESSO = {"abertura", "acesso_negado", "retirada", "devolucao",
                "fechamento", "timeout", "alerta"}


def registrar_acesso(tipo, usuario="", id_cracha="", baia=0, detalhe="", horario_dispositivo=None):
    """Grava um evento enviado pela fechadura. Se o cracha (id_cracha) for a tag RFID de um
    professor cadastrado, o evento fica vinculado a ele."""
    tipo = str(tipo or "").strip().lower()
    if tipo not in TIPOS_ACESSO:
        return False, f"Tipo de evento desconhecido: '{tipo}'."
    try:
        baia = int(baia or 0)
    except (TypeError, ValueError):
        baia = 0
    cortar = lambda v: str(v or "").strip()[:200]
    usuario, id_cracha, detalhe = cortar(usuario), cortar(id_cracha), cortar(detalhe)
    horario = cortar(horario_dispositivo) or None
    recebido = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with conectar() as con:
        prof = None
        if id_cracha:
            prof = con.execute("SELECT id FROM professores WHERE tag_rfid = ?", (id_cracha,)).fetchone()
        con.execute(
            """INSERT INTO acessos_armario
               (tipo, usuario, id_cracha, professor_id, baia, detalhe, horario_dispositivo, recebido_em)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (tipo, usuario, id_cracha, prof["id"] if prof else None, baia, detalhe, horario, recebido))
        con.execute("""DELETE FROM acessos_armario WHERE id <
                       (SELECT MIN(id) FROM (SELECT id FROM acessos_armario ORDER BY id DESC LIMIT 5000) AS ult)""")
    return True, "Acesso registrado."


# ------------------------------------------------------------------
# Exclusao de cadastros
# ------------------------------------------------------------------
def _plural(n, singular, plural):
    return f"{n} {singular if n == 1 else plural}"


def excluir_professor(prof_id, forcar=False):
    """Retorna (ok, msg) ou (False, msg, True) quando precisa de confirmacao."""
    with conectar() as con:
        prof = con.execute("SELECT * FROM professores WHERE id = ?", (prof_id,)).fetchone()
        if not prof:
            return False, "Professor nao encontrado."
        if con.execute("SELECT 1 FROM emprestimos WHERE professor_id = ? AND devolucao IS NULL",
                       (prof_id,)).fetchone():
            return False, (f"{prof['nome']} esta com um tablet emprestado. "
                           "Registre a devolucao antes de excluir.")

        n_emp = con.execute("SELECT COUNT(*) FROM emprestimos WHERE professor_id = ?", (prof_id,)).fetchone()[0]
        n_res = con.execute("SELECT COUNT(*) FROM reservas WHERE professor_id = ?", (prof_id,)).fetchone()[0]
        n_obs = con.execute("SELECT COUNT(*) FROM observacoes WHERE professor_id = ?", (prof_id,)).fetchone()[0]

        if (n_emp or n_res) and not forcar:
            return False, (f"{prof['nome']} tem {_plural(n_emp, 'emprestimo', 'emprestimos')} no historico e "
                           f"{_plural(n_res, 'reserva', 'reservas')}. Excluir o professor tambem apaga esses registros."), True

        con.execute("DELETE FROM emprestimos WHERE professor_id = ?", (prof_id,))
        con.execute("DELETE FROM reservas WHERE professor_id = ?", (prof_id,))
        con.execute("UPDATE observacoes SET professor_id = NULL WHERE professor_id = ?", (prof_id,))  # fica anonima
        con.execute("DELETE FROM professores WHERE id = ?", (prof_id,))
    return True, f"Professor {prof['nome']} excluido."


def excluir_tablet(tablet_id, forcar=False):
    """Retorna (ok, msg) ou (False, msg, True) quando precisa de confirmacao."""
    with conectar() as con:
        tablet = con.execute("SELECT * FROM tablets WHERE id = ?", (tablet_id,)).fetchone()
        if not tablet:
            return False, "Tablet nao encontrado."
        if tablet["status"] == "emprestado" or con.execute(
                "SELECT 1 FROM emprestimos WHERE tablet_id = ? AND devolucao IS NULL", (tablet_id,)).fetchone():
            return False, (f"O tablet {tablet['codigo']} esta emprestado. "
                           "Registre a devolucao antes de excluir.")

        n_emp = con.execute("SELECT COUNT(*) FROM emprestimos WHERE tablet_id = ?", (tablet_id,)).fetchone()[0]
        n_res = con.execute("SELECT COUNT(*) FROM reservas WHERE tablet_id = ?", (tablet_id,)).fetchone()[0]
        n_obs = con.execute("SELECT COUNT(*) FROM observacoes WHERE tablet_id = ?", (tablet_id,)).fetchone()[0]

        if (n_emp or n_res or n_obs) and not forcar:
            return False, (f"O tablet {tablet['codigo']} tem {_plural(n_emp, 'emprestimo', 'emprestimos')} no historico, "
                           f"{_plural(n_res, 'reserva', 'reservas')} e "
                           f"{_plural(n_obs, 'observacao', 'observacoes')}. Excluir o tablet tambem apaga esses registros."), True

        con.execute("DELETE FROM emprestimos WHERE tablet_id = ?", (tablet_id,))
        con.execute("DELETE FROM reservas WHERE tablet_id = ?", (tablet_id,))
        con.execute("DELETE FROM observacoes WHERE tablet_id = ?", (tablet_id,))
        con.execute("DELETE FROM leituras_bateria WHERE tablet_id = ?", (tablet_id,))
        con.execute("DELETE FROM tablets WHERE id = ?", (tablet_id,))
    return True, f"Tablet {tablet['codigo']} excluido."


# ------------------------------------------------------------------
# Consultas de apoio (usadas para limitar o que cada usuario pode fazer)
# ------------------------------------------------------------------
def professor_por_email(email):
    """Professor cadastrado com esse e-mail (e como a conta de acesso se liga a ele), ou None."""
    with conectar() as con:
        p = con.execute("SELECT id, nome, email, tag_rfid FROM professores WHERE LOWER(email) = ?",
                        (str(email or "").strip().lower(),)).fetchone()
    return dict(p) if p else None


def tag_do_tablet(codigo):
    with conectar() as con:
        t = con.execute("SELECT tag_rfid FROM tablets WHERE codigo = ?", (codigo,)).fetchone()
    return t["tag_rfid"] if t else None


def professor_com_o_tablet(tag_tablet):
    """id do professor que esta com o tablet agora (emprestimo em aberto), ou None."""
    with conectar() as con:
        e = con.execute(
            """SELECT e.professor_id FROM emprestimos e JOIN tablets t ON t.id = e.tablet_id
               WHERE t.tag_rfid = ? AND e.devolucao IS NULL""", (tag_tablet,)).fetchone()
    return e["professor_id"] if e else None


# ------------------------------------------------------------------
# Reservas
# ------------------------------------------------------------------
def reservar(tag_professor, codigo_tablet, inicio, fim):
    return reservar_varios(tag_professor, [codigo_tablet], inicio, fim)


MSG_HORARIO_PASSADO = ("O horario de retirada nao pode ser anterior ao atual. Use o horario de agora ou, de preferencia, "
                       "alguns minutos a frente (por exemplo, 3 minutos).")


def _lembrete_ja_dispensado(inicio, agora_dt):
    """Reserva feita com menos de 24 h de antecedencia: a confirmacao ja serve de aviso."""
    return 1 if inicio - agora_dt < timedelta(hours=24) else 0


def reservar_quantidade(tag_professor, quantidade, inicio, fim):
    """Reserva uma QUANTIDADE de tablets (o sistema escolhe quais). Na retirada o professor pode pegar
    qualquer tablet disponivel, entao um tablet com bateria baixa no dia nao atrapalha."""
    try:
        quantidade = int(quantidade)
    except (TypeError, ValueError):
        return False, "Informe a quantidade de tablets."
    if quantidade < 1:
        return False, "A quantidade precisa ser de pelo menos 1 tablet."
    agora_dt = datetime.now()
    if fim <= inicio:
        return False, "O horario final tem que ser depois do inicial."
    if inicio < agora_dt.replace(second=0, microsecond=0):
        return False, MSG_HORARIO_PASSADO
    if inicio > agora_dt + timedelta(days=DIAS_MAX_ANTECEDENCIA):
        return False, f"Reserva muito antecipada (maximo {DIAS_MAX_ANTECEDENCIA} dias)."

    ini, fi = inicio.strftime(FMT_BANCO), fim.strftime(FMT_BANCO)
    hoje = inicio.date() == agora_dt.date()
    with conectar() as con:
        prof = con.execute("SELECT * FROM professores WHERE tag_rfid = ?", (tag_professor,)).fetchone()
        if not prof:
            return False, "Professor nao encontrado."
        livres = []
        for t in con.execute("SELECT * FROM tablets WHERE status <> 'manutencao' AND hardware = 'ok' "
                             "ORDER BY bateria DESC, codigo").fetchall():
            if hoje and t["bateria"] < BATERIA_MINIMA:
                continue    # hoje nao da tempo de recarregar
            if con.execute("""SELECT 1 FROM reservas WHERE tablet_id = ? AND status = 'ativa'
                              AND inicio < ? AND fim > ?""", (t["id"], fi, ini)).fetchone():
                continue
            livres.append(t)
        if len(livres) < quantidade:
            if not livres:
                return False, "Nenhum tablet livre nesse horario."
            return False, f"So ha {_plural(len(livres), 'tablet livre', 'tablets livres')} nesse horario e voce pediu {quantidade}."
        for t in livres[:quantidade]:
            con.execute("INSERT INTO reservas (professor_id, tablet_id, inicio, fim, lembrete_enviado) VALUES (?, ?, ?, ?, ?)",
                        (prof["id"], t["id"], ini, fi, _lembrete_ja_dispensado(inicio, agora_dt)))

    periodo = f"de {inicio.strftime(FMT_TELA)} ate {fim.strftime(FMT_TELA)}"
    enviar_email(prof["email"], "Reserva confirmada - TabControl",
                 f"Ola {prof['nome']}, {_plural(quantidade, 'tablet foi reservado', 'tablets foram reservados')} {periodo}. "
                 "Na retirada voce pode pegar qualquer tablet disponivel.")
    return True, f"{_plural(quantidade, 'tablet reservado', 'tablets reservados')}."


def reservar_varios(tag_professor, codigos, inicio, fim):
    """Reserva um ou mais tablets de uma vez para o mesmo professor (sem limite de quantidade).
    Tudo ou nada: se algum tablet nao puder ser reservado, nenhum e reservado."""
    codigos = list(dict.fromkeys(str(c).strip() for c in codigos if str(c).strip()))
    if not codigos:
        return False, "Escolha pelo menos um tablet."
    agora_dt = datetime.now()
    if fim <= inicio:
        return False, "O horario final tem que ser depois do inicial."
    if inicio < agora_dt.replace(second=0, microsecond=0):
        return False, MSG_HORARIO_PASSADO
    if inicio > agora_dt + timedelta(days=DIAS_MAX_ANTECEDENCIA):
        return False, f"Reserva muito antecipada (maximo {DIAS_MAX_ANTECEDENCIA} dias)."

    ini, fi = inicio.strftime(FMT_BANCO), fim.strftime(FMT_BANCO)
    with conectar() as con:
        prof = con.execute("SELECT * FROM professores WHERE tag_rfid = ?", (tag_professor,)).fetchone()
        if not prof:
            return False, "Professor nao encontrado."
        problemas, livres = [], []
        for codigo in codigos:
            tablet = con.execute("SELECT * FROM tablets WHERE codigo = ?", (codigo,)).fetchone()
            if not tablet:
                problemas.append((codigo, "Tablet nao encontrado."))
            elif tablet["status"] == "manutencao" or tablet["hardware"] != "ok":
                problemas.append((codigo, "Esse tablet esta em manutencao (defeito registrado)."))
            elif inicio.date() == agora_dt.date() and tablet["bateria"] < BATERIA_MINIMA:
                problemas.append((codigo, f"Bateria baixa ({tablet['bateria']}%): nao da pra reservar para hoje antes de recarregar."))
            elif con.execute(
                    """SELECT 1 FROM reservas
                       WHERE tablet_id = ? AND status = 'ativa' AND inicio < ? AND fim > ?""",
                    (tablet["id"], fi, ini)).fetchone():
                problemas.append((codigo, "Ja existe reserva desse tablet nesse horario."))
            else:
                livres.append(tablet)
        if problemas:
            if len(codigos) == 1:
                return False, problemas[0][1]
            motivos = {}
            for c, m in problemas:   # agrupa os tablets que falharam pelo mesmo motivo
                motivos.setdefault(m, []).append(c)
            return False, "Nenhuma reserva foi feita. " + " ".join(
                f"{m.rstrip('.')} ({', '.join(cs)})." for m, cs in motivos.items())

        for tablet in livres:
            con.execute("INSERT INTO reservas (professor_id, tablet_id, inicio, fim, lembrete_enviado) VALUES (?, ?, ?, ?, ?)",
                        (prof["id"], tablet["id"], ini, fi, _lembrete_ja_dispensado(inicio, agora_dt)))

    periodo = f"de {inicio.strftime(FMT_TELA)} ate {fim.strftime(FMT_TELA)}"
    if len(codigos) == 1:
        texto = f"Ola {prof['nome']}, o tablet {codigos[0]} foi reservado {periodo}."
    else:
        texto = f"Ola {prof['nome']}, os tablets {', '.join(codigos)} foram reservados {periodo}."
    enviar_email(prof["email"], "Reserva confirmada - TabControl", texto)
    return True, "Reserva feita." if len(codigos) == 1 else f"{len(codigos)} reservas feitas."


def cancelar_reserva(reserva_id, tag_professor):
    with conectar() as con:
        prof = con.execute("SELECT * FROM professores WHERE tag_rfid = ?", (tag_professor,)).fetchone()
        if not prof:
            return False, "Professor nao encontrado."
        res = con.execute("SELECT * FROM reservas WHERE id = ? AND status = 'ativa'",
                          (reserva_id,)).fetchone()
        if not res:
            return False, "Reserva ativa nao encontrada."
        if res["professor_id"] != prof["id"]:
            return False, "Essa reserva e de outro professor."
        con.execute("UPDATE reservas SET status = 'cancelada' WHERE id = ?", (reserva_id,))
    return True, "Reserva cancelada."


# ------------------------------------------------------------------
# Retirada e devolucao
# ------------------------------------------------------------------
def retirar(tag_professor, tag_tablet):
    agora_dt = datetime.now()
    limite = (agora_dt + timedelta(minutes=TOLERANCIA_RETIRADA_MIN)).strftime(FMT_BANCO)

    with conectar() as con:
        prof = con.execute("SELECT * FROM professores WHERE tag_rfid = ?", (tag_professor,)).fetchone()
        if not prof:
            return False, "Tag de professor nao cadastrada. Acesso negado."

        tablet = con.execute("SELECT * FROM tablets WHERE tag_rfid = ?", (tag_tablet,)).fetchone()
        if not tablet:
            return False, "Tag de tablet nao cadastrada."

        if tablet["status"] == "emprestado":
            return False, "Esse tablet ja esta emprestado."
        if tablet["status"] == "manutencao" or tablet["hardware"] != "ok":
            return False, "Tablet com problema de hardware / em manutencao."
        if tablet["bateria"] < BATERIA_MINIMA:
            return False, (f"Emprestimo bloqueado: bateria em {tablet['bateria']}% "
                           f"(minimo {BATERIA_MINIMA}%).")

        # tem reserva de outra pessoa valendo agora?
        reserva = con.execute(
            """SELECT * FROM reservas
               WHERE tablet_id = ? AND status = 'ativa' AND inicio <= ? AND fim >= ?""",
            (tablet["id"], limite, agora_dt.strftime(FMT_BANCO))).fetchone()
        if reserva and reserva["professor_id"] != prof["id"]:
            return False, "Tablet reservado por outro professor nesse horario."
        if reserva:
            con.execute("UPDATE reservas SET status = 'concluida' WHERE id = ?", (reserva["id"],))
        else:
            # reservou por quantidade: este tablet cobre uma das reservas pendentes dele (libera o tablet provisorio)
            pendente = con.execute(
                """SELECT id FROM reservas WHERE professor_id = ? AND status = 'ativa'
                   AND inicio <= ? AND fim >= ? ORDER BY inicio, id""",
                (prof["id"], limite, agora_dt.strftime(FMT_BANCO))).fetchone()
            if pendente:
                con.execute("UPDATE reservas SET status = 'concluida', tablet_id = ? WHERE id = ?",
                            (tablet["id"], pendente["id"]))

        con.execute(
            """INSERT INTO emprestimos (professor_id, tablet_id, retirada, bateria_retirada)
               VALUES (?, ?, ?, ?)""",
            (prof["id"], tablet["id"], agora(), tablet["bateria"]))
        con.execute("UPDATE tablets SET status = 'emprestado' WHERE id = ?", (tablet["id"],))

    enviar_email(prof["email"], "Retirada de tablet - TabControl",
                 f"Ola {prof['nome']}, voce retirou o tablet {tablet['codigo']} "
                 f"em {agora_dt.strftime(FMT_TELA)} (bateria {tablet['bateria']}%).")
    return True, f"Liberado! {prof['nome']} retirou o {tablet['codigo']}. (fechadura aberta)"


def devolver(tag_tablet, bateria_atual, hardware="ok"):
    with conectar() as con:
        tablet = con.execute("SELECT * FROM tablets WHERE tag_rfid = ?", (tag_tablet,)).fetchone()
        if not tablet:
            return False, "Tag de tablet nao cadastrada."

        emp = con.execute(
            """SELECT e.*, p.nome, p.email FROM emprestimos e
               JOIN professores p ON p.id = e.professor_id
               WHERE e.tablet_id = ? AND e.devolucao IS NULL""", (tablet["id"],)).fetchone()
        if not emp:
            return False, "Nao tem emprestimo em aberto pra esse tablet."

        if tablet["hardware"] != "ok":
            hardware = "defeito"  # defeito registrado durante o emprestimo continua valendo
        novo_status = "disponivel" if hardware == "ok" else "manutencao"
        con.execute("UPDATE emprestimos SET devolucao = ?, bateria_devolucao = ? WHERE id = ?",
                    (agora(), bateria_atual, emp["id"]))
        con.execute("UPDATE tablets SET status = ?, bateria = ?, hardware = ? WHERE id = ?",
                    (novo_status, bateria_atual, hardware, tablet["id"]))

    enviar_email(emp["email"], "Devolucao registrada - TabControl",
                 f"Ola {emp['nome']}, a devolucao do tablet {tablet['codigo']} foi registrada.")

    if EMAIL_ADMIN and (hardware != "ok" or bateria_atual < BATERIA_MINIMA):
        enviar_email(EMAIL_ADMIN, f"Atencao: tablet {tablet['codigo']}",
                     f"Devolvido com bateria {bateria_atual}% e hardware '{hardware}'. "
                     f"Ultimo usuario: {emp['nome']}.")
    return True, f"Devolucao do {tablet['codigo']} registrada."


# ------------------------------------------------------------------
# Observacoes / reclamacoes
# ------------------------------------------------------------------
def registrar_observacao(codigo_tablet, tag_professor, texto, defeito=False):
    """Se 'defeito' for True, o tablet fica bloqueado (retirada e reserva) e vai pra manutencao."""
    texto = texto.strip()
    if not texto:
        return False, "Descreva o que aconteceu."
    with conectar() as con:
        tablet = con.execute("SELECT * FROM tablets WHERE codigo = ?", (codigo_tablet,)).fetchone()
        if not tablet:
            return False, "Tablet nao encontrado."
        prof = con.execute("SELECT id FROM professores WHERE tag_rfid = ?", (tag_professor,)).fetchone()
        con.execute("""INSERT INTO observacoes (tablet_id, professor_id, data, texto, tipo)
                       VALUES (?, ?, ?, ?, ?)""",
                    (tablet["id"], prof["id"] if prof else None, agora(), texto,
                     "defeito" if defeito else "observacao"))
        if defeito:
            # emprestado continua emprestado; vai pra manutencao quando for devolvido
            novo_status = "manutencao" if tablet["status"] == "disponivel" else tablet["status"]
            con.execute("UPDATE tablets SET hardware = 'defeito', status = ? WHERE id = ?",
                        (novo_status, tablet["id"]))

    if not defeito:
        return True, "Observacao registrada."

    enviar_email(EMAIL_ADMIN, f"Defeito registrado: tablet {codigo_tablet}", texto)
    if tablet["status"] == "emprestado":
        return True, (f"Defeito registrado. O {codigo_tablet} esta emprestado e vai para "
                      "manutencao assim que for devolvido.")
    return True, f"Defeito registrado. O {codigo_tablet} foi bloqueado e enviado para manutencao."


# ------------------------------------------------------------------
# Consultas
# ------------------------------------------------------------------
def mostrar_tablets():
    with conectar() as con:
        linhas = con.execute("SELECT * FROM tablets ORDER BY codigo").fetchall()
    print(f"\n{'CODIGO':<10}{'TAG':<12}{'BATERIA':<10}{'HARDWARE':<10}STATUS")
    print("-" * 52)
    for t in linhas:
        alerta = "  <- bateria baixa" if t["bateria"] < BATERIA_MINIMA else ""
        print(f"{t['codigo']:<10}{t['tag_rfid']:<12}{str(t['bateria']) + '%':<10}"
              f"{t['hardware']:<10}{t['status']}{alerta}")


def mostrar_professores():
    with conectar() as con:
        linhas = con.execute("SELECT * FROM professores ORDER BY nome").fetchall()
    print(f"\n{'NOME':<25}{'EMAIL':<30}TAG")
    print("-" * 65)
    for p in linhas:
        print(f"{p['nome']:<25}{p['email']:<30}{p['tag_rfid']}")


def mostrar_reservas():
    with conectar() as con:
        linhas = con.execute(
            """SELECT r.id, p.nome, t.codigo, r.inicio, r.fim, r.status
               FROM reservas r
               JOIN professores p ON p.id = r.professor_id
               JOIN tablets t ON t.id = r.tablet_id
               ORDER BY r.inicio""").fetchall()
    print(f"\n{'ID':<5}{'PROFESSOR':<22}{'TABLET':<10}{'INICIO':<18}{'FIM':<18}STATUS")
    print("-" * 80)
    for r in linhas:
        print(f"{r['id']:<5}{r['nome']:<22}{r['codigo']:<10}"
              f"{para_tela(r['inicio']):<18}{para_tela(r['fim']):<18}{r['status']}")


def mostrar_historico():
    with conectar() as con:
        linhas = con.execute(
            """SELECT p.nome, t.codigo, e.retirada, e.devolucao,
                      e.bateria_retirada, e.bateria_devolucao
               FROM emprestimos e
               JOIN professores p ON p.id = e.professor_id
               JOIN tablets t ON t.id = e.tablet_id
               ORDER BY e.retirada DESC""").fetchall()
    print(f"\n{'PROFESSOR':<22}{'TABLET':<10}{'RETIRADA':<18}{'DEVOLUCAO':<18}BATERIA (ret > dev)")
    print("-" * 85)
    for h in linhas:
        dev_bat = f"{h['bateria_devolucao']}%" if h["bateria_devolucao"] is not None else "-"
        print(f"{h['nome']:<22}{h['codigo']:<10}{para_tela(h['retirada']):<18}"
              f"{para_tela(h['devolucao']):<18}{h['bateria_retirada']}% > {dev_bat}")


def mostrar_observacoes():
    with conectar() as con:
        linhas = con.execute(
            """SELECT o.data, t.codigo, COALESCE(p.nome, '-') AS nome, o.texto
               FROM observacoes o
               JOIN tablets t ON t.id = o.tablet_id
               LEFT JOIN professores p ON p.id = o.professor_id
               ORDER BY o.data DESC""").fetchall()
    print()
    for o in linhas:
        print(f"[{para_tela(o['data'])}] {o['codigo']} ({o['nome']}): {o['texto']}")
    if not linhas:
        print("Nenhuma observacao registrada.")


# ------------------------------------------------------------------
# Alertas de reserva (nao retirada / devolucao atrasada)
# ------------------------------------------------------------------
def _destinos_coordenacao():
    """Quem recebe os avisos da coordenacao: EMAIL_ALERTAS (.env) ou as contas de administracao/orientacao."""
    fixos = [e.strip() for e in os.getenv("EMAIL_ALERTAS", "").replace(";", ",").split(",") if e.strip()]
    if fixos:
        return fixos
    try:
        with conectar() as con:
            linhas = con.execute("SELECT email FROM usuarios WHERE papel IN ('admin', 'orientacao')").fetchall()
        return [l["email"] for l in linhas if l["email"] and not l["email"].endswith(".local")]
    except Exception:
        return []


def _aviso_html(titulo, texto):
    return emailer.html_email(titulo, [texto], rodape="Aviso automático do TabControl - Centro WEG.")


def _registrar_alerta(con, tipo, r, mensagem):
    """Grava o alerta uma unica vez por (tipo, reserva). Devolve True se for novo.
    Confere antes de inserir (no PostgreSQL um erro de chave duplicada anularia a transacao inteira)."""
    if con.execute("SELECT 1 FROM alertas WHERE tipo = ? AND reserva_id = ?", (tipo, r["id"])).fetchone():
        return False
    con.execute("""INSERT INTO alertas (tipo, reserva_id, professor_id, tablet_id, mensagem, criado_em)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (tipo, r["id"], r["professor_id"], r["tablet_id"], mensagem, agora()))
    return True


_trava_alertas = threading.Lock()   # a rotina de fundo e a tela nao rodam a verificacao ao mesmo tempo


def verificar_alertas():
    with _trava_alertas:
        return _verificar_alertas()


def _verificar_alertas():
    """Procura reservas problematicas, cria os alertas novos e envia os e-mails. Pode rodar quantas vezes quiser.
    Reservas feitas juntas (mesmo professor, inicio e fim) geram um unico alerta."""
    agora_dt = datetime.now()
    limite_ret = (agora_dt - timedelta(minutes=ATRASO_RETIRADA_MIN)).strftime(FMT_BANCO)
    limite_dev = (agora_dt - timedelta(minutes=ATRASO_DEVOLUCAO_MIN)).strftime(FMT_BANCO)
    agora_s = agora_dt.strftime(FMT_BANCO)
    rep = ("(SELECT MIN(x.id) FROM reservas x WHERE x.professor_id = r.professor_id "
           "AND x.inicio = r.inicio AND x.fim = r.fim)")
    novos = []
    lembretes = []

    def grupos(linhas):
        g = {}
        for r in linhas:
            g.setdefault(r["rep"], []).append(r)
        return g

    with conectar() as con:
        # 1) reserva ativa cujo horario ja comecou ha mais de X min e ninguem retirou
        pend = con.execute(f"""SELECT r.id, {rep} AS rep, r.professor_id, r.tablet_id, r.inicio, r.fim, p.nome, p.email
                               FROM reservas r JOIN professores p ON p.id = r.professor_id
                               WHERE r.status = 'ativa' AND (r.inicio <= ? OR r.fim <= ?)""",
                           (limite_ret, agora_s)).fetchall()
        for rid, itens in grupos(pend).items():
            r, n = itens[0], len(itens)
            msg = (f"{r['nome']} reservou {_plural(n, 'tablet', 'tablets')} para {para_tela(r['inicio'])} "
                   f"e ainda não retirou (reserva até {para_tela(r['fim'])}).")
            if _registrar_alerta(con, "nao_retirada", {"id": rid, "professor_id": r["professor_id"],
                                                       "tablet_id": r["tablet_id"]}, msg):
                novos.append(("nao_retirada", r, msg))
        # lembrete: faltam 24 h ou menos para a retirada e o professor ainda nao foi avisado
        em_24h = (agora_dt + timedelta(hours=24)).strftime(FMT_BANCO)
        aviso = con.execute(f"""SELECT r.id, {rep} AS rep, r.inicio, r.fim, p.nome, p.email
                                FROM reservas r JOIN professores p ON p.id = r.professor_id
                                WHERE r.status = 'ativa' AND r.lembrete_enviado = 0
                                  AND r.inicio > ? AND r.inicio <= ?""", (agora_s, em_24h)).fetchall()
        for rid, itens in grupos(aviso).items():
            lembretes.append((itens[0], len(itens)))
            for i in itens:
                con.execute("UPDATE reservas SET lembrete_enviado = 1 WHERE id = ?", (i["id"],))
        # reserva que terminou sem retirada: expira (libera o horario)
        con.execute("UPDATE reservas SET status = 'expirada' WHERE status = 'ativa' AND fim < ?", (agora_s,))
        # 2) tablet retirado numa reserva e nao devolvido depois do fim
        dev = con.execute(f"""SELECT DISTINCT r.id, {rep} AS rep, r.professor_id, r.tablet_id, r.inicio, r.fim,
                                     p.nome, p.email, t.codigo
                              FROM reservas r JOIN professores p ON p.id = r.professor_id
                              JOIN tablets t ON t.id = r.tablet_id
                              JOIN emprestimos e ON e.professor_id = r.professor_id AND e.tablet_id = r.tablet_id
                              WHERE r.status = 'concluida' AND e.devolucao IS NULL
                                AND e.retirada <= r.fim AND r.fim <= ?""", (limite_dev,)).fetchall()
        for rid, itens in grupos(dev).items():
            r, n = itens[0], len(itens)
            codigos = ", ".join(sorted(i["codigo"] for i in itens))
            msg = (f"{r['nome']} ainda não devolveu {_plural(n, 'tablet', 'tablets')} ({codigos}); "
                   f"devolução prevista para {para_tela(r['fim'])}.")
            r = dict(r, codigos=codigos, n=n)
            if _registrar_alerta(con, "devolucao_atrasada", {"id": rid, "professor_id": r["professor_id"],
                                                             "tablet_id": r["tablet_id"]}, msg):
                novos.append(("devolucao_atrasada", r, msg))
        # 3) resolve sozinho o que ja foi sanado
        con.execute("""UPDATE alertas SET resolvido = 1 WHERE resolvido = 0 AND tipo = 'nao_retirada'
                       AND NOT EXISTS (SELECT 1 FROM reservas x JOIN reservas g ON g.id = alertas.reserva_id
                                       WHERE x.professor_id = g.professor_id AND x.inicio = g.inicio
                                         AND x.fim = g.fim AND x.status = 'ativa')""")
        con.execute("""UPDATE alertas SET resolvido = 1 WHERE resolvido = 0 AND tipo = 'devolucao_atrasada'
                       AND NOT EXISTS (SELECT 1 FROM reservas x JOIN reservas g ON g.id = alertas.reserva_id
                                       JOIN emprestimos e ON e.professor_id = x.professor_id AND e.tablet_id = x.tablet_id
                                       WHERE x.professor_id = g.professor_id AND x.inicio = g.inicio
                                         AND x.fim = g.fim AND x.status = 'concluida' AND e.devolucao IS NULL)""")
    for r, n in lembretes:
        assunto = "Lembrete de reserva - TabControl"
        texto = (f"Olá {r['nome']}, lembrete: sua reserva de {_plural(n, 'tablet', 'tablets')} está agendada: "
                 f"de {para_tela(r['inicio'])} até {para_tela(r['fim'])}. "
                 "Retire no horário reservado e, se não precisar mais, cancele no TabControl para liberar os tablets.")
        enviar_email(r["email"], assunto, texto, _aviso_html(assunto, texto))
    if novos:
        coordenacao = _destinos_coordenacao()
        for tipo, r, msg in novos:
            if tipo == "nao_retirada":
                assunto = "Reserva não retirada"
                para_prof = (f"Olá {r['nome']}, sua reserva de tablets para {para_tela(r['inicio'])} "
                             f"ainda não foi retirada. Se não precisar mais, cancele no TabControl para liberar os tablets.")
            else:
                assunto = "Devolução pendente"
                para_prof = (f"Olá {r['nome']}, o prazo de devolução ({para_tela(r['fim'])}) terminou e "
                             f"{'ainda falta devolver: ' + r['codigos'] if r['n'] > 1 else 'o tablet ' + r['codigos'] + ' ainda não foi devolvido'}. "
                             "Por favor, devolva ao armário.")
            enviar_email(r["email"], assunto, para_prof, _aviso_html(assunto, para_prof))
            for d in coordenacao:
                if d.lower() != str(r["email"]).lower():
                    enviar_email(d, assunto, msg, _aviso_html(assunto, msg))
    return len(novos)


def listar_alertas(papel, prof_id, limite=200):
    """Alertas visiveis ao papel: administracao e orientacao veem todos; professor so os proprios."""
    sql = """SELECT a.id, a.tipo, a.mensagem, a.criado_em, a.resolvido, a.professor_id,
                    p.nome AS professor, t.codigo AS tablet
             FROM alertas a LEFT JOIN professores p ON p.id = a.professor_id
             LEFT JOIN tablets t ON t.id = a.tablet_id"""
    params = ()
    if papel not in ("admin", "orientacao"):
        if not prof_id:
            return []
        sql += " WHERE a.professor_id = ?"
        params = (prof_id,)
    sql += f" ORDER BY a.resolvido, a.id DESC LIMIT {int(limite)}"
    with conectar() as con:
        linhas = [dict(l) for l in con.execute(sql, params).fetchall()]
    for l in linhas:
        l["meu"] = prof_id is not None and l.pop("professor_id") == prof_id
    return linhas


def dispensar_alerta(alerta_id, papel, prof_id):
    with conectar() as con:
        a = con.execute("SELECT professor_id FROM alertas WHERE id = ?", (alerta_id,)).fetchone()
        if not a:
            return False, "Alerta não encontrado."
        if papel not in ("admin", "orientacao") and (not prof_id or a["professor_id"] != prof_id):
            return False, "Você só pode dispensar os próprios alertas."
        con.execute("UPDATE alertas SET resolvido = 1 WHERE id = ?", (alerta_id,))
    return True, "Alerta dispensado."


def contar_alertas(papel, prof_id):
    return sum(1 for a in listar_alertas(papel, prof_id) if not a["resolvido"])


# ------------------------------------------------------------------
# Menu
# ------------------------------------------------------------------
def resposta(resultado):
    ok, msg = resultado
    print(("\n[OK] " if ok else "\n[ERRO] ") + msg)


def pedir_inteiro(msg):
    try:
        return int(input(msg).strip())
    except ValueError:
        return None


def menu():
    opcoes = """
===== TabControl =====
 1  - Retirar tablet (RFID)
 2  - Devolver tablet
 3  - Reservar horario
 4  - Cancelar reserva
 5  - Listar tablets
 6  - Listar reservas
 7  - Historico de retiradas/devolucoes
 8  - Cadastrar professor
 9  - Cadastrar tablet
10  - Atualizar bateria/hardware (simula ESP32)
11  - Registrar observacao/reclamacao
12  - Ver observacoes
13  - Listar professores
 0  - Sair
"""
    while True:
        print(opcoes)
        op = input("Escolha: ").strip()

        if op == "1":
            tag_p = ler_tag("Aproxime a tag do professor: ")
            tag_t = ler_tag("Aproxime a tag do tablet: ")
            resposta(retirar(tag_p, tag_t))

        elif op == "2":
            tag_t = ler_tag("Aproxime a tag do tablet: ")
            bat = pedir_inteiro("Bateria atual (%): ")
            if bat is None:
                print("\n[ERRO] Bateria invalida.")
                continue
            hw = input("Hardware ok? (s/n): ").strip().lower()
            resposta(devolver(tag_t, bat, "ok" if hw != "n" else "defeito"))

        elif op == "3":
            tag_p = ler_tag("Tag do professor: ")
            codigo = input("Codigo do tablet: ").strip()
            ini = ler_data(input("Inicio (dd/mm/aaaa hh:mm): "))
            fim = ler_data(input("Fim    (dd/mm/aaaa hh:mm): "))
            if not ini or not fim:
                print("\n[ERRO] Data/hora invalida. Use o formato dd/mm/aaaa hh:mm")
                continue
            resposta(reservar(tag_p, codigo, ini, fim))

        elif op == "4":
            rid = pedir_inteiro("ID da reserva: ")
            tag_p = ler_tag("Tag do professor: ")
            if rid is None:
                print("\n[ERRO] ID invalido.")
                continue
            resposta(cancelar_reserva(rid, tag_p))

        elif op == "5":
            mostrar_tablets()
        elif op == "6":
            mostrar_reservas()
        elif op == "7":
            mostrar_historico()

        elif op == "8":
            nome = input("Nome: ").strip()
            email = input("Email: ").strip()
            tag = ler_tag("Tag RFID: ")
            resposta(cadastrar_professor(nome, email, tag))

        elif op == "9":
            codigo = input("Codigo do tablet (ex: TAB-04): ").strip()
            tag = ler_tag("Tag RFID: ")
            resposta(cadastrar_tablet(codigo, tag))

        elif op == "10":
            codigo = input("Codigo do tablet: ").strip()
            bat = pedir_inteiro("Bateria (%): ")
            hw = input("Hardware (ok/defeito): ").strip().lower()
            if bat is None:
                print("\n[ERRO] Bateria invalida.")
                continue
            resposta(atualizar_status_tablet(codigo, bat, hw))

        elif op == "11":
            codigo = input("Codigo do tablet: ").strip()
            tag_p = ler_tag("Tag do professor (Enter pra deixar anonimo): ")
            texto = input("Observacao: ").strip()
            defeito = input("E um defeito que impede o uso? (s/n): ").strip().lower() == "s"
            resposta(registrar_observacao(codigo, tag_p, texto, defeito))

        elif op == "12":
            mostrar_observacoes()
        elif op == "13":
            mostrar_professores()
        elif op == "0":
            print("Ate mais!")
            break
        else:
            print("\nOpcao invalida.")


if __name__ == "__main__":
    criar_tabelas()
    menu()