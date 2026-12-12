"""Painel web "Vitrine Diária": escolher mídia, gerar legenda e publicar ou agendar no Facebook.

Uso no computador (modo local, padrão):
    python my_first_agent/painel.py
Depois abra http://127.0.0.1:8080 no navegador (deixe o terminal aberto).

Na nuvem (Cloud Run, ARMAZENAMENTO=supabase) o painel escuta em 0.0.0.0:$PORT e exige login
(Supabase Auth). Os dados ficam todos no repositorio.py (MySQL + pastas, ou Supabase).

Variáveis do painel:
  PAINEL_PORTA            porta no computador (padrão 8080; no Cloud Run vale a PORT)
  PAINEL_EXIGIR_LOGIN     "1" exige login também no modo local
  PAINEL_SEGREDO_SESSAO   segredo para assinar o cookie de sessão (obrigatório com login)
  PAINEL_EMAILS           opcional: e-mails autorizados, separados por vírgula
  PAINEL_HOSTS            opcional: hosts aceitos com login (ex.: vitrine-xyz.a.run.app)
  SUPABASE_URL, SUPABASE_ANON_KEY   usados para conferir e-mail e senha no Supabase Auth

Usa só a biblioteca padrão do Python (+ requests, já usado pelo projeto) e os módulos do projeto.
"""
import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlencode, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# O agent.py lê as variáveis na importação, então o .env precisa ser carregado antes.
try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(BASE_DIR, ".env"))
except ImportError:
    pass

sys.path.insert(0, BASE_DIR)
import requests  # noqa: E402

import agent  # noqa: E402
import facebook_conexao  # noqa: E402
import repositorio  # noqa: E402

INDEX_HTML = os.path.join(BASE_DIR, "web", "index.html")
LOGIN_HTML = os.path.join(BASE_DIR, "web", "login.html")
INICIO_HTML = os.path.join(BASE_DIR, "web", "inicio.html")  # apresentação pública

COOKIE_SESSAO = "vitrine_sessao"
DURACAO_SESSAO_S = 7 * 24 * 60 * 60
# Bloqueio de login após erros seguidos (por IP). Ajustável no Render/.env.
LIMITE_FALHAS_LOGIN = int(os.getenv("PAINEL_TENTATIVAS_LOGIN", "5"))
JANELA_FALHAS_S = int(float(os.getenv("PAINEL_BLOQUEIO_MINUTOS", "3")) * 60)
LIMITE_JSON_BYTES = 1024 * 1024  # corpo máximo dos pedidos JSON
LIMITE_DESCARTE_BYTES = 64 * 1024 * 1024  # acima disso fecha a conexão em vez de ler o corpo

ROTAS_PUBLICAS_GET = ("/login", "/saude", "/api/sessao", "/conhecer", "/entrar", "/demonstracao", "/api/contato")

# WhatsApp do botão "Chamar no WhatsApp" (só dígitos, com 55 e DDD). Troque no Render/.env.
CONTATO_WHATSAPP_PADRAO = "553491233622"
ROTAS_PUBLICAS_POST = ("/api/login", "/api/sair")

# Último erro da conexão com o Facebook, lido uma vez pela página (não vai na URL).
_erro_conexao: dict = {}

# Falhas de login por IP: {ip: [instantes]} (só em memória; zera ao reiniciar).
_falhas_login: dict[str, list[float]] = {}
_trava_login = threading.Lock()


# ============================================================ configuração

def _env(nome: str) -> str:
    return (os.getenv(nome) or "").strip()


def _lista_env(nome: str) -> list[str]:
    return [x.strip().lower() for x in _env(nome).split(",") if x.strip()]


def login_obrigatorio() -> bool:
    return repositorio.modo() == "supabase" or _env("PAINEL_EXIGIR_LOGIN") == "1"


def _hostname(valor: str) -> str:
    """Só o nome do host, sem porta e sem colchetes (aceita "[::1]:8080")."""
    try:
        return (urlparse("//" + (valor or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


# ============================================================ sessão (cookie assinado)

def _b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).decode("ascii").rstrip("=")


def _de_b64(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def _assinar(parte: str) -> str:
    return hmac.new(_env("PAINEL_SEGREDO_SESSAO").encode("utf-8"), parte.encode("ascii"), hashlib.sha256).hexdigest()


def criar_sessao(email: str) -> str:
    parte = _b64(json.dumps({"email": email, "exp": int(time.time()) + DURACAO_SESSAO_S}).encode("utf-8"))
    return f"{parte}.{_assinar(parte)}"


def ler_sessao(valor: str) -> str | None:
    """E-mail da sessão se o cookie for válido (assinatura, validade e e-mail ainda autorizado)."""
    if not valor or "." not in valor or not _env("PAINEL_SEGREDO_SESSAO"):
        return None
    parte, assinatura = valor.rsplit(".", 1)
    try:
        if not hmac.compare_digest(_assinar(parte), assinatura):
            return None
        dados = json.loads(_de_b64(parte))
        email = str(dados.get("email") or "")
        if not email or float(dados.get("exp", 0)) < time.time():
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    permitidos = _lista_env("PAINEL_EMAILS")
    if permitidos and email.lower() not in permitidos:
        return None
    return email


# ============================================================ limite de tentativas de login

def _falhas_recentes(ip: str) -> int:
    limite = time.time() - JANELA_FALHAS_S
    with _trava_login:
        recentes = [t for t in _falhas_login.get(ip, []) if t > limite]
        if recentes:
            _falhas_login[ip] = recentes
        else:
            _falhas_login.pop(ip, None)
        return len(recentes)


def _registrar_falha(ip: str) -> None:
    with _trava_login:
        _falhas_login.setdefault(ip, []).append(time.time())


# ============================================================ mídias e agendamento

MAX_HORARIOS_DIA = 4


def proximos_horarios(horarios: list[str] | str, quantidade: int) -> list[datetime]:
    """Próximas vagas livres: um post em cada horário escolhido, todo dia, dentro da janela da Meta (10 min a 30 dias).

    Um dia com N horários recebe no máximo N posts agendados. Vagas que já têm post naquele horário
    são puladas. Os horários são do fuso do negócio (repositorio.FUSO), mesmo com o servidor em UTC.
    """
    if isinstance(horarios, str):
        horarios = [horarios]
    tempos = sorted({tuple(int(x) for x in h.split(":")) for h in horarios})
    if not tempos:
        return []
    agora = repositorio.agora()
    por_dia: dict = {}
    for r in repositorio.registros().values():
        if r["status"] == "agendado" and r["data_agendada"]:
            d = r["data_agendada"]
            por_dia.setdefault(d.date(), set()).add((d.hour, d.minute))
    # Conta posts, não só horários diferentes: dois posts às 09:00 ocupam duas vagas.
    contagem: dict = {}
    for r in repositorio.registros().values():
        if r["status"] == "agendado" and r["data_agendada"]:
            contagem[r["data_agendada"].date()] = contagem.get(r["data_agendada"].date(), 0) + 1

    vagas = []
    dia = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    limite = agora + agent.AGENDAMENTO_MAXIMO
    while len(vagas) < quantidade and dia <= limite:
        livres = len(tempos) - contagem.get(dia.date(), 0)
        ocupados = por_dia.get(dia.date(), set())
        for hora, minuto in tempos:
            if livres <= 0 or len(vagas) >= quantidade:
                break
            vaga = dia.replace(hour=hora, minute=minuto)
            if (hora, minuto) in ocupados or vaga > limite:
                continue
            if vaga >= agora + agent.AGENDAMENTO_MINIMO + timedelta(minutes=2):
                vagas.append(vaga)
                livres -= 1
        dia += timedelta(days=1)
    return vagas


def listar_midias() -> list[dict]:
    """Todas as mídias guardadas, com o status registrado no histórico (ordem por nome)."""
    arquivos = repositorio.listar_arquivos()
    registros = repositorio.registros()
    agora = repositorio.agora().replace(tzinfo=None)  # data_agendada é hora do negócio, sem fuso
    midias = []
    for arquivo in sorted(arquivos, key=lambda a: a["nome"]):
        nome = arquivo["nome"]
        reg = registros.get(nome) or {}
        status = reg.get("status") or "nova"
        post_id = reg.get("post_id")
        data_agendada = reg.get("data_agendada")
        if status == "pendente":
            status = "nova"  # só foi sorteada pelo agente, nada foi enviado
        if status == "agendado" and data_agendada and data_agendada <= agora:
            status = "publicado"  # a Meta já publicou na hora marcada
        midias.append(
            {
                "nome": nome,
                "video": nome.lower().endswith(repositorio.EXTENSOES_VIDEO),
                "status": status,
                "post_id": post_id,
                "data_agendada": data_agendada.strftime("%Y-%m-%dT%H:%M") if data_agendada else None,
            }
        )
    return midias


def _horario_valido(horario) -> str | None:
    """"HH:MM" normalizado, ou None se inválido."""
    try:
        hora, minuto = (int(x) for x in str(horario).split(":"))
    except ValueError:
        return None
    if not (0 <= hora <= 23 and 0 <= minuto <= 59):
        return None
    return f"{hora:02d}:{minuto:02d}"


def _proximo_seguro(destino: str) -> str:
    """Só caminhos do próprio painel ("/..."), nunca outro site ("//x", "/\\x", "https://...")."""
    destino = (destino or "").strip()
    if not destino.startswith("/") or destino.startswith("//") or destino.startswith("/\\") or any(c in destino for c in "\r\n"):
        return "/"
    return destino


def _horarios_validos(dados: dict) -> list[str] | None:
    """Lista de "HH:MM" (sem repetir, em ordem) vinda de "horarios" ou do antigo "horario"."""
    brutos = dados.get("horarios")
    if not isinstance(brutos, list):
        brutos = [dados.get("horario", "")]
    lista = []
    for h in brutos:
        ok = _horario_valido(h)
        if not ok:
            return None
        if ok not in lista:
            lista.append(ok)
    if not lista or len(lista) > MAX_HORARIOS_DIA:
        return None
    return sorted(lista)


def horarios_salvos() -> list[str]:
    """Horários guardados. Aceita o formato antigo (um só "horario")."""
    lista = repositorio.ler_config("horarios", None)
    if isinstance(lista, list) and lista:
        return [h for h in (_horario_valido(x) for x in lista) if h]
    antigo = _horario_valido(repositorio.ler_config("horario", "") or "")
    return [antigo] if antigo else []


class _ErroPedido(Exception):
    """Pedido inválido: vira resposta JSON com o código indicado."""

    def __init__(self, mensagem: str, codigo: int = 400):
        super().__init__(mensagem)
        self.codigo = codigo


# ============================================================ servidor

class Painel(BaseHTTPRequestHandler):
    # ------------------------------------------------------------ respostas
    def _json(self, dados, codigo=200, cabecalhos: dict | None = None):
        corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        for chave, valor in (cabecalhos or {}).items():
            self.send_header(chave, valor)
        self.end_headers()
        self.wfile.write(corpo)

    def _redirecionar(self, destino: str, cache: str = "no-store"):
        self.send_response(302)
        self.send_header("Location", destino)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _html(self, caminho: str):
        try:
            with open(caminho, "rb") as f:
                corpo = f.read()
        except OSError:
            self.send_error(404, "Página não encontrada")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(corpo)

    # ------------------------------------------------------------ segurança
    def _host_permitido(self) -> bool:
        """Sem login: só localhost (protege contra DNS rebinding). Com login: qualquer host ou PAINEL_HOSTS."""
        host = _hostname(self.headers.get("Host") or "")
        if not login_obrigatorio():
            return host in ("localhost", "127.0.0.1", "::1")
        permitidos = [_hostname(h) for h in _lista_env("PAINEL_HOSTS")]
        return not permitidos or host in permitidos

    def _post_confiavel(self) -> bool:
        """POST só da própria página: outro site aberto no navegador não consegue disparar ações."""
        origem = self.headers.get("Origin")
        if origem:
            try:
                hostname_origem = (urlparse(origem).hostname or "").lower()
            except ValueError:
                return False
            if not hostname_origem or hostname_origem != _hostname(self.headers.get("Host") or ""):
                return False
        # Cabeçalho próprio obriga o navegador a fazer "preflight", que este servidor não autoriza.
        return self.headers.get("X-Vitrine") == "1"

    def _cookie(self, nome: str) -> str:
        for pedaco in (self.headers.get("Cookie") or "").split(";"):
            chave, _, valor = pedaco.strip().partition("=")
            if chave == nome:
                return valor
        return ""

    def _email_sessao(self) -> str | None:
        return ler_sessao(self._cookie(COOKIE_SESSAO))

    def _https(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"

    def _cabecalho_cookie(self, valor: str, max_age: int) -> str:
        cookie = f"{COOKIE_SESSAO}={valor}; HttpOnly; SameSite=Lax; Path=/; Max-Age={max_age}"
        return cookie + "; Secure" if self._https() else cookie

    def _ip(self) -> str:
        encaminhado = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return encaminhado or self.client_address[0]

    def _sem_sessao(self, caminho: str):
        if caminho.startswith("/api/"):
            self._json({"erro": "Faça login para continuar.", "login": True}, 401)
        else:
            self._redirecionar("/login")

    # ------------------------------------------------------------ leitura do corpo
    def _tamanho_corpo(self) -> int:
        try:
            tamanho = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise _ErroPedido("Content-Length inválido.")
        if tamanho < 0:
            raise _ErroPedido("Content-Length inválido.")
        return tamanho

    def _descartar_corpo(self, tamanho: int):
        """Lê e joga fora o corpo (o navegador só vê a resposta se o envio terminar)."""
        if tamanho > LIMITE_DESCARTE_BYTES:
            self.close_connection = True
            return
        while tamanho > 0:
            bloco = self.rfile.read(min(1024 * 1024, tamanho))
            if not bloco:
                break
            tamanho -= len(bloco)

    def _ler_json(self) -> dict:
        tamanho = self._tamanho_corpo()
        if tamanho > LIMITE_JSON_BYTES:
            self.close_connection = True
            raise _ErroPedido("Pedido grande demais.", 413)
        try:
            dados = json.loads(self.rfile.read(tamanho) or b"{}")
        except ValueError:
            raise _ErroPedido("JSON inválido.")
        if not isinstance(dados, dict):
            raise _ErroPedido("JSON inválido.")
        return dados

    # ------------------------------------------------------------ despacho com tratamento de erros
    def _executar(self, funcao, caminho: str):
        try:
            funcao(caminho)
        except _ErroPedido as e:
            self._json({"erro": str(e)}, e.codigo)
        except repositorio.ErroBanco as e:
            self._json({"erro": str(e)}, 503)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            # Só o tipo do erro: a mensagem pode conter URLs com tokens.
            print(f"Erro inesperado em {caminho}: {type(e).__name__}", file=sys.stderr, flush=True)
            try:
                self._json({"erro": "Erro interno no painel. Tente de novo."}, 500)
            except OSError:
                pass

    def do_GET(self):
        if not self._host_permitido():
            self.send_error(403)
            return
        caminho = urlparse(self.path).path
        if login_obrigatorio() and caminho not in ROTAS_PUBLICAS_GET and not self._email_sessao():
            if caminho == "/":
                # Quem chega sem login vê a apresentação; o login só aparece ao agir.
                self._html(INICIO_HTML)
                return
            self._sem_sessao(caminho)
            return
        self._executar(self._get, caminho)

    def do_POST(self):
        if not self._host_permitido() or not self._post_confiavel():
            self.send_error(403)
            return
        caminho = urlparse(self.path).path
        if login_obrigatorio() and caminho not in ROTAS_PUBLICAS_POST and not self._email_sessao():
            try:
                self._descartar_corpo(self._tamanho_corpo())
            except _ErroPedido:
                self.close_connection = True
            self._sem_sessao(caminho)
            return
        self._executar(self._post, caminho)

    # ------------------------------------------------------------ GET
    def _get(self, caminho: str):
        url = urlparse(self.path)
        if caminho == "/":
            self._html(INDEX_HTML)
        elif caminho == "/conhecer":
            self._html(INICIO_HTML)
        elif caminho == "/demonstracao":
            # O mesmo painel, mas o navegador usa a loja de exemplo e não chama nenhuma API real.
            self._html(INDEX_HTML)
        elif caminho == "/api/contato":
            numero = "".join(c for c in (_env("CONTATO_WHATSAPP") or CONTATO_WHATSAPP_PADRAO) if c.isdigit())
            self._json({"whatsapp": numero})
        elif caminho == "/entrar":
            # Botões da apresentação: com sessão (ou sem login exigido) vão direto ao painel.
            proximo = _proximo_seguro(parse_qs(url.query).get("proximo", ["/"])[0])
            if not login_obrigatorio() or self._email_sessao():
                self._redirecionar(proximo)
            else:
                self._redirecionar("/login?" + urlencode({"proximo": proximo}))
        elif caminho == "/login":
            if login_obrigatorio() and self._email_sessao():
                self._redirecionar("/")
            else:
                self._html(LOGIN_HTML)
        elif caminho == "/saude":
            try:
                repositorio.verificar()
            except repositorio.ErroBanco as e:
                # O motivo vai só para o log do servidor (a rota é pública).
                print(f"/saude falhou: {e}", file=sys.stderr, flush=True)
                self._json({"ok": False}, 503)
                return
            self._json({"ok": True})
        elif caminho == "/api/sessao":
            self._json(
                {
                    "modo": repositorio.modo(),
                    "login_obrigatorio": login_obrigatorio(),
                    "email": self._email_sessao() if login_obrigatorio() else None,
                }
            )
        elif caminho == "/api/config":
            contagem: dict[str, int] = {}
            for m in listar_midias():
                contagem[m["status"]] = contagem.get(m["status"], 0) + 1
            nuvem = repositorio.modo() == "supabase"
            self._json(
                {
                    "horarios": horarios_salvos(),
                    "max_horarios": MAX_HORARIOS_DIA,
                    "resumo": repositorio.ler_config("resumo", "") or "",
                    "contagem": contagem,
                    "modo": repositorio.modo(),
                    "upload_direto": nuvem,
                    "limite_upload_bytes": repositorio.LIMITE_UPLOAD_NUVEM if nuvem else None,
                }
            )
        elif caminho == "/api/midias":
            self._json({"midias": listar_midias()})
        elif caminho == "/api/facebook/status":
            dados = facebook_conexao.status()
            dados["paginas"] = facebook_conexao.paginas_para_escolher()
            if _erro_conexao:
                dados["erro_conexao"] = dict(_erro_conexao)
                _erro_conexao.clear()
            self._json(dados)
        elif caminho.startswith("/midia/"):
            self._enviar_midia(unquote(caminho[len("/midia/"):]))
        elif caminho == "/conectar/facebook":
            try:
                destino = facebook_conexao.url_de_login(pedir_de_novo=bool(parse_qs(url.query).get("de_novo")))
            except facebook_conexao.ErroConexao as e:
                _erro_conexao.update(mensagem=str(e), de_novo=False)
                self._redirecionar("/?conexao=erro#conectar")
                return
            self._redirecionar(destino)
        elif caminho == "/conectar/facebook/retorno":
            self._retorno_facebook(parse_qs(url.query))
        elif caminho == "/configurar":
            # Endereço antigo: tudo agora fica na página principal.
            self._redirecionar("/#configurar")
        else:
            self.send_error(404)

    def _enviar_midia(self, nome_pedido: str):
        nome = repositorio.nome_seguro(nome_pedido)
        if not nome or not repositorio.extensao_valida(nome):
            self.send_error(404)
            return
        if repositorio.modo() == "supabase":
            try:
                link = repositorio.link_temporario(nome)
            except repositorio.ErroBanco as e:
                if getattr(e, "status", None) in (400, 404):
                    self.send_error(404)
                    return
                raise
            self._redirecionar(link, cache="private, max-age=1800")
            return
        if not repositorio.existe_arquivo(nome):
            self.send_error(404)
            return
        try:
            with repositorio.arquivo_local(nome) as arquivo:
                with open(arquivo, "rb") as f:
                    self.send_response(200)
                    self.send_header("Content-Type", repositorio.mime_de(nome))
                    self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                    self.end_headers()
                    try:
                        shutil.copyfileobj(f, self.wfile)
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # navegador cancelou (comum com vídeo)
        except FileNotFoundError:
            self.send_error(404)

    def _retorno_facebook(self, query: dict):
        """Volta do diálogo oficial da Meta."""
        if query.get("error"):
            motivo = query.get("error_reason", [""])[0]
            situacao = "cancelado" if motivo == "user_denied" or query["error"][0] == "access_denied" else "erro"
            self._redirecionar(f"/?conexao={situacao}#conectar")
            return
        try:
            resultado = facebook_conexao.concluir_login(query.get("code", [""])[0], query.get("state", [""])[0])
        except facebook_conexao.ErroConexao as e:
            _erro_conexao.update(mensagem=str(e), de_novo=bool(getattr(e, "pedir_de_novo", False)))
            self._redirecionar("/?conexao=erro#conectar")
            return
        self._redirecionar(f"/?conexao={'ok' if resultado['etapa'] == 'conectada' else 'escolher'}#conectar")

    # ------------------------------------------------------------ POST
    def _post(self, caminho: str):
        url = urlparse(self.path)
        if caminho == "/api/upload":
            self._receber_arquivo(parse_qs(url.query).get("nome", [""])[0])
            return
        dados = self._ler_json()

        if caminho == "/api/login":
            self._login(dados)
        elif caminho == "/api/sair":
            self._json({"ok": True}, cabecalhos={"Set-Cookie": self._cabecalho_cookie("", 0)})
        elif caminho.startswith("/api/facebook/"):
            try:
                if caminho == "/api/facebook/escolher":
                    self._json(facebook_conexao.escolher_pagina(str(dados.get("page_id", ""))))
                elif caminho == "/api/facebook/trocar":
                    self._json({"paginas": facebook_conexao.preparar_troca()})
                elif caminho == "/api/facebook/desconectar":
                    self._json(facebook_conexao.desconectar())
                else:
                    self.send_error(404)
            except facebook_conexao.ErroConexao as e:
                self._json({"erro": str(e)}, 400)
        elif caminho == "/api/midias/remover":
            self._remover_midia(dados)
        elif caminho == "/api/upload/preparar":
            self._preparar_envio(dados)
        elif caminho == "/api/resumo":
            texto = dados.get("texto") if isinstance(dados.get("texto"), str) else ""
            if not texto.strip():
                self._json({"erro": "O resumo está vazio."}, 400)
                return
            repositorio.salvar_config("resumo", texto.strip() + "\n")
            self._json({"mensagem": "Resumo salvo."})
        elif caminho == "/api/legenda":
            texto = agent.gerar_legenda(str(dados.get("nome") or ""), str(dados.get("instrucoes") or ""))
            if texto.startswith("Erro"):
                self._json({"erro": texto}, 502)
            else:
                self._json({"legenda": texto})
        elif caminho == "/api/publicar":
            self._publicar(dados)
        elif caminho == "/api/agendar_diario/proximo":
            self._agendar_proximo(dados)
        else:
            self.send_error(404)

    def _precisa_conectar(self) -> bool:
        if facebook_conexao.credenciais():
            return False
        self._json({"erro": "Conecte sua Página do Facebook antes de agendar.", "precisa_conectar": True}, 409)
        return True

    def _login(self, dados: dict):
        if not login_obrigatorio():
            self._json({"erro": "Este painel não usa login."}, 400)
            return
        ip = self._ip()
        if _falhas_recentes(ip) >= LIMITE_FALHAS_LOGIN:
            minutos = max(1, round(JANELA_FALHAS_S / 60))
            self._json({"erro": f"Muitas tentativas. Espere {minutos} minuto{'s' if minutos > 1 else ''} e tente de novo."}, 429)
            return
        email = dados.get("email") if isinstance(dados.get("email"), str) else ""
        senha = dados.get("senha") if isinstance(dados.get("senha"), str) else ""
        email = email.strip()
        recusa = {"erro": "E-mail ou senha incorretos."}
        if not email or not senha:
            _registrar_falha(ip)
            self._json(recusa, 401)
            return
        try:
            r = requests.post(
                f"{_env('SUPABASE_URL').rstrip('/')}/auth/v1/token?grant_type=password",
                headers={"apikey": _env("SUPABASE_ANON_KEY"), "Content-Type": "application/json"},
                json={"email": email, "password": senha},
                timeout=15,
            )
        except requests.exceptions.RequestException:
            self._json({"erro": "Não foi possível conferir o login agora. Tente de novo em instantes."}, 503)
            return
        email_confirmado = ""
        if r.status_code == 200:
            try:
                usuario = (r.json() or {}).get("user") or {}
                email_confirmado = str(usuario.get("email") or "").strip().lower()
            except (ValueError, AttributeError):
                email_confirmado = ""
        elif r.status_code >= 500:
            self._json({"erro": "Não foi possível conferir o login agora. Tente de novo em instantes."}, 503)
            return
        permitidos = _lista_env("PAINEL_EMAILS")
        if not email_confirmado or (permitidos and email_confirmado not in permitidos):
            _registrar_falha(ip)
            self._json(recusa, 401)
            return
        self._json(
            {"ok": True},
            cabecalhos={"Set-Cookie": self._cabecalho_cookie(criar_sessao(email_confirmado), DURACAO_SESSAO_S)},
        )

    def _preparar_envio(self, dados: dict):
        if repositorio.modo() != "supabase":
            self._json({"erro": "O envio direto só existe na nuvem. Use o envio normal."}, 400)
            return
        nome = repositorio.nome_seguro(str(dados.get("nome") or ""))
        if not nome or not repositorio.extensao_valida(nome):
            self._json({"erro": f"Tipo de arquivo não aceito: {nome}"}, 400)
            return
        try:
            tamanho = int(dados.get("tamanho"))
        except (TypeError, ValueError):
            self._json({"erro": "Tamanho do arquivo inválido."}, 400)
            return
        if tamanho <= 0:
            self._json({"erro": "O arquivo está vazio."}, 400)
            return
        if tamanho > repositorio.LIMITE_UPLOAD_NUVEM:
            self._json({"erro": "O arquivo passa de 50 MB, o limite do plano grátis."}, 400)
            return
        final, ja_existia = repositorio.nome_livre(nome, tamanho)
        if ja_existia:
            self._json({"ja_existia": True, "nome": final, "url": None})
        else:
            self._json({"ja_existia": False, "nome": final, "url": repositorio.url_envio_direto(final)})

    def _remover_midia(self, dados: dict):
        nome = repositorio.nome_seguro(str(dados.get("nome") or ""))
        if not nome or not repositorio.existe_arquivo(nome):
            self._json({"erro": "Essa foto não está mais na pasta."}, 404)
            return
        reg = repositorio.registro(nome) or {}
        status = reg.get("status")
        if status == "publicando":
            self._json({"erro": "O envio dessa foto ao Facebook não foi confirmado. Confira na sua Página antes de remover."}, 409)
            return
        cancelado = False
        agendada = reg.get("data_agendada")
        if status == "agendado" and agendada and agendada > repositorio.agora().replace(tzinfo=None) and reg.get("post_id"):
            try:
                facebook_conexao.cancelar_post(reg["post_id"])
            except facebook_conexao.ErroConexao as e:
                self._json({"erro": str(e)}, 400)
                return
            cancelado = True
        repositorio.apagar_midia(nome)
        self._json({"mensagem": "Removida", "cancelado": cancelado})

    def _publicar(self, dados: dict):
        if self._precisa_conectar():
            return
        nome = str(dados.get("nome") or "")
        legenda = (dados.get("legenda") or "").strip() if isinstance(dados.get("legenda"), str) else ""
        if not legenda:
            self._json({"erro": "Escreva ou gere uma legenda antes de publicar."}, 400)
            return
        agendar_para = None
        if dados.get("data_hora"):
            try:
                # "2026-12-10T14:30" vindo do navegador = hora do negócio (o servidor pode estar em UTC).
                agendar_para = repositorio.para_fuso(datetime.fromisoformat(str(dados["data_hora"])))
            except ValueError:
                self._json({"erro": "Data/hora inválida."}, 400)
                return
        msg = agent.publicar_midia(nome, legenda, agendar_para)
        if msg.startswith("Sucesso"):
            self._json({"mensagem": msg})
        else:
            self._json({"erro": msg}, 400)

    def _agendar_proximo(self, dados: dict):
        """Agenda UMA mídia nova no próximo dia livre. O navegador chama em laço até "fim"."""
        horarios = _horarios_validos(dados)
        if not horarios:
            self._json({"erro": f"Escolha de 1 a {MAX_HORARIOS_DIA} horários válidos (HH:MM)."}, 400)
            return
        if not (repositorio.ler_config("resumo", "") or "").strip():
            self._json({"erro": "Envie o resumo do negócio antes de agendar."}, 400)
            return
        if self._precisa_conectar():
            return
        repositorio.salvar_config("horarios", horarios)

        pular = dados.get("pular") if isinstance(dados.get("pular"), list) else []
        pular = {str(p) for p in pular}
        novas = [m["nome"] for m in listar_midias() if m["status"] == "nova" and m["nome"] not in pular]
        if not novas:
            self._json({"feito": None, "restantes": 0, "fim": True, "aviso": ""})
            return

        dias = proximos_horarios(horarios, 1)
        if not dias:
            self._json(
                {
                    "feito": None,
                    "restantes": len(novas),
                    "fim": True,
                    "aviso": (
                        f"{len(novas)} mídia(s) ficaram para depois: o Facebook só aceita agendar até 30 dias "
                        "à frente. Volte daqui a alguns dias e clique em agendar de novo."
                    ),
                }
            )
            return

        nome = novas[0]
        legenda = agent.gerar_legenda(nome)
        if legenda.startswith("Erro"):
            feito = {"nome": nome, "ok": False, "mensagem": legenda}
        else:
            msg = agent.publicar_midia(nome, legenda, dias[0])
            feito = {"nome": nome, "ok": msg.startswith("Sucesso"), "mensagem": msg}
        restantes = len(novas) - 1
        self._json({"feito": feito, "restantes": restantes, "fim": restantes == 0, "aviso": ""})

    def _receber_arquivo(self, nome_original: str):
        """Modo local: grava um arquivo enviado pela página na pasta de mídias (corpo = bytes do arquivo)."""
        tamanho = self._tamanho_corpo()
        if repositorio.modo() == "supabase":
            self._descartar_corpo(tamanho)
            self._json({"erro": "Use o envio direto."}, 400)
            return
        nome = repositorio.nome_seguro(nome_original)
        if not nome or not repositorio.extensao_valida(nome):
            self._descartar_corpo(tamanho)
            self._json({"erro": f"Tipo de arquivo não aceito: {nome}"}, 400)
            return
        if tamanho <= 0:
            self._json({"erro": "O arquivo está vazio."}, 400)
            return
        final, ja_existia = repositorio.nome_livre(nome, tamanho)
        if ja_existia:
            self._descartar_corpo(tamanho)
            self._json({"mensagem": "já existia", "nome": final})
            return
        final = repositorio.salvar_arquivo_local(final, self.rfile, tamanho)
        self._json({"mensagem": "enviado", "nome": final})

    # ------------------------------------------------------------ log
    def log_message(self, formato, *args):
        if "/midia/" in self.path:  # menos ruído no terminal
            return
        if "/conectar/facebook/retorno" in self.path:
            # Nunca grava o `code` de autorização no terminal.
            args = tuple(
                a.split("?", 1)[0] + "?…" if isinstance(a, str) and "/conectar/facebook/retorno" in a else a
                for a in args
            )
        super().log_message(formato, *args)


def main():
    porta = int(_env("PORT") or _env("PAINEL_PORTA") or "8080")
    endereco = "0.0.0.0" if _env("PORT") else "127.0.0.1"
    if login_obrigatorio():
        faltando = [v for v in ("PAINEL_SEGREDO_SESSAO", "SUPABASE_URL", "SUPABASE_ANON_KEY") if not _env(v)]
        if faltando:
            print(
                "Erro: o painel exige login, mas faltam as variáveis: " + ", ".join(faltando) + ".\n"
                "Defina-as no .env (ou nas variáveis do serviço no Render/Cloud Run) e rode de novo.",
                file=sys.stderr,
                flush=True,
            )
            sys.exit(1)
    servidor = ThreadingHTTPServer((endereco, porta), Painel)
    mostrar = "127.0.0.1" if endereco == "127.0.0.1" else endereco
    print(f"Painel rodando em http://{mostrar}:{porta}  (modo {repositorio.modo()}; Ctrl+C para parar)", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
