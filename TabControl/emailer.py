"""
Envio de e-mails do TabControl (Gmail ou qualquer servidor SMTP).

Configuracao (no arquivo .env ou em variaveis de ambiente):
    GMAIL_USUARIO=seu.email@gmail.com
    GMAIL_SENHA_APP=abcd efgh ijkl mnop     (senha de app de 16 letras, NAO a senha normal da conta)
Opcional (outro provedor): SMTP_HOST, SMTP_PORTA (587 = STARTTLS, 465 = SSL), SMTP_USUARIO, SMTP_SENHA
    EMAIL_NOME=TabControl                   (nome que aparece como remetente)

Sem configuracao, os e-mails ficam "simulados": aparecem apenas no console do servidor.
"""
import os
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formataddr
from html import escape

import banco  # garante que o .env ja foi lido antes de consultar as variaveis


def _cfg():
    gmail = os.getenv("GMAIL_USUARIO", "").strip()
    host = os.getenv("SMTP_HOST", "").strip() or ("smtp.gmail.com" if gmail else "")
    usuario = os.getenv("SMTP_USUARIO", "").strip() or gmail
    senha = (os.getenv("SMTP_SENHA", "") or os.getenv("GMAIL_SENHA_APP", "")).replace(" ", "")
    porta = int(os.getenv("SMTP_PORTA", "") or 587)
    return {"host": host, "porta": porta, "usuario": usuario, "senha": senha,
            "nome": os.getenv("EMAIL_NOME", "TabControl").strip() or "TabControl"}


def configurado():
    c = _cfg()
    return bool(c["host"] and c["usuario"] and c["senha"])


def status():
    c = _cfg()
    if not configurado():
        return {"configurado": False, "remetente": "", "servidor": "",
                "dica": "Defina GMAIL_USUARIO e GMAIL_SENHA_APP no arquivo .env para enviar e-mails de verdade."}
    return {"configurado": True, "remetente": c["usuario"], "servidor": c["host"], "dica": ""}


def _traduzir(e):
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return ("O Gmail recusou o login. Use uma SENHA DE APP (não a senha normal da conta) e confirme que a "
                "verificação em duas etapas está ativada.")
    if isinstance(e, (smtplib.SMTPConnectError, ConnectionError, TimeoutError, OSError)):
        return "Não consegui conectar ao servidor de e-mail. Verifique a internet e se a rede da escola libera a porta 587."
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "O endereço de destino foi recusado pelo servidor de e-mail."
    return f"Falha ao enviar o e-mail ({e.__class__.__name__}: {e})"


def html_email(titulo, paragrafos, botao=None, rodape=""):
    """Corpo HTML simples (azul WEG). botao = (texto, url)."""
    corpo = "".join(f'<p style="margin:0 0 14px;line-height:1.5">{escape(p)}</p>' for p in paragrafos)
    if botao:
        corpo += (f'<p style="margin:22px 0"><a href="{escape(botao[1], quote=True)}" style="background:#00579e;'
                  f'color:#fff;padding:12px 22px;border-radius:8px;text-decoration:none;font-weight:600;'
                  f'display:inline-block">{escape(botao[0])}</a></p>'
                  f'<p style="margin:0 0 14px;font-size:13px;color:#555">Se o botão não funcionar, copie e cole este '
                  f'endereço no navegador:<br>{escape(botao[1])}</p>')
    if rodape:
        corpo += f'<p style="margin:18px 0 0;font-size:12px;color:#777">{escape(rodape)}</p>'
    return ('<div style="font-family:Segoe UI,Arial,sans-serif;color:#1b2a3a;max-width:560px;margin:auto;'
            'border:1px solid #d9e4ef;border-radius:12px;overflow:hidden">'
            f'<div style="background:#00579e;color:#fff;padding:16px 22px;font-size:18px;font-weight:700">TabControl</div>'
            f'<div style="padding:22px"><h2 style="margin:0 0 14px;font-size:18px;color:#00579e">{escape(titulo)}</h2>'
            f'{corpo}</div></div>')


def enviar_sync(destino, assunto, texto, html=None):
    """Envia agora e devolve (ok, mensagem). Use enviar() para nao travar a tela."""
    destino = str(destino or "").strip()
    if not destino or "@" not in destino:
        return False, "Destinatário inválido."
    if any(ch in destino + assunto for ch in "\r\n"):
        return False, "Cabeçalho inválido."
    c = _cfg()
    if not configurado():
        print(f"\n[EMAIL SIMULADO] para: {destino}\n  assunto: {assunto}\n  {texto}\n")
        return True, "E-mail simulado (Gmail não configurado): veja o console do servidor."
    try:
        msg = EmailMessage()
        msg["From"] = formataddr((c["nome"], c["usuario"]))
        msg["To"] = destino
        msg["Subject"] = assunto
        msg.set_content(texto)
        if html:
            msg.add_alternative(html, subtype="html")
        contexto = ssl.create_default_context()
        if c["porta"] == 465:
            with smtplib.SMTP_SSL(c["host"], c["porta"], timeout=20, context=contexto) as srv:
                srv.login(c["usuario"], c["senha"])
                srv.send_message(msg)
        else:
            with smtplib.SMTP(c["host"], c["porta"], timeout=20) as srv:
                srv.starttls(context=contexto)
                srv.login(c["usuario"], c["senha"])
                srv.send_message(msg)
        return True, "E-mail enviado."
    except Exception as e:   # noqa: BLE001 - qualquer falha vira mensagem amigavel
        erro = _traduzir(e)
        print(f"Nao consegui enviar o e-mail para {destino}: {erro}")
        return False, erro


def enviar(destino, assunto, texto, html=None):
    """Envia em segundo plano (a tela nao espera o Gmail responder)."""
    threading.Thread(target=enviar_sync, args=(destino, assunto, texto, html), daemon=True).start()
