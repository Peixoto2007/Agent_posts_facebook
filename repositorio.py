"""Onde ficam os dados: no computador (MySQL + pastas) ou na nuvem (Supabase).

ARMAZENAMENTO=local     (padrão) MySQL para o histórico, pasta de mídias e arquivos de configuração.
ARMAZENAMENTO=supabase  Postgres do Supabase (via API REST) e Supabase Storage para as mídias.

Variáveis do modo supabase:
  SUPABASE_URL            ex.: https://abcd1234.supabase.co
  SUPABASE_SERVICE_KEY    chave service_role (só no servidor, nunca no navegador)
  SUPABASE_BUCKET         padrão "midias" (bucket privado)

Todo acesso ao Supabase usa a chave service_role, que ignora o RLS. As tabelas têm RLS ligado e
nenhuma política, então a chave pública (anon) não lê nada.
"""
import contextlib
import json
import os
import tempfile
import time
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

EXTENSOES_FOTO = (".png", ".jpg", ".jpeg")
EXTENSOES_VIDEO = (".mp4", ".mov")
EXTENSOES_VALIDAS = EXTENSOES_FOTO + EXTENSOES_VIDEO
MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}
LIMITE_UPLOAD_NUVEM = 50 * 1024 * 1024  # limite por arquivo do plano grátis do Supabase

# Horário de referência do negócio. No Cloud Run o relógio do sistema é UTC.
FUSO = ZoneInfo(os.getenv("FUSO_HORARIO", "America/Sao_Paulo"))


def agora() -> datetime:
    return datetime.now(FUSO)


def para_fuso(data: datetime) -> datetime:
    """Datas sem fuso são entendidas como hora do negócio (FUSO)."""
    return data.replace(tzinfo=FUSO) if data.tzinfo is None else data.astimezone(FUSO)


def modo() -> str:
    return "supabase" if os.getenv("ARMAZENAMENTO", "local").strip().lower() == "supabase" else "local"


class ErroBanco(Exception):
    """Falha ao ler ou gravar dados (banco ou arquivos)."""


def nome_seguro(nome: str) -> str:
    """Só o nome final do arquivo, sem pastas (impede sair da pasta de mídias)."""
    return os.path.basename((nome or "").strip().strip('"').replace("\\", "/"))


def extensao_valida(nome: str) -> bool:
    return nome.lower().endswith(EXTENSOES_VALIDAS)


def mime_de(nome: str) -> str:
    return MIME_TYPES.get(os.path.splitext(nome)[1].lower(), "application/octet-stream")


def _para_datetime(valor) -> datetime | None:
    if not valor:
        return None
    if isinstance(valor, datetime):
        return valor.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(valor).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


# ============================================================ modo local (MySQL + disco)

def _pasta_midias() -> str:
    return os.path.abspath(os.getenv("PASTA_MIDIAS", os.path.join(BASE_DIR, "midias")))


def _arquivo_resumo() -> str:
    return os.path.abspath(os.getenv("ARQUIVO_RESUMO", os.path.join(BASE_DIR, "resumo.txt")))


ARQUIVO_CONFIG_LOCAL = os.path.join(BASE_DIR, "config_postagem.json")
ARQUIVO_CONEXAO_LOCAL = os.path.join(BASE_DIR, ".conexao_facebook.json")


def _mysql():
    import mysql.connector

    try:
        conn = mysql.connector.connect(
            host=os.getenv("MYSQL_HOST", "localhost"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER"),
            password=os.getenv("MYSQL_PASSWORD"),
            database=os.getenv("MYSQL_DATABASE", "dataface"),
        )
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS historico_posts (
                id INTEGER PRIMARY KEY AUTO_INCREMENT,
                filepath VARCHAR(500) UNIQUE NOT NULL,
                status VARCHAR(50) NOT NULL,
                post_id VARCHAR(255),
                data_criacao TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                data_agendada DATETIME NULL
            )
            """
        )
        # Tabelas criadas antes do agendamento não têm a coluna: adiciona uma vez.
        cur.execute(
            """
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'historico_posts'
              AND COLUMN_NAME = 'data_agendada'
            """
        )
        if cur.fetchone()[0] == 0:
            cur.execute("ALTER TABLE historico_posts ADD COLUMN data_agendada DATETIME NULL")
        conn.commit()
        cur.close()
        return conn
    except mysql.connector.Error as e:
        raise ErroBanco(f"Erro no MySQL: {e}") from e


def _caminho_local(nome: str) -> str:
    # O histórico local guarda o caminho completo (compatível com os registros antigos).
    return os.path.join(_pasta_midias(), nome_seguro(nome))


def _mysql_executar(sql: str, params=(), buscar: bool = False):
    import mysql.connector

    conn = _mysql()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        linhas = cur.fetchall() if buscar else None
        conn.commit()
        return linhas
    except mysql.connector.Error as e:
        raise ErroBanco(f"Erro no MySQL: {e}") from e
    finally:
        conn.close()


# ============================================================ modo supabase (REST)

def _sb_url() -> str:
    return os.getenv("SUPABASE_URL", "").strip().rstrip("/")


def _sb_bucket() -> str:
    return os.getenv("SUPABASE_BUCKET", "midias").strip()


def _sb_cabecalhos(extra: dict | None = None) -> dict:
    chave = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    cab = {"apikey": chave}
    if not chave.startswith("sb_"):
        # Chaves antigas (service_role) são JWT e também vão no Authorization.
        # As novas (sb_secret_...) não são JWT: só no cabeçalho apikey.
        cab["Authorization"] = f"Bearer {chave}"
    cab.update(extra or {})
    return cab


def _sb(metodo: str, caminho: str, **kw):
    """Chama o Supabase. Erros viram ErroBanco sem a chave nem a URL completa."""
    if not _sb_url() or not os.getenv("SUPABASE_SERVICE_KEY"):
        raise ErroBanco("Supabase não configurado (SUPABASE_URL e SUPABASE_SERVICE_KEY).")
    kw["headers"] = _sb_cabecalhos(kw.get("headers"))
    kw.setdefault("timeout", 30)
    try:
        r = requests.request(metodo, f"{_sb_url()}{caminho}", **kw)
    except requests.exceptions.RequestException:
        raise ErroBanco("Não foi possível falar com o Supabase. Tente de novo em instantes.")
    if r.status_code >= 400:
        try:
            detalhe = r.json().get("message") or r.json().get("error") or ""
        except ValueError:
            detalhe = ""
        e = ErroBanco(f"O Supabase recusou o pedido ({r.status_code}). {detalhe}".strip())
        e.status = r.status_code
        raise e
    return r


def _sb_obj(nome: str) -> str:
    return f"{quote(_sb_bucket())}/{quote(nome_seguro(nome))}"


# ============================================================ API pública: mídias (arquivos)

def listar_arquivos() -> list[dict]:
    """[{nome, tamanho}] das fotos e vídeos, em ordem de nome."""
    if modo() == "local":
        pasta = _pasta_midias()
        os.makedirs(pasta, exist_ok=True)
        return [
            {"nome": f, "tamanho": os.path.getsize(os.path.join(pasta, f))}
            for f in sorted(os.listdir(pasta))
            if extensao_valida(f) and os.path.isfile(os.path.join(pasta, f))
        ]
    itens, offset = [], 0
    while True:
        lote = _sb(
            "POST", f"/storage/v1/object/list/{quote(_sb_bucket())}",
            json={"prefix": "", "limit": 1000, "offset": offset, "sortBy": {"column": "name", "order": "asc"}},
        ).json()
        for item in lote:
            nome = item.get("name") or ""
            if item.get("id") is None or not extensao_valida(nome):
                continue  # pastas vêm com id nulo
            itens.append({"nome": nome, "tamanho": int((item.get("metadata") or {}).get("size") or 0)})
        if len(lote) < 1000:
            break
        offset += 1000
    return sorted(itens, key=lambda i: i["nome"])


def existe_arquivo(nome: str) -> bool:
    nome = nome_seguro(nome)
    if modo() == "local":
        return os.path.isfile(_caminho_local(nome))
    return any(i["nome"] == nome for i in listar_arquivos())


@contextlib.contextmanager
def arquivo_local(nome: str):
    """Caminho de um arquivo no disco com o conteúdo da mídia (baixa da nuvem se preciso)."""
    nome = nome_seguro(nome)
    if modo() == "local":
        caminho = _caminho_local(nome)
        if not os.path.isfile(caminho):
            raise FileNotFoundError(nome)
        yield caminho
        return
    try:
        r = _sb("GET", f"/storage/v1/object/{_sb_obj(nome)}", stream=True, timeout=300)
    except ErroBanco as e:
        if getattr(e, "status", None) in (400, 404):
            raise FileNotFoundError(nome) from e
        raise
    sufixo = os.path.splitext(nome)[1]
    fd, caminho = tempfile.mkstemp(suffix=sufixo)
    try:
        with os.fdopen(fd, "wb") as f:
            for bloco in r.iter_content(1024 * 1024):
                f.write(bloco)
        yield caminho
    finally:
        try:
            os.remove(caminho)
        except OSError:
            pass


def nome_livre(nome: str, tamanho: int) -> tuple[str, bool]:
    """(nome final, já_existia). Mesmo nome e mesmo tamanho = mesmo arquivo; senão ganha sufixo."""
    nome = nome_seguro(nome)
    existentes = {i["nome"]: i["tamanho"] for i in listar_arquivos()}
    if nome not in existentes:
        return nome, False
    if existentes[nome] == tamanho:
        return nome, True
    base, ext = os.path.splitext(nome)
    n = 2
    while f"{base}_{n}{ext}" in existentes:
        n += 1
    return f"{base}_{n}{ext}", False


def salvar_arquivo_local(nome: str, origem, tamanho: int) -> str:
    """Modo local: grava os bytes recebidos na pasta de mídias. Retorna o nome final."""
    pasta = _pasta_midias()
    os.makedirs(pasta, exist_ok=True)
    destino = os.path.join(pasta, nome_seguro(nome))
    temporario = destino + ".parcial"
    restante = tamanho
    with open(temporario, "wb") as f:
        while restante > 0:
            bloco = origem.read(min(1024 * 1024, restante))
            if not bloco:
                break
            f.write(bloco)
            restante -= len(bloco)
    if restante > 0:
        os.remove(temporario)
        raise ErroBanco("Envio interrompido.")
    os.replace(temporario, destino)
    return os.path.basename(destino)


def url_envio_direto(nome: str) -> str:
    """Modo supabase: URL assinada para o navegador enviar o arquivo direto ao Storage."""
    dados = _sb("POST", f"/storage/v1/object/upload/sign/{_sb_obj(nome)}", json={}).json()
    caminho = dados.get("url") or ""
    if not caminho:
        raise ErroBanco("O Supabase não gerou o endereço de envio.")
    return f"{_sb_url()}/storage/v1{caminho}"


_cache_links: dict[str, tuple[str, float]] = {}


def link_temporario(nome: str) -> str:
    """Modo supabase: link assinado (1 h) para o navegador ver a mídia. Reaproveitado por 50 min."""
    nome = nome_seguro(nome)
    guardado = _cache_links.get(nome)
    if guardado and guardado[1] > time.time():
        return guardado[0]
    dados = _sb("POST", f"/storage/v1/object/sign/{_sb_obj(nome)}", json={"expiresIn": 3600}).json()
    caminho = dados.get("signedURL") or dados.get("signedUrl") or ""
    if not caminho:
        raise ErroBanco("O Supabase não gerou o link da mídia.")
    link = f"{_sb_url()}/storage/v1{caminho}"
    _cache_links[nome] = (link, time.time() + 50 * 60)
    return link


# ============================================================ API pública: histórico de posts

def registros() -> dict[str, dict]:
    """{nome: {status, post_id, data_agendada (datetime sem fuso, hora do negócio)}}."""
    if modo() == "local":
        linhas = _mysql_executar(
            "SELECT filepath, status, post_id, data_agendada FROM historico_posts", buscar=True
        )
        return {
            os.path.basename(f): {"status": s, "post_id": p, "data_agendada": _para_datetime(d)}
            for f, s, p, d in linhas
        }
    linhas = _sb("GET", "/rest/v1/midias", params={"select": "nome,status,post_id,data_agendada"}).json()
    return {
        l["nome"]: {"status": l["status"], "post_id": l.get("post_id"), "data_agendada": _para_datetime(l.get("data_agendada"))}
        for l in linhas
    }


def registro(nome: str) -> dict | None:
    nome = nome_seguro(nome)
    if modo() == "local":
        linhas = _mysql_executar(
            "SELECT status, post_id, data_agendada FROM historico_posts WHERE filepath = %s",
            (_caminho_local(nome),), buscar=True,
        )
        if not linhas:
            return None
        s, p, d = linhas[0]
        return {"status": s, "post_id": p, "data_agendada": _para_datetime(d)}
    linhas = _sb("GET", "/rest/v1/midias", params={"select": "status,post_id,data_agendada", "nome": f"eq.{nome}"}).json()
    if not linhas:
        return None
    l = linhas[0]
    return {"status": l["status"], "post_id": l.get("post_id"), "data_agendada": _para_datetime(l.get("data_agendada"))}


def definir_status(nome: str, status: str, post_id: str | None = None, data_agendada: datetime | None = None) -> None:
    """Grava o status da mídia (cria o registro se não existir). data_agendada: hora do negócio, sem fuso."""
    nome = nome_seguro(nome)
    if data_agendada is not None and data_agendada.tzinfo is not None:
        data_agendada = data_agendada.astimezone(FUSO).replace(tzinfo=None)
    if modo() == "local":
        _mysql_executar(
            """
            INSERT INTO historico_posts (filepath, status, post_id, data_agendada)
            VALUES (%s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE status = VALUES(status), post_id = VALUES(post_id),
                                    data_agendada = VALUES(data_agendada)
            """,
            (_caminho_local(nome), status, post_id, data_agendada),
        )
        return
    _sb(
        "POST", "/rest/v1/midias",
        params={"on_conflict": "nome"},
        headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        json={
            "nome": nome, "status": status, "post_id": post_id,
            "data_agendada": data_agendada.isoformat(timespec="seconds") if data_agendada else None,
        },
    )


def reservar(nome: str) -> None:
    """Marca como 'pendente' se a mídia ainda não tiver registro."""
    if registro(nome) is None:
        definir_status(nome, "pendente")


def apagar_midia(nome: str) -> None:
    """Apaga o arquivo do armazenamento (pasta local ou bucket do Supabase) e o registro no banco."""
    nome = nome_seguro(nome)
    _cache_links.pop(nome, None)
    if modo() == "local":
        try:
            os.remove(_caminho_local(nome))
        except FileNotFoundError:
            pass
        _mysql_executar("DELETE FROM historico_posts WHERE filepath = %s", (_caminho_local(nome),))
        return
    try:
        _sb("DELETE", f"/storage/v1/object/{_sb_obj(nome)}")
    except ErroBanco as e:
        if getattr(e, "status", None) not in (400, 404):  # já não existia
            raise
    _sb("DELETE", "/rest/v1/midias", params={"nome": f"eq.{nome}"})


# ============================================================ API pública: configurações

def ler_config(chave: str, padrao=None):
    """chave: 'horarios' (ou o antigo 'horario'), 'resumo' ou 'conexao_facebook'."""
    if modo() == "local":
        if chave == "resumo":
            try:
                with open(_arquivo_resumo(), encoding="utf-8") as f:
                    return f.read()
            except OSError:
                return padrao
        if chave == "conexao_facebook":
            try:
                with open(ARQUIVO_CONEXAO_LOCAL, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                return padrao
        try:
            with open(ARQUIVO_CONFIG_LOCAL, encoding="utf-8") as f:
                return json.load(f).get(chave, padrao)
        except (OSError, ValueError):
            return padrao
    linhas = _sb("GET", "/rest/v1/configuracoes", params={"select": "valor", "chave": f"eq.{chave}"}).json()
    return linhas[0]["valor"] if linhas else padrao


def salvar_config(chave: str, valor) -> None:
    if modo() == "local":
        if chave == "resumo":
            with open(_arquivo_resumo(), "w", encoding="utf-8") as f:
                f.write(valor)
            return
        if chave == "conexao_facebook":
            # Criado já com permissão 600 (só o dono do computador lê).
            temporario = ARQUIVO_CONEXAO_LOCAL + ".tmp"
            fd = os.open(temporario, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(valor, f, ensure_ascii=False)
            os.replace(temporario, ARQUIVO_CONEXAO_LOCAL)
            return
        try:
            with open(ARQUIVO_CONFIG_LOCAL, encoding="utf-8") as f:
                dados = json.load(f)
        except (OSError, ValueError):
            dados = {}
        dados[chave] = valor
        with open(ARQUIVO_CONFIG_LOCAL, "w", encoding="utf-8") as f:
            json.dump(dados, f, ensure_ascii=False, indent=2)
        return
    _sb(
        "POST", "/rest/v1/configuracoes",
        params={"on_conflict": "chave"},
        headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        json={"chave": chave, "valor": valor},
    )


def apagar_config(chave: str) -> None:
    if modo() == "local":
        if chave == "conexao_facebook":
            try:
                os.remove(ARQUIVO_CONEXAO_LOCAL)
            except FileNotFoundError:
                pass
            return
        salvar_config(chave, None)
        return
    _sb("DELETE", "/rest/v1/configuracoes", params={"chave": f"eq.{chave}"})


def verificar() -> bool:
    """Consulta leve, usada pelo /saude (mantém o projeto grátis do Supabase acordado)."""
    if modo() == "local":
        return True
    _sb("GET", "/rest/v1/configuracoes", params={"select": "chave", "limit": "1"})
    return True
