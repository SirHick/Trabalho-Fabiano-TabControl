"""
TabControl - servidor da interface web.
Usa as funcoes do tabcontrol.py (deixe os dois arquivos + index.html na mesma pasta).
Roda no PyCharm sem instalar nada: execute este arquivo e o navegador abre sozinho.
"""

import hmac
import json
import os
import threading
import time
import webbrowser
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import auth
import emailer
import banco
import tabcontrol as tc

try:  # opcional: so e necessario para receber os eventos da fechadura por MQTT
    import paho.mqtt.client as paho_mqtt
except ImportError:
    paho_mqtt = None

PASTA = os.path.dirname(os.path.abspath(__file__))
os.chdir(PASTA)  # garante que o tabcontrol.db seja sempre o desta pasta
PORTA = int(os.getenv("PORTA", "8000"))

# --- Fechadura (ESP32 / Wokwi) por MQTT -----------------------------
# Use o MESMO topico no codigo do ESP32. O broker hivemq e publico: troque o final por algo so seu.
MQTT_HOST = os.getenv("MQTT_HOST", "broker.hivemq.com")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_TOPICO = os.getenv("MQTT_TOPICO", "tabcontrol/armario-weg-7k2/eventos")
MQTT_WS = os.getenv("MQTT_WS", "") == "1"   # 1 = MQTT sobre WebSocket (use MQTT_PORT=8000) se a rede bloquear 1883

# --- API de bateria -------------------------------------------------
# Quem pode ouvir: "127.0.0.1" = so este PC | "0.0.0.0" = a rede toda (necessario p/ os tablets enviarem)
HOST = os.getenv("TABCONTROL_HOST", "0.0.0.0")
# Token opcional. Se definido, os tablets precisam mandar o cabecalho X-TabControl-Token.
# Ex. (Windows):  set TABCONTROL_BATTERY_TOKEN=minha-senha-123
TOKEN_BATERIA = os.getenv("TABCONTROL_BATTERY_TOKEN", "")


MAX_JSON = 1024 * 1024   # tamanho maximo de um corpo JSON (a foto de perfil tem limite proprio, de 2 MB)

PASTA_STATIC = os.path.join(PASTA, "static")
TIPOS_STATIC = {".png": "image/png", ".svg": "image/svg+xml", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".webp": "image/webp", ".ico": "image/x-icon"}


def consulta(sql):
    with tc.conectar() as con:
        return [dict(linha) for linha in con.execute(sql).fetchall()]


LEITURAS = {
    "tablets": """
        SELECT t.*, (SELECT p.nome FROM emprestimos e
                     JOIN professores p ON p.id = e.professor_id
                     WHERE e.tablet_id = t.id AND e.devolucao IS NULL) AS com,
                    (SELECT e.professor_id FROM emprestimos e
                     WHERE e.tablet_id = t.id AND e.devolucao IS NULL) AS com_id
        FROM tablets t ORDER BY t.codigo""",
    "professores": "SELECT * FROM professores ORDER BY nome",
    "acessos": """
        SELECT a.id, a.tipo, a.baia, a.detalhe, a.id_cracha, a.recebido_em, a.horario_dispositivo,
               COALESCE(p.nome, NULLIF(a.usuario, ''), '—') AS nome,
               (p.id IS NOT NULL) AS cadastrado
        FROM acessos_armario a
        LEFT JOIN professores p ON p.id = a.professor_id
        ORDER BY a.id DESC LIMIT 500""",
    "reservas": """
        SELECT r.id, r.inicio, r.fim, r.status, p.nome, p.tag_rfid AS tag_professor, t.codigo,
               r.professor_id
        FROM reservas r
        JOIN professores p ON p.id = r.professor_id
        JOIN tablets t ON t.id = r.tablet_id
        ORDER BY r.inicio""",
    "historico": """
        SELECT e.id, p.nome, p.email, p.tag_rfid AS tag_professor,
               t.codigo, t.tag_rfid AS tag_tablet,
               e.retirada, e.devolucao, e.bateria_retirada, e.bateria_devolucao
        FROM emprestimos e
        JOIN professores p ON p.id = e.professor_id
        JOIN tablets t ON t.id = e.tablet_id
        ORDER BY e.retirada DESC, e.id DESC""",
    "observacoes": """
        SELECT o.id, o.data, o.tipo, o.resolvido, t.codigo, COALESCE(p.nome, 'Anônimo') AS nome, o.texto
        FROM observacoes o
        JOIN tablets t ON t.id = o.tablet_id
        LEFT JOIN professores p ON p.id = o.professor_id
        ORDER BY o.data DESC""",
}


# ------------------------------------------------------------------
# Papeis: o que cada tipo de conta pode fazer (a verificacao e SEMPRE feita aqui, no servidor)
# ------------------------------------------------------------------
# admin: tudo.
# orientacao: Armario, Reservas, Observacoes, Historico e Acessos (so consulta) e o proprio perfil.
# professor: Armario, Reservas, Observacoes e o proprio perfil.
# Quem nao e admin age sempre em nome proprio e nao ve tags RFID. Atualizar a leitura do tablet
# ("status"), trocar quem retira, cadastros e contas sao exclusivos do administrador.
LE_POR_PAPEL = {
    "professor": {"tablets", "reservas", "observacoes"},
    "orientacao": {"tablets", "reservas", "observacoes", "historico", "acessos"},
}
FAZ_NAO_ADMIN = {"retirar", "devolver", "reservar", "cancelar", "observacao"}   # + perfil, senha, foto, logout


class Negado(Exception):
    pass


def visao_do_professor(nome, linhas, prof):
    """Remove de uma lista o que o professor nao pode ver (tags RFID) e marca o que e dele."""
    meu = prof["id"] if prof else None
    saida = []
    for l in linhas:
        l = dict(l)
        if nome == "tablets":
            l["meu"] = meu is not None and l.pop("com_id", None) == meu
            l["tag_rfid"] = ""
        elif nome == "reservas":
            l["minha"] = meu is not None and l.pop("professor_id", None) == meu
            l["tag_professor"] = ""
        elif nome == "historico":
            l["tag_professor"] = l["tag_tablet"] = ""
        elif nome == "acessos":
            l["id_cracha"] = ''
        saida.append(l)
    return saida


def ajustar_para_professor(nome, d, prof):
    """Forca a acao a valer so para o proprio professor (nunca confia no que o navegador manda)."""
    if not prof:
        raise Negado("Seu e-mail não está cadastrado como professor. Peça à administração para vincular a sua conta.")
    d = dict(d)
    d["tag_professor"] = prof["tag_rfid"]
    if nome in ("retirar", "devolver"):
        d["tag_tablet"] = tc.tag_do_tablet(str(d.get("codigo", "")))
        if not d["tag_tablet"]:
            raise Negado("Tablet não encontrado.")
        if nome == "devolver" and tc.professor_com_o_tablet(d["tag_tablet"]) != prof["id"]:
            raise Negado("Só é possível devolver um tablet que está com você.")
    return d


def receber_bateria(d):
    """Aceita os dois formatos:
       - API antiga (main.py):  {"device_id", "level", "temperature", "voltage", "health", "timestamp"}
       - App Android:           {"codigo", "bateria"}
    device_id / codigo = codigo do tablet cadastrado (ex.: TAB-01)."""
    codigo = str(d.get("codigo") or d.get("device_id") or "").strip()
    nivel = d.get("bateria", d.get("level"))
    if not codigo or nivel is None:
        return False, "Envie o codigo do tablet (codigo/device_id) e a bateria (bateria/level)."
    return tc.registrar_leitura_bateria(
        codigo, nivel,
        temperatura=d.get("temperature", d.get("temperatura")),
        tensao=d.get("voltage", d.get("tensao")),
        saude=d.get("health", d.get("saude")),
        horario_tablet=d.get("timestamp"),
    )


def receber_evento_armario(d):
    """Evento da fechadura: {"ts","tipo","usuario","id","baia","detalhe"}"""
    return tc.registrar_acesso(d.get("tipo"), d.get("usuario"), d.get("id"),
                               d.get("baia"), d.get("detalhe"), d.get("ts"))


def tratar_mensagem_mqtt(payload):
    try:
        d = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else payload)
        if not isinstance(d, dict):
            raise ValueError
    except ValueError:
        print("[MQTT] mensagem ignorada (nao e JSON valido).")
        return False
    ok, msg = receber_evento_armario(d)
    print(f"[MQTT] {d.get('tipo')}: {msg}")
    return ok


def iniciar_mqtt():
    if paho_mqtt is None:
        print("[MQTT] desligado: instale com  pip install paho-mqtt  para receber a fechadura.")
        return
    try:
        cliente = paho_mqtt.Client(paho_mqtt.CallbackAPIVersion.VERSION2,
                                   transport="websockets" if MQTT_WS else "tcp")
    except AttributeError:  # paho-mqtt 1.x
        cliente = paho_mqtt.Client(transport="websockets" if MQTT_WS else "tcp")

    def ao_conectar(c, userdata, flags, rc, *extra):
        print(f"[MQTT] conectado a {MQTT_HOST}:{MQTT_PORT}, ouvindo '{MQTT_TOPICO}'")
        c.subscribe(MQTT_TOPICO)  # assina de novo a cada reconexao

    cliente.on_connect = ao_conectar
    cliente.on_message = lambda c, u, msg: tratar_mensagem_mqtt(msg.payload)
    cliente.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    cliente.loop_start()  # thread propria, reconecta sozinha


def data(texto):
    return datetime.strptime(texto, "%Y-%m-%dT%H:%M")


ACOES = {
    "retirar": lambda d: tc.retirar(d["tag_professor"], d["tag_tablet"]),
    "devolver": lambda d: tc.devolver(d["tag_tablet"], int(d["bateria"]), d["hardware"]),
    "reservar": lambda d: (tc.reservar_quantidade(d["tag_professor"], d["quantidade"], data(d["inicio"]), data(d["fim"]))
                           if "quantidade" in d else
                           tc.reservar_varios(d["tag_professor"], d["codigos"] if isinstance(d.get("codigos"), list)
                                              else [d["codigo"]], data(d["inicio"]), data(d["fim"]))),
    "cancelar": lambda d: tc.cancelar_reserva(int(d["id"]), d["tag_professor"]),
    "professor": lambda d: tc.cadastrar_professor(d["nome"], d["email"], d["tag"]),
    "tablet": lambda d: tc.cadastrar_tablet(d["codigo"], d["tag"]),
    "status": lambda d: tc.atualizar_status_tablet(d["codigo"], int(d["bateria"]), d["hardware"]),
    "observacao": lambda d: tc.registrar_observacao(d["codigo"], d.get("tag_professor", ""), d["texto"], d.get("tipo") == "defeito"),
    "usuario": lambda d: auth.criar_usuario(d["nome"], d["email"], d["senha"], d.get("papel", "professor")),
    "usuario_papel": lambda d: auth.definir_papel(int(d["id"]), d["papel"], d["_uid"]),
    "usuario_senha": lambda d: auth.redefinir_senha(int(d["id"]), d["senha"]),
    "excluir_usuario": lambda d: auth.excluir_usuario(int(d["id"]), d["_uid"]),
    "excluir_professor": lambda d: tc.excluir_professor(int(d["id"]), bool(d.get("forcar"))),
    "excluir_tablet": lambda d: tc.excluir_tablet(int(d["id"]), bool(d.get("forcar"))),
}


class Handler(BaseHTTPRequestHandler):
    def responder(self, conteudo, status=200, tipo="application/json", cabecalhos=()):
        if not isinstance(conteudo, bytes):
            conteudo = json.dumps(conteudo, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", tipo + "; charset=utf-8")
        self.send_header("Content-Length", str(len(conteudo)))
        self.send_header("Cache-Control", "no-store")
        for nome, valor in cabecalhos:
            self.send_header(nome, valor)
        self.end_headers()
        self.wfile.write(conteudo)

    # ---- login e sessao ----
    def token_sessao(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        return cookie["tc_sessao"].value if "tc_sessao" in cookie else ""

    def usuario(self):
        return auth.sessao(self.token_sessao())

    def redirecionar(self, destino):
        self.send_response(302)
        self.send_header("Location", destino)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def pagina(self, arquivo):
        with open(os.path.join(PASTA, arquivo), "rb") as f:
            return self.responder(f.read(), tipo="text/html")

    def arquivo_estatico(self, nome):
        """Serve imagens da pasta static/ (logos). Só aceita nome simples e extensão conhecida."""
        base = os.path.basename(nome)
        tipo = TIPOS_STATIC.get(os.path.splitext(base)[1].lower())
        caminho = os.path.join(PASTA_STATIC, base)
        if base != nome or not tipo or not os.path.isfile(caminho):
            return self.responder({"erro": "nao encontrado"}, 404)
        with open(caminho, "rb") as f:
            corpo = f.read()
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(corpo)

    def entrar(self, d):
        ok, msg, usuario, espera = auth.autenticar(d.get("email"), d.get("senha"), self.client_address[0])
        if not ok:
            return self.responder({"ok": False, "msg": msg, "espera": espera}, 429 if espera else 401)
        cookie = (f"tc_sessao={auth.abrir_sessao(usuario)}; Path=/; HttpOnly; SameSite=Lax; "
                  f"Max-Age={auth.SESSAO_HORAS * 3600}")
        self.responder({"ok": True, "msg": "Bem-vindo(a), " + usuario["nome"] + "."},
                       cabecalhos=[("Set-Cookie", cookie)])

    def base_url(self):
        host = self.headers.get("Host") or f"127.0.0.1:{PORTA}"
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        if proto not in ("http", "https"):
            proto = "http"
        return f"{proto}://{host}"

    def sair(self):
        auth.encerrar_sessao(self.token_sessao())
        self.responder({"ok": True}, cabecalhos=[("Set-Cookie", "tc_sessao=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")])

    def token_ok(self):
        if not TOKEN_BATERIA:
            return True
        enviado = self.headers.get("X-TabControl-Token", "")
        return hmac.compare_digest(enviado.encode(), TOKEN_BATERIA.encode())

    def do_GET(self):
        url = urlsplit(self.path)
        rota = url.path.rstrip("/") or "/"
        if rota == "/redefinir":     # link do e-mail: a propria tela de login mostra o formulario da nova senha
            return self.pagina("login.html")
        if rota == "/login":
            return self.redirecionar("/") if self.usuario() else self.pagina("login.html")
        if rota in ("/", "/index.html"):
            return self.pagina("index.html") if self.usuario() else self.redirecionar("/login")
        if rota.startswith("/static/"):
            return self.arquivo_estatico(rota[len("/static/"):])
        if rota in ("/health", "/api/health"):
            return self.responder({"status": "ok"})
        if rota.startswith("/api/") and not self.usuario():
            return self.responder({"ok": False, "msg": "Sessão expirada. Entre novamente."}, 401)
        conta = self.usuario()
        papel, prof = auth.contexto(conta) if conta else (None, None)   # rotas antigas (/devices, /battery) nao exigem login
        if rota == "/api/me":
            return self.responder(auth.perfil(self.usuario()["id"]))
        if rota == "/api/alertas":
            tc.verificar_alertas()
            return self.responder(tc.listar_alertas(papel, prof["id"] if prof else None))
        if rota == "/api/email/status":
            if papel != "admin":
                return self.responder({"ok": False, "msg": "Acesso restrito à administração."}, 403)
            return self.responder(emailer.status())
        if rota == "/api/foto":
            foto = auth.obter_foto(self.usuario()["id"])
            if not foto:
                return self.responder({"erro": "sem foto"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", foto[0])
            self.send_header("Content-Length", str(len(foto[1])))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.end_headers()
            return self.wfile.write(foto[1])
        if rota == "/api/config":
            return self.responder({"bateria_minima": tc.BATERIA_MINIMA,
                                   "leitura_max_idade_min": tc.LEITURA_MAX_IDADE_MIN,
                                   "atraso_retirada_min": tc.ATRASO_RETIRADA_MIN,
                                   "atraso_devolucao_min": tc.ATRASO_DEVOLUCAO_MIN})
        # ---- rotas no formato da API antiga (main.py), usadas pelo dashboard.py ----
        if rota == "/devices":
            return self.responder(tc.dispositivos_api_antiga())
        p = rota.strip("/").split("/")
        if len(p) == 3 and p[0] == "battery" and p[2] in ("latest", "history"):
            if p[2] == "latest":
                leitura = tc.leituras_api_antiga(p[1], 1)
                if not leitura:
                    return self.responder({"detail": "Dispositivo sem leituras"}, 404)
                return self.responder(leitura[0])
            try:
                limite = min(max(int(parse_qs(url.query).get("limit", ["100"])[0]), 1), 1000)
            except ValueError:
                limite = 100
            return self.responder(tc.leituras_api_antiga(p[1], limite))

        # historico de bateria de um tablet: /api/bateria/TAB-01/historico?limite=50
        partes = rota.strip("/").split("/")
        if len(partes) == 4 and partes[:2] == ["api", "bateria"] and partes[3] == "historico":
            try:
                limite = min(max(int(parse_qs(url.query).get("limite", ["100"])[0]), 1), 1000)
            except ValueError:
                limite = 100
            if papel != "admin":
                return self.responder({"ok": False, "msg": "Acesso restrito à administração."}, 403)
            return self.responder(tc.historico_bateria(partes[2], limite))
        if rota == "/api/usuarios":
            if papel != "admin":
                return self.responder({"ok": False, "msg": "Acesso restrito à administração."}, 403)
            return self.responder(auth.listar_usuarios())
        if rota.startswith("/api/") and rota[5:] in LEITURAS:
            nome = rota[5:]
            if papel != "admin":
                if nome not in LE_POR_PAPEL.get(papel, ()):
                    return self.responder({"ok": False, "msg": "Acesso restrito à administração."}, 403)
                return self.responder(visao_do_professor(nome, consulta(LEITURAS[nome]), prof))
            return self.responder(consulta(LEITURAS[nome]))
        self.responder({"erro": "nao encontrado"}, 404)

    def descartar(self, tamanho):
        """Le e joga fora um corpo grande demais (para a resposta de erro chegar ao navegador)."""
        restante = min(tamanho, 20 * 1024 * 1024)
        while restante > 0:
            lido = self.rfile.read(min(restante, 65536))
            if not lido:
                break
            restante -= len(lido)

    def receber_foto(self, tamanho):
        """POST /api/foto: o corpo e a propria imagem (PNG, JPG, WEBP ou GIF, ate 2 MB)."""
        usuario = self.usuario()
        if not usuario:
            self.descartar(tamanho)
            return self.responder({"ok": False, "msg": "Sessão expirada. Entre novamente."}, 401)
        if tamanho <= 0:
            return self.responder({"ok": False, "msg": "Nenhuma imagem enviada."}, 400)
        if tamanho > auth.FOTO_MAX_BYTES:
            self.descartar(tamanho)
            return self.responder({"ok": False, "msg": "A imagem tem mais de 2 MB. Escolha uma menor."}, 413)
        ok, msg = auth.salvar_foto(usuario["id"], self.rfile.read(tamanho))
        self.responder({"ok": ok, "msg": msg, "perfil": auth.perfil(usuario["id"])}, 200 if ok else 400)

    def do_POST(self):
        rota = urlsplit(self.path).path.rstrip("/")
        try:
            tamanho = int(self.headers.get("Content-Length", 0))
            if rota == "/api/foto":
                return self.receber_foto(tamanho)
            if tamanho > MAX_JSON:
                self.descartar(tamanho)
                return self.responder({"ok": False, "msg": "Requisição grande demais."}, 413)
            dados = json.loads(self.rfile.read(tamanho) or "{}")
            if not isinstance(dados, dict):
                raise ValueError

            # ---- login / logout ----
            if rota == "/api/login":
                return self.entrar(dados)
            if rota == "/api/logout":
                return self.sair()

            # ---- esqueci a senha (sem login): pede o link / define a nova senha ----
            if rota == "/api/esqueci":
                ok, msg = auth.solicitar_redefinicao(dados.get("email"), self.client_address[0], self.base_url())
                return self.responder({"ok": ok, "msg": msg}, 200 if ok else 429)
            if rota == "/api/redefinir/verificar":
                return self.responder({"ok": bool(auth.token_valido(dados.get("token")))})
            if rota == "/api/redefinir":
                ok, msg = auth.redefinir_com_token(dados.get("token"), dados.get("nova"))
                return self.responder({"ok": ok, "msg": msg}, 200 if ok else 400)

            # ---- API de bateria (tablets / app Android) ----
            if rota in ("/api/bateria", "/battery"):
                if not self.token_ok():
                    return self.responder({"ok": False, "msg": "Token invalido."}, 401)
                ok, msg = receber_bateria(dados)
                return self.responder({"ok": ok, "msg": msg, "status": "ok" if ok else "erro"},
                                      201 if ok else 400)

            # ---- evento da fechadura por HTTP (alternativa ao MQTT) ----
            if rota == "/api/acesso":
                if not self.token_ok():
                    return self.responder({"ok": False, "msg": "Token invalido."}, 401)
                ok, msg = receber_evento_armario(dados)
                return self.responder({"ok": ok, "msg": msg}, 201 if ok else 400)

            # ---- acoes da tela web (exigem login) ----
            if not self.usuario():
                return self.responder({"ok": False, "msg": "Sessão expirada. Entre novamente."}, 401)
            papel, prof = auth.contexto(self.usuario())
            if rota == "/api/perfil":
                ok, msg = auth.atualizar_perfil(self.usuario()["id"], dados, papel)
                return self.responder({"ok": ok, "msg": msg, "perfil": auth.perfil(self.usuario()["id"])},
                                      200 if ok else 400)
            if rota == "/api/alerta_dispensar":
                ok, msg = tc.dispensar_alerta(int(dados.get("id")), papel, prof["id"] if prof else None)
                return self.responder({"ok": ok, "msg": msg}, 200 if ok else 403)
            if rota == "/api/email/teste":
                if papel != "admin":
                    return self.responder({"ok": False, "msg": "Acesso restrito à administração."}, 403)
                destino = str(dados.get("destino") or self.usuario()["email"]).strip()
                ok, msg = emailer.enviar_sync(destino, "Teste de e-mail - TabControl",
                                              "Se você recebeu esta mensagem, o envio de e-mails do TabControl está funcionando.",
                                              emailer.html_email("Teste de e-mail", ["Se você recebeu esta mensagem, o envio de e-mails do TabControl está funcionando."]))
                return self.responder({"ok": ok, "msg": msg}, 200 if ok else 400)
            if rota == "/api/foto/remover":
                ok, msg = auth.remover_foto(self.usuario()["id"])
                return self.responder({"ok": ok, "msg": msg, "perfil": auth.perfil(self.usuario()["id"])})
            if rota == "/api/senha":
                ok, msg = auth.trocar_senha(self.usuario()["id"], dados.get("atual"), dados.get("nova"),
                                            self.token_sessao())
                return self.responder({"ok": ok, "msg": msg}, 200 if ok else 400)
            nome = rota[5:]
            if not rota.startswith("/api/") or nome not in ACOES:
                return self.responder({"erro": "nao encontrado"}, 404)
            if papel != "admin":
                if nome not in FAZ_NAO_ADMIN:
                    return self.responder({"ok": False, "msg": "Acesso restrito à administração.", "confirmar": False}, 403)
                dados = ajustar_para_professor(nome, dados, prof)
            dados["_uid"] = self.usuario()["id"]   # quem esta agindo (vem da sessao, nunca do navegador)
            resultado = ACOES[nome](dados)
            ok, msg = resultado[0], resultado[1]
            confirmar = len(resultado) > 2 and resultado[2]  # acao pede confirmacao do usuario
        except Negado as e:
            ok, msg, confirmar = False, str(e), False
        except (KeyError, ValueError, TypeError):
            ok, msg, confirmar = False, "Dados inválidos ou incompletos.", False
        self.responder({"ok": ok, "msg": msg, "confirmar": confirmar})

    def log_message(self, *args):
        pass  # sem poluir o console do PyCharm


def iniciar_alertas(intervalo=60):
    """Verifica reservas atrasadas a cada minuto e dispara os alertas (e-mail + aba Alertas)."""
    def laco():
        while True:
            try:
                tc.verificar_alertas()
            except Exception as e:   # noqa: BLE001 - nunca derrubar o servidor por causa de um alerta
                print("Erro ao verificar alertas:", e)
            time.sleep(intervalo)
    threading.Thread(target=laco, daemon=True).start()


if __name__ == "__main__":
    tc.criar_tabelas()
    auth.criar_tabela()
    auth.garantir_usuario_inicial()
    url = f"http://127.0.0.1:{PORTA}"
    iniciar_mqtt()
    iniciar_alertas()
    servidor = ThreadingHTTPServer((HOST, PORTA), Handler)
    print(f"TabControl rodando em {url}  (Ctrl+C pra parar)")
    print("E-mail:", ("Gmail/SMTP (" + emailer.status()["remetente"] + ")") if emailer.configurado() else "SIMULADO (configure GMAIL_USUARIO e GMAIL_SENHA_APP no .env)")
    print("Banco de dados:", "PostgreSQL" if banco.POSTGRES else "SQLite (arquivo local tabcontrol.db)")
    print(f"API de bateria:  POST http://<IP-DESTE-PC>:{PORTA}/api/bateria"
          f"  ({'com token' if TOKEN_BATERIA else 'SEM token'})")
    webbrowser.open(url)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor encerrado.")