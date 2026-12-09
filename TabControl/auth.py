"""
TabControl - autenticação (login, sessão e limite de tentativas).
Usa só a biblioteca padrão do Python. Deixe este arquivo na mesma pasta do tabcontrol.py.

Uso pelo terminal (dentro da pasta do projeto):
    python auth.py criar email@escola.com.br "Nome Completo"   -> cria um usuário (pede a senha)
    python auth.py senha email@escola.com.br                    -> troca a senha de um usuário
    python auth.py listar                                       -> lista os usuários
"""

import hashlib
import hmac
import os
import secrets
import sys
import time
from datetime import datetime, timedelta
from getpass import getpass

import banco
import emailer
import tabcontrol as tc

ITERACOES = 200_000          # custo do PBKDF2 (quanto maior, mais lento adivinhar a senha)
SESSAO_HORAS = 8             # depois disso o usuário precisa entrar de novo
MAX_TENTATIVAS = 5           # erros seguidos (mesmo e-mail + mesmo IP) antes do bloqueio
JANELA_S = 300               # janela de contagem e duração do bloqueio, em segundos
SENHA_MIN = 8

_sessoes = {}                # token -> {"id", "nome", "email", "expira"}  (some ao reiniciar o servidor)
_falhas = {}                 # (email, ip) -> [instantes dos erros]


def criar_tabela():
    with tc.conectar() as con:
        if not banco.REMOTO:   # no PostgreSQL a tabela usuarios ja e criada em banco.ddl()
            con.execute("""
            CREATE TABLE IF NOT EXISTS usuarios (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                nome       TEXT NOT NULL,
                email      TEXT NOT NULL UNIQUE,
                senha_hash TEXT NOT NULL,
                criado_em  TEXT NOT NULL
            )""")
            con.execute("""
            CREATE TABLE IF NOT EXISTS fotos_usuario (
                usuario_id    INTEGER PRIMARY KEY REFERENCES usuarios(id) ON DELETE CASCADE,
                tipo          TEXT NOT NULL,
                dados         BLOB NOT NULL,
                atualizado_em TEXT NOT NULL
            )""")
        _migrar(con)


# colunas do perfil (adicionadas sem apagar nada em bancos que já existem)
PERFIL_COLUNAS = (
    ("apelido",   "TEXT NOT NULL DEFAULT ''"),
    ("setor",     "TEXT NOT NULL DEFAULT ''"),
    ("avatar",    "INTEGER NOT NULL DEFAULT 0"),
    ("cor",       "TEXT NOT NULL DEFAULT 'weg'"),
    ("tema",      "TEXT NOT NULL DEFAULT 'auto'"),
    ("animacoes", "INTEGER NOT NULL DEFAULT 1"),
    # contas que ja existiam antes dos papeis continuam administradoras (e nao perdem acesso)
    ("papel",     "VARCHAR(20) NOT NULL DEFAULT 'admin'"),
)
PAPEIS = ("admin", "orientacao", "professor")
PAPEL_NOME = {"admin": "Administrador", "orientacao": "Orientação", "professor": "Professor"}
CORES = ("weg", "royal", "marinho", "oceano", "indigo", "ceu")
TEMAS = ("auto", "claro", "escuro")
N_AVATARES = 12


def _migrar(con):
    existentes = banco.colunas(con, "usuarios")
    for nome, ddl in PERFIL_COLUNAS:
        if nome not in existentes:
            con.execute(f"ALTER TABLE usuarios ADD COLUMN {nome} {ddl}")


# ------------------------------------------------------------------
# Senhas
# ------------------------------------------------------------------
def _derivar(senha, sal, iteracoes):
    return hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), sal, iteracoes)


def hash_senha(senha):
    sal = secrets.token_bytes(16)
    return f"pbkdf2${ITERACOES}${sal.hex()}${_derivar(senha, sal, ITERACOES).hex()}"


def conferir_senha(senha, guardado):
    try:
        _, it, sal, esperado = guardado.split("$")
        calculado = _derivar(senha, bytes.fromhex(sal), int(it))
        return hmac.compare_digest(calculado, bytes.fromhex(esperado))
    except (ValueError, AttributeError):
        return False


_HASH_FALSO = hash_senha("senha-que-nao-existe")  # gasta o mesmo tempo quando o e-mail não existe


# ------------------------------------------------------------------
# Usuários
# ------------------------------------------------------------------
def _email(email):
    return str(email or "").strip().lower()


def criar_usuario(nome, email, senha, papel="professor"):
    nome, email = str(nome or "").strip(), _email(email)
    if papel not in PAPEIS:
        return False, "Papel inválido."
    if not nome or "@" not in email:
        return False, "Informe um nome e um e-mail válido."
    if len(senha or "") < SENHA_MIN:
        return False, f"A senha precisa ter pelo menos {SENHA_MIN} caracteres."
    try:
        with tc.conectar() as con:
            if con.execute("SELECT 1 FROM usuarios WHERE LOWER(email) = ?", (email,)).fetchone():
                return False, "Já existe um usuário com esse e-mail."
            con.execute("INSERT INTO usuarios (nome, email, senha_hash, criado_em, papel) VALUES (?, ?, ?, ?, ?)",
                        (nome, email, hash_senha(senha), datetime.now().strftime("%Y-%m-%d %H:%M"), papel))
    except banco.ErroIntegridade as e:
        # nao e o e-mail (ja conferido acima): mostra a causa real no console para diagnostico
        print("Erro de integridade ao criar usuario:", e)
        return False, "Não foi possível criar a conta por um conflito no banco de dados (veja o console do servidor)."
    return True, f"Usuário {nome} criado."


FOTO_MAX_BYTES = 2 * 1024 * 1024   # 2 MB


def _tipo_imagem(b):
    """Identifica o formato pelos primeiros bytes (nao confia no nome nem no tipo enviado)."""
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


def salvar_foto(uid, dados):
    if not dados:
        return False, "Nenhuma imagem enviada."
    if len(dados) > FOTO_MAX_BYTES:
        return False, "A imagem tem mais de 2 MB. Escolha uma menor."
    tipo = _tipo_imagem(dados)
    if not tipo:
        return False, "Formato não aceito. Envie uma imagem PNG, JPG, WEBP ou GIF."
    with tc.conectar() as con:
        con.execute("DELETE FROM fotos_usuario WHERE usuario_id = ?", (uid,))
        con.execute("INSERT INTO fotos_usuario (usuario_id, tipo, dados, atualizado_em) VALUES (?, ?, ?, ?)",
                    (uid, tipo, dados, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    return True, "Foto atualizada."


def obter_foto(uid):
    """(tipo, bytes) da foto do usuario, ou None."""
    with tc.conectar() as con:
        f = con.execute("SELECT tipo, dados FROM fotos_usuario WHERE usuario_id = ?", (uid,)).fetchone()
    return (f["tipo"], bytes(f["dados"])) if f else None


def remover_foto(uid):
    with tc.conectar() as con:
        con.execute("DELETE FROM fotos_usuario WHERE usuario_id = ?", (uid,))
    return True, "Foto removida."


def definir_senha(email, senha):
    if len(senha or "") < SENHA_MIN:
        return False, f"A senha precisa ter pelo menos {SENHA_MIN} caracteres."
    with tc.conectar() as con:
        n = con.execute("UPDATE usuarios SET senha_hash = ? WHERE email = ?",
                        (hash_senha(senha), _email(email))).rowcount
    for t in [t for t, s in _sessoes.items() if s["email"] == _email(email)]:
        _sessoes.pop(t, None)  # derruba as sessões abertas desse usuário
    return (True, "Senha atualizada.") if n else (False, "Usuário não encontrado.")


def perfil(uid):
    """Dados públicos do usuário (nunca inclui a senha)."""
    with tc.conectar() as con:
        u = con.execute("SELECT * FROM usuarios WHERE id = ?", (uid,)).fetchone()
        f = con.execute("SELECT atualizado_em FROM fotos_usuario WHERE usuario_id = ?", (uid,)).fetchone()
    if not u:
        return None
    return {"papel": u["papel"], "professor_vinculado": bool(tc.professor_por_email(u["email"])),
            "foto": bool(f), "foto_v": f["atualizado_em"] if f else "", "nome": u["nome"], "email": u["email"], "apelido": u["apelido"], "setor": u["setor"],
            "avatar": u["avatar"], "cor": u["cor"], "tema": u["tema"], "animacoes": bool(u["animacoes"]),
            "desde": u["criado_em"][:10]}


CAMPOS_SO_ADMIN = ("nome", "setor")   # identificacao: professores nao alteram sozinhos


def atualizar_perfil(uid, d, papel="admin"):
    """Valida e grava só os campos enviados. Retorna (ok, mensagem).
    Quem nao e administrador nao muda nome nem setor (sao ignorados)."""
    if papel != "admin":
        d = {k: v for k, v in d.items() if k not in CAMPOS_SO_ADMIN}
    campos = {}
    if "nome" in d:
        nome = " ".join(str(d["nome"] or "").split())
        if not 2 <= len(nome) <= 80:
            return False, "O nome precisa ter entre 2 e 80 caracteres."
        campos["nome"] = nome
    if "apelido" in d:
        campos["apelido"] = " ".join(str(d["apelido"] or "").split())[:24]
    if "setor" in d:
        campos["setor"] = " ".join(str(d["setor"] or "").split())[:40]
    if "avatar" in d:
        av = int(d["avatar"])
        if not 0 <= av < N_AVATARES:
            return False, "Avatar inválido."
        campos["avatar"] = av
    if "cor" in d:
        if d["cor"] not in CORES:
            return False, "Cor inválida."
        campos["cor"] = d["cor"]
    if "tema" in d:
        if d["tema"] not in TEMAS:
            return False, "Tema inválido."
        campos["tema"] = d["tema"]
    if "animacoes" in d:
        campos["animacoes"] = 1 if d["animacoes"] else 0
    if not campos:
        return False, "Nada para atualizar."
    colunas = ", ".join(f"{c} = ?" for c in campos)   # nomes de colunas vêm só das chaves acima
    with tc.conectar() as con:
        con.execute(f"UPDATE usuarios SET {colunas} WHERE id = ?", (*campos.values(), uid))
    for s in _sessoes.values():
        if s["id"] == uid and "nome" in campos:
            s["nome"] = campos["nome"]
    return True, "Perfil salvo."


def trocar_senha(uid, atual, nova, token_atual=""):
    """Troca a senha conferindo a atual. Derruba as OUTRAS sessões do usuário e mantém esta."""
    with tc.conectar() as con:
        u = con.execute("SELECT email, senha_hash FROM usuarios WHERE id = ?", (uid,)).fetchone()
    if not u or not conferir_senha(str(atual or ""), u["senha_hash"]):
        return False, "A senha atual está incorreta."
    if len(nova or "") < SENHA_MIN:
        return False, f"A nova senha precisa ter pelo menos {SENHA_MIN} caracteres."
    if nova == atual:
        return False, "A nova senha deve ser diferente da atual."
    ok, msg = definir_senha(u["email"], nova)
    if ok and token_atual:   # definir_senha derruba todas; recria só a sessão de quem trocou
        _sessoes[token_atual] = {"id": uid, "nome": perfil(uid)["nome"], "email": u["email"],
                                 "expira": time.time() + SESSAO_HORAS * 3600}
    return ok, "Senha alterada. Outros dispositivos foram desconectados." if ok else msg


def garantir_usuario_inicial():
    """Na primeira execução (nenhum usuário), cria o administrador com uma senha aleatória
    e mostra essa senha UMA vez no console."""
    with tc.conectar() as con:
        if con.execute("SELECT 1 FROM usuarios LIMIT 1").fetchone():
            return
    email, senha = "admin@tabcontrol.local", secrets.token_urlsafe(9)
    criar_usuario("Administração", email, senha, "admin")
    print("=" * 60)
    print("Primeiro acesso: usuário criado.")
    print(f"  e-mail: {email}")
    print(f"  senha:  {senha}")
    print("Anote agora: esta senha não será mostrada de novo.")
    print("Para trocar:  python auth.py senha " + email)
    print("=" * 60)


# ------------------------------------------------------------------
# Login e sessão
# ------------------------------------------------------------------
def _recentes(chave):
    agora = time.time()
    lista = [t for t in _falhas.get(chave, []) if agora - t < JANELA_S]
    if lista:
        _falhas[chave] = lista
    else:
        _falhas.pop(chave, None)
    return lista


def autenticar(email, senha, ip=""):
    """Retorna (ok, mensagem, usuario, segundos_de_espera)."""
    email, senha = _email(email), str(senha or "")
    if not email or not senha:
        return False, "Informe o e-mail e a senha.", None, 0
    chave = (email, ip)
    falhas = _recentes(chave)
    if len(falhas) >= MAX_TENTATIVAS:
        espera = max(1, int(JANELA_S - (time.time() - falhas[0])))
        return False, "Muitas tentativas. Aguarde para tentar de novo.", None, espera

    with tc.conectar() as con:
        linha = con.execute("SELECT * FROM usuarios WHERE email = ?", (email,)).fetchone()
    ok = conferir_senha(senha, linha["senha_hash"] if linha else _HASH_FALSO)
    if not (ok and linha):
        _falhas.setdefault(chave, []).append(time.time())
        # mesma mensagem para e-mail inexistente e senha errada (não revela quais e-mails existem)
        return False, "E-mail ou senha incorretos.", None, 0
    _falhas.pop(chave, None)
    return True, "ok", dict(linha), 0


# ------------------------------------------------------------------
# Papeis e contas (gerenciadas por administradores)
# ------------------------------------------------------------------
CACHE_PAPEL_S = 10   # o papel e relido do banco a cada 10 s (mudancas valem quase na hora)


def contexto(s):
    """Papel atual e professor vinculado (pelo e-mail) da sessao `s`."""
    agora_t = time.time()
    if agora_t - s.get("_em", 0) > CACHE_PAPEL_S:
        with tc.conectar() as con:
            u = con.execute("SELECT papel, email FROM usuarios WHERE id = ?", (s["id"],)).fetchone()
        s["_papel"] = u["papel"] if u else None
        s["_prof"] = tc.professor_por_email(u["email"]) if u else None
        s["_em"] = agora_t
    return s["_papel"], s["_prof"]


def _derrubar_sessoes(uid):
    for t in [t for t, s in _sessoes.items() if s["id"] == uid]:
        _sessoes.pop(t, None)


def listar_usuarios():
    with tc.conectar() as con:
        linhas = con.execute(
            """SELECT u.id, u.nome, u.email, u.papel, u.criado_em,
                      (SELECT COUNT(*) FROM professores p WHERE LOWER(p.email) = LOWER(u.email)) AS vinculado
               FROM usuarios u ORDER BY u.nome""").fetchall()
    return [dict(l) for l in linhas]


def _n_admins(con):
    return con.execute("SELECT COUNT(*) FROM usuarios WHERE papel = 'admin'").fetchone()[0]


def definir_papel(uid, papel, quem):
    if papel not in PAPEIS:
        return False, "Papel inválido."
    with tc.conectar() as con:
        u = con.execute("SELECT papel FROM usuarios WHERE id = ?", (uid,)).fetchone()
        if not u:
            return False, "Usuário não encontrado."
        if u["papel"] == "admin" and papel != "admin" and (uid == quem or _n_admins(con) <= 1):
            return False, "Não é possível tirar o acesso de administrador de si mesmo nem do único administrador."
        con.execute("UPDATE usuarios SET papel = ? WHERE id = ?", (papel, uid))
    for s in _sessoes.values():   # a sessao relê o papel na proxima requisicao
        if s["id"] == uid:
            s["_em"] = 0
    return True, "Papel atualizado."


def definir_papel_por_email(email, papel):
    with tc.conectar() as con:
        u = con.execute("SELECT id FROM usuarios WHERE email = ?", (_email(email),)).fetchone()
    return definir_papel(u["id"], papel, quem=None) if u else (False, "Usuário não encontrado.")


def redefinir_senha(uid, nova):
    if len(nova or "") < SENHA_MIN:
        return False, f"A senha precisa ter pelo menos {SENHA_MIN} caracteres."
    with tc.conectar() as con:
        n = con.execute("UPDATE usuarios SET senha_hash = ? WHERE id = ?", (hash_senha(nova), uid)).rowcount
    _derrubar_sessoes(uid)
    return (True, "Senha redefinida. A pessoa foi desconectada.") if n else (False, "Usuário não encontrado.")


# ------------------------------------------------------------------
# Redefinicao de senha por e-mail ("Esqueci minha senha")
# ------------------------------------------------------------------
TOKEN_VALIDADE_MIN = 30      # o link do e-mail vale por este tempo
PEDIDOS_POR_HORA = 3         # por e-mail
PEDIDOS_POR_HORA_IP = 10     # por endereco IP
_pedidos = {}                # chave (email ou ip) -> [instantes]


def _limite_pedidos(chave, maximo):
    agora = time.time()
    lista = [t for t in _pedidos.get(chave, []) if agora - t < 3600]
    if len(lista) >= maximo:
        _pedidos[chave] = lista
        return False
    lista.append(agora)
    _pedidos[chave] = lista
    return True


def _hash_token(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def solicitar_redefinicao(email, ip, base_url):
    """Envia o link de redefinicao. A resposta e sempre a mesma, exista o e-mail ou nao
    (assim ninguem descobre quem tem conta)."""
    resposta = (True, "Se esse e-mail estiver cadastrado, enviamos um link para redefinir a senha. "
                      f"Ele vale por {TOKEN_VALIDADE_MIN} minutos.")
    email = _email(email)
    if "@" not in email:
        return False, "Informe um e-mail válido."
    if not _limite_pedidos(("ip", ip), PEDIDOS_POR_HORA_IP) or not _limite_pedidos(("email", email), PEDIDOS_POR_HORA):
        return False, "Muitos pedidos seguidos. Aguarde um pouco e tente de novo."
    with tc.conectar() as con:
        u = con.execute("SELECT id, nome, email FROM usuarios WHERE LOWER(email) = ?", (email,)).fetchone()
        if not u:
            return resposta
        token = secrets.token_urlsafe(32)
        agora = datetime.now()
        con.execute("UPDATE redefinicoes_senha SET usado = 1 WHERE usuario_id = ? AND usado = 0", (u["id"],))
        con.execute("""INSERT INTO redefinicoes_senha (usuario_id, token_hash, criado_em, expira_em)
                       VALUES (?, ?, ?, ?)""",
                    (u["id"], _hash_token(token), agora.strftime("%Y-%m-%d %H:%M:%S"),
                     (agora + timedelta(minutes=TOKEN_VALIDADE_MIN)).strftime("%Y-%m-%d %H:%M:%S")))
    base = (os.getenv("APP_URL", "").strip() or base_url).rstrip("/")
    link = f"{base}/redefinir?token={token}"
    texto = (f"Olá {u['nome']},\n\nRecebemos um pedido para redefinir a senha do TabControl.\n"
             f"Abra o link abaixo (vale por {TOKEN_VALIDADE_MIN} minutos):\n{link}\n\n"
             "Se não foi você, ignore este e-mail: sua senha continua a mesma.")
    html = emailer.html_email(
        "Redefinição de senha",
        [f"Olá {u['nome']},", "Recebemos um pedido para redefinir a senha do TabControl. "
         f"O link abaixo vale por {TOKEN_VALIDADE_MIN} minutos.",
         "Se não foi você, ignore este e-mail: sua senha continua a mesma."],
        botao=("Criar nova senha", link))
    emailer.enviar(u["email"], "Redefinição de senha - TabControl", texto, html)
    return resposta


def token_valido(token):
    """Devolve o id do usuario dono do token, ou None se invalido/expirado/usado."""
    if not token or len(str(token)) > 200:
        return None
    with tc.conectar() as con:
        r = con.execute("SELECT usuario_id, expira_em, usado FROM redefinicoes_senha WHERE token_hash = ?",
                        (_hash_token(token),)).fetchone()
    if not r or r["usado"] or r["expira_em"] < datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
        return None
    return r["usuario_id"]


def redefinir_com_token(token, nova):
    uid = token_valido(token)
    if not uid:
        return False, "Link inválido ou expirado. Peça um novo em \"Esqueci minha senha\"."
    if len(nova or "") < SENHA_MIN:
        return False, f"A nova senha precisa ter pelo menos {SENHA_MIN} caracteres."
    with tc.conectar() as con:
        con.execute("UPDATE usuarios SET senha_hash = ? WHERE id = ?", (hash_senha(nova), uid))
        con.execute("UPDATE redefinicoes_senha SET usado = 1 WHERE usuario_id = ?", (uid,))
    _derrubar_sessoes(uid)
    return True, "Senha redefinida. Entre com a nova senha."


def excluir_usuario(uid, quem):
    if uid == quem:
        return False, "Você não pode excluir a própria conta."
    with tc.conectar() as con:
        u = con.execute("SELECT papel FROM usuarios WHERE id = ?", (uid,)).fetchone()
        if not u:
            return False, "Usuário não encontrado."
        if u["papel"] == "admin" and _n_admins(con) <= 1:
            return False, "Não é possível excluir o único administrador."
        con.execute("DELETE FROM fotos_usuario WHERE usuario_id = ?", (uid,))
        con.execute("DELETE FROM usuarios WHERE id = ?", (uid,))
    _derrubar_sessoes(uid)
    return True, "Conta excluída."


def abrir_sessao(usuario):
    token = secrets.token_urlsafe(32)
    _sessoes[token] = {"id": usuario["id"], "nome": usuario["nome"], "email": usuario["email"],
                       "expira": time.time() + SESSAO_HORAS * 3600}
    return token


def sessao(token):
    s = _sessoes.get(token or "")
    if not s:
        return None
    if s["expira"] < time.time():
        _sessoes.pop(token, None)
        return None
    return s


def encerrar_sessao(token):
    _sessoes.pop(token or "", None)


# ------------------------------------------------------------------
# Linha de comando
# ------------------------------------------------------------------
def _pedir_senha():
    a = getpass("Senha: ")
    if a != getpass("Repita a senha: "):
        print("As senhas não conferem.")
        sys.exit(1)
    return a


if __name__ == "__main__":
    criar_tabela()
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "criar" and len(sys.argv) >= 4:
        papel = sys.argv[4] if len(sys.argv) >= 5 else "professor"
        print(criar_usuario(sys.argv[3], sys.argv[2], _pedir_senha(), papel)[1])
    elif cmd == "senha" and len(sys.argv) >= 3:
        print(definir_senha(sys.argv[2], _pedir_senha())[1])
    elif cmd == "papel" and len(sys.argv) >= 4:
        print(definir_papel_por_email(sys.argv[2], sys.argv[3])[1])
    elif cmd == "listar":
        with tc.conectar() as con:
            for u in con.execute("SELECT nome, email, papel, criado_em FROM usuarios ORDER BY nome"):
                print(f"{u['nome']}  <{u['email']}>  {u['papel']}  criado em {u['criado_em']}")
    else:
        print(__doc__)
