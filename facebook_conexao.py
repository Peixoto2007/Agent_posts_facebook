"""Conexão da Página do Facebook pelo login oficial da Meta (OAuth 2.0, fluxo com `code`).

Fluxo:
  1. url_de_login() gera o endereço do diálogo oficial (facebook.com) com um `state` aleatório.
  2. A Meta devolve a pessoa para REDIRECT_URI com `code` e `state`.
  3. concluir_login() confere o `state`, troca o `code` por um token de usuário (no servidor,
     com o App Secret), troca por um token de longa duração, valida com debug_token, confere
     as permissões e busca as Páginas em que a pessoa pode publicar.
  4. A Página escolhida é salva pelo repositorio (arquivo 600 no modo local, tabela com RLS no Supabase).

Nenhum token sai deste módulo para o navegador: status() devolve só nome, id e foto da Página.

Variáveis de ambiente (.env):
  FACEBOOK_APP_ID, FACEBOOK_APP_SECRET   obrigatórias para conectar
  FACEBOOK_REDIRECT_URI                  padrão http://localhost:<PAINEL_PORTA>/conectar/facebook/retorno
  FACEBOOK_LOGIN_CONFIG_ID               opcional: usa "Facebook Login for Business" no lugar de scope
  FACEBOOK_CHAVE_TOKENS                  opcional: chave Fernet para cifrar o arquivo de conexão
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime
from urllib.parse import urlencode

import requests

try:  # dentro do pacote (adk run/web) ou como módulo solto (painel.py)
    from . import repositorio
except ImportError:
    import repositorio

CHAVE_CONEXAO = "conexao_facebook"  # local: .conexao_facebook.json (600) | supabase: tabela configuracoes

API_VERSAO = os.getenv("META_API_VERSION", "v26.0")
GRAPH = f"https://graph.facebook.com/{API_VERSAO}"
DIALOGO = f"https://www.facebook.com/{API_VERSAO}/dialog/oauth"

# Só o necessário para listar as Páginas da pessoa e publicar nelas.
PERMISSOES = ("pages_show_list", "pages_read_engagement", "pages_manage_posts")

VALIDADE_STATE_S = 10 * 60
REVALIDAR_A_CADA_S = 10 * 60
TIMEOUT_S = 20

_trava = threading.Lock()
_states: dict[str, float] = {}          # state -> expira_em
_pendente: dict | None = None            # páginas aguardando a pessoa escolher (só no servidor)
_cache_status: dict = {"quando": 0.0, "valida": None}


class ErroConexao(Exception):
    """Erro com mensagem já pronta para mostrar à pessoa (sem dados sensíveis)."""


# ---------------------------------------------------------------- configuração

def _app_id() -> str:
    return os.getenv("FACEBOOK_APP_ID", "").strip()


def _app_secret() -> str:
    return os.getenv("FACEBOOK_APP_SECRET", "").strip()


def redirect_uri() -> str:
    """Endereço de volta do login da Meta.

    1º FACEBOOK_REDIRECT_URI, se definida. 2º No Render, o endereço público do serviço
    (RENDER_EXTERNAL_URL, que o próprio Render define). 3º localhost, para rodar no PC.
    """
    explicito = os.getenv("FACEBOOK_REDIRECT_URI", "").strip()
    if explicito:
        return explicito
    publico = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if publico:
        return f"{publico}/conectar/facebook/retorno"
    return f"http://localhost:{os.getenv('PAINEL_PORTA', '8080')}/conectar/facebook/retorno"


def configurado() -> bool:
    return bool(_app_id() and _app_secret())


# ---------------------------------------------------------------- armazenamento

def _cifra():
    chave = os.getenv("FACEBOOK_CHAVE_TOKENS", "").strip()
    if not chave:
        return None
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        return None
    return Fernet(chave.encode())


def _salvar(dados: dict) -> None:
    cifra = _cifra()
    valor = {"cifrado": cifra.encrypt(json.dumps(dados).encode()).decode()} if cifra else dados
    repositorio.salvar_config(CHAVE_CONEXAO, valor)
    _cache_status.update(quando=0.0, valida=None)


def _ler() -> dict | None:
    try:
        valor = repositorio.ler_config(CHAVE_CONEXAO)
    except repositorio.ErroBanco:
        return None
    if not isinstance(valor, dict):
        return None
    try:
        if "cifrado" in valor:
            cifra = _cifra()
            if not cifra:
                return None  # guardado cifrado e chave ausente: tratar como não conectado
            valor = json.loads(cifra.decrypt(valor["cifrado"].encode()))
        return valor if valor.get("page_id") and valor.get("page_token") else None
    except Exception:
        return None


def _apagar() -> None:
    repositorio.apagar_config(CHAVE_CONEXAO)
    _cache_status.update(quando=0.0, valida=None)


# ---------------------------------------------------------------- chamadas à Meta

def _prova(token: str) -> str:
    """appsecret_proof: prova que a chamada vem do nosso servidor (exige o App Secret)."""
    return hmac.new(_app_secret().encode(), token.encode(), hashlib.sha256).hexdigest()


def _graph(metodo: str, caminho: str, params: dict, token: str | None = None) -> dict:
    """Chama a Graph API. Nunca inclui URL nem token nas mensagens de erro."""
    params = dict(params)
    if token:
        params["access_token"] = token
        params["appsecret_proof"] = _prova(token)
    try:
        if metodo == "GET":
            r = requests.get(f"{GRAPH}/{caminho}", params=params, timeout=TIMEOUT_S)
        else:
            r = requests.request(metodo, f"{GRAPH}/{caminho}", data=params, timeout=TIMEOUT_S)
    except requests.exceptions.Timeout:
        raise ErroConexao("O Facebook demorou para responder. Tente de novo em instantes.")
    except requests.exceptions.RequestException:
        raise ErroConexao("Não foi possível falar com o Facebook. Confira sua internet e tente de novo.")
    try:
        dados = r.json()
    except ValueError:
        raise ErroConexao("O Facebook respondeu de um jeito inesperado. Tente de novo.")
    if not isinstance(dados, dict):
        raise ErroConexao("O Facebook respondeu de um jeito inesperado. Tente de novo.")
    if r.status_code != 200 or "error" in dados:
        erro = dados.get("error") or {}
        e = ErroConexao("O Facebook recusou o pedido. Tente conectar de novo.")
        e.codigo = erro.get("code") if isinstance(erro, dict) else None
        e.detalhe = (erro.get("message") or "")[:200] if isinstance(erro, dict) else ""
        raise e
    return dados


def _debug_token(token: str) -> dict:
    """Confere com a Meta se o token é válido e foi emitido para ESTE app."""
    app_token = f"{_app_id()}|{_app_secret()}"
    dados = _graph("GET", "debug_token", {"input_token": token, "access_token": app_token})
    info = dados.get("data")
    if not isinstance(info, dict):
        raise ErroConexao("Não foi possível confirmar a conexão com o Facebook.")
    return info


# ---------------------------------------------------------------- fluxo de login

def url_de_login(pedir_de_novo: bool = False) -> str:
    """Endereço do diálogo oficial da Meta. Gera e guarda um `state` de uso único."""
    if not configurado():
        raise ErroConexao("A conexão com o Facebook ainda não foi configurada neste computador.")
    state = secrets.token_urlsafe(32)
    agora = time.time()
    with _trava:
        for s, expira in list(_states.items()):
            if expira < agora:
                del _states[s]
        _states[state] = agora + VALIDADE_STATE_S
    params = {
        "client_id": _app_id(),
        "redirect_uri": redirect_uri(),
        "state": state,
        "response_type": "code",
    }
    config_id = os.getenv("FACEBOOK_LOGIN_CONFIG_ID", "").strip()
    if config_id:
        params["config_id"] = config_id
    else:
        params["scope"] = ",".join(PERMISSOES)
    if pedir_de_novo:
        params["auth_type"] = "rerequest"
    return f"{DIALOGO}?{urlencode(params)}"


def _consumir_state(state: str) -> bool:
    with _trava:
        expira = _states.pop(state, None)
    return bool(expira and expira >= time.time())


def concluir_login(code: str, state: str) -> dict:
    """Troca o `code` pelo token e prepara as Páginas. Retorna {"etapa": "conectada"|"escolher"}."""
    global _pendente
    if not state or not _consumir_state(state):
        raise ErroConexao("O pedido de conexão expirou ou não veio daqui. Clique em conectar de novo.")
    if not code:
        raise ErroConexao("O Facebook não confirmou a autorização. Clique em conectar de novo.")

    curto = _graph("GET", "oauth/access_token", {
        "client_id": _app_id(),
        "client_secret": _app_secret(),
        "redirect_uri": redirect_uri(),
        "code": code,
    }).get("access_token")
    if not curto:
        raise ErroConexao("O Facebook não enviou a autorização. Clique em conectar de novo.")

    longo = _graph("GET", "oauth/access_token", {
        "grant_type": "fb_exchange_token",
        "client_id": _app_id(),
        "client_secret": _app_secret(),
        "fb_exchange_token": curto,
    }).get("access_token")
    if not longo:
        raise ErroConexao("Não foi possível concluir a conexão. Clique em conectar de novo.")

    info = _debug_token(longo)
    if not info.get("is_valid") or str(info.get("app_id")) != _app_id():
        raise ErroConexao("A autorização recebida não é válida para este sistema.")
    user_id = str(info.get("user_id") or "")

    concedidas = {
        p.get("permission")
        for p in _graph("GET", "me/permissions", {}, longo).get("data", [])
        if isinstance(p, dict) and p.get("status") == "granted"
    }
    faltando = [p for p in PERMISSOES if p not in concedidas]
    if faltando:
        e = ErroConexao(
            "Para publicar, o Facebook precisa da sua permissão para gerenciar posts da Página. "
            "Conecte de novo e deixe todas as opções ligadas."
        )
        e.pedir_de_novo = True
        raise e

    paginas = _paginas_que_pode_publicar(longo)
    if not paginas:
        raise ErroConexao(
            "Nenhuma Página foi autorizada, ou você não tem permissão para publicar nela. "
            "Conecte de novo e marque a Página que quer usar."
        )

    with _trava:
        _pendente = {"user_id": user_id, "user_token": longo, "paginas": paginas, "criado": time.time()}
    if len(paginas) == 1:
        escolher_pagina(paginas[0]["id"])
        return {"etapa": "conectada"}
    return {"etapa": "escolher"}


def _paginas_que_pode_publicar(user_token: str) -> list[dict]:
    dados = _graph("GET", "me/accounts", {"fields": "id,name,access_token,tasks,picture{url}", "limit": 100}, user_token)
    paginas = []
    for p in dados.get("data", []):
        if not isinstance(p, dict) or not p.get("id") or not p.get("access_token"):
            continue
        if "CREATE_CONTENT" not in (p.get("tasks") or []):
            continue
        foto = ((p.get("picture") or {}).get("data") or {}).get("url", "")
        paginas.append({"id": str(p["id"]), "nome": p.get("name") or "Página", "foto": foto, "token": p["access_token"]})
    return paginas


def paginas_para_escolher() -> list[dict]:
    """Lista sem tokens, para a tela de escolha."""
    with _trava:
        if not _pendente or time.time() - _pendente["criado"] > VALIDADE_STATE_S:
            return []
        return [{"id": p["id"], "nome": p["nome"], "foto": p["foto"]} for p in _pendente["paginas"]]


def preparar_troca() -> list[dict]:
    """Usa a autorização já dada para listar de novo as Páginas, sem sair do sistema."""
    global _pendente
    atual = _ler()
    if not atual or not atual.get("user_token"):
        raise ErroConexao("Conecte sua Página primeiro.")
    paginas = _paginas_que_pode_publicar(atual["user_token"])
    with _trava:
        _pendente = {"user_id": atual.get("user_id", ""), "user_token": atual["user_token"], "paginas": paginas, "criado": time.time()}
    return paginas_para_escolher()


def escolher_pagina(page_id: str) -> dict:
    global _pendente
    with _trava:
        pendente = _pendente
    if not pendente or time.time() - pendente["criado"] > VALIDADE_STATE_S:
        raise ErroConexao("A escolha expirou. Clique em conectar de novo.")
    pagina = next((p for p in pendente["paginas"] if p["id"] == str(page_id)), None)
    if not pagina:
        raise ErroConexao("Essa Página não está entre as autorizadas.")

    info = _debug_token(pagina["token"])
    if not info.get("is_valid") or str(info.get("app_id")) != _app_id():
        raise ErroConexao("A autorização dessa Página não é válida. Conecte de novo.")

    _salvar({
        "page_id": pagina["id"],
        "page_nome": pagina["nome"],
        "page_foto": pagina["foto"],
        "page_token": pagina["token"],
        "user_id": pendente["user_id"],
        "user_token": pendente["user_token"],
        "conectado_em": datetime.now().isoformat(timespec="seconds"),
    })
    with _trava:
        _pendente = None
    _cache_status.update(quando=time.time(), valida=True)
    return status(revalidar=False)


# ---------------------------------------------------------------- uso e estado

def credenciais() -> tuple[str, str] | None:
    """(page_id, page_token) da Página conectada, ou None. Só para uso no servidor."""
    dados = _ler()
    if not dados or dados.get("invalida"):
        return None
    return dados["page_id"], dados["page_token"]


def cancelar_post(post_id: str) -> None:
    """Apaga um post agendado na Página. Se ele já não existe (apagado na Meta), segue em frente."""
    conexao = credenciais()
    if not conexao:
        raise ErroConexao("Conecte sua Página do Facebook para cancelar o post agendado.")
    _, token = conexao
    try:
        _graph("DELETE", str(post_id), {}, token)
    except ErroConexao as e:
        codigo = getattr(e, "codigo", None)
        if codigo == 190:
            marcar_invalida()
            raise ErroConexao("A conexão com sua Página expirou. Conecte de novo para cancelar o post.")
        if codigo == 100:
            return  # o post não existe mais no Facebook
        raise ErroConexao("O Facebook não deixou cancelar o post agendado. Tente de novo ou cancele no Meta Business Suite.")


def marcar_invalida() -> None:
    """Chamado quando a Meta recusa o token (expirado, revogado, senha trocada...)."""
    dados = _ler()
    if dados:
        dados["invalida"] = True
        _salvar(dados)
    _cache_status.update(quando=time.time(), valida=False)


def status(revalidar: bool = True) -> dict:
    """Estado para a interface. Nunca inclui tokens."""
    if not configurado():
        return {"configurado": False, "conectado": False}
    dados = _ler()
    if not dados:
        return {"configurado": True, "conectado": False, "escolhendo": bool(paginas_para_escolher())}

    valida = not dados.get("invalida")
    if valida and revalidar and time.time() - _cache_status["quando"] > REVALIDAR_A_CADA_S:
        try:
            info = _debug_token(dados["page_token"])
            valida = bool(info.get("is_valid")) and str(info.get("app_id")) == _app_id()
            _cache_status.update(quando=time.time(), valida=valida)
            if not valida:
                marcar_invalida()
        except ErroConexao:
            valida = _cache_status["valida"] is not False  # sem internet: mantém o último estado conhecido
    return {
        "configurado": True,
        "conectado": True,
        "precisa_reconectar": not valida,
        "pagina": {"id": dados["page_id"], "nome": dados.get("page_nome", ""), "foto": dados.get("page_foto", "")},
        "conectado_em": dados.get("conectado_em", ""),
    }


def desconectar() -> dict:
    """Remove a autorização na Meta (quando possível) e apaga as credenciais locais."""
    dados = _ler()
    revogado = False
    if dados and dados.get("user_token") and dados.get("user_id"):
        try:
            resposta = _graph("DELETE", f"{dados['user_id']}/permissions", {}, dados["user_token"])
            revogado = bool(resposta.get("success"))
        except ErroConexao:
            revogado = False
    _apagar()
    return {"revogado_no_facebook": revogado}
