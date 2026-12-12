from google.adk.agents.llm_agent import Agent
from google import genai
from google.genai import types
import asyncio
from datetime import datetime, timedelta
import os
import random
import time
import requests

try:  # dentro do pacote (adk run/web) ou como módulo solto (painel.py)
    from . import facebook_conexao, repositorio
except ImportError:
    import facebook_conexao
    import repositorio
ErroBanco = repositorio.ErroBanco

try:
    from google.adk.models.google_llm import Gemini
except Exception:  # versão do ADK sem esse caminho de import
    Gemini = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# --- Configuração (variáveis de ambiente / .env carregado pelo `adk run`) -----
# Onde ficam mídias, histórico e configurações: ver repositorio.py (ARMAZENAMENTO=local|supabase).
META_API_VERSION = os.getenv("META_API_VERSION", "v26.0")  # v19.0 expirou em 21/05/2026
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
# Usado quando o modelo principal responde "sobrecarregado" (503) várias vezes seguidas.
GEMINI_MODEL_RESERVA = os.getenv("GEMINI_MODEL_RESERVA", "gemini-3.5-flash-lite")
BRIEFING_NEGOCIO = os.getenv(
    "BRIEFING_NEGOCIO",
    "Negócio local. Tom próximo e direto. Termine com uma chamada para falar no WhatsApp.",
)


def _briefing() -> str:
    """Resumo do negócio salvo pelo painel, ou BRIEFING_NEGOCIO se ainda não houver."""
    try:
        texto = (repositorio.ler_config("resumo", "") or "").strip()
    except ErroBanco:
        texto = ""
    return texto or BRIEFING_NEGOCIO


EXTENSOES_FOTO = repositorio.EXTENSOES_FOTO
EXTENSOES_VIDEO = repositorio.EXTENSOES_VIDEO
EXTENSOES_VALIDAS = repositorio.EXTENSOES_VALIDAS
MIME_TYPES = repositorio.MIME_TYPES
LIMITE_INLINE_BYTES = 20 * 1024 * 1024  # acima disso o Gemini recebe via Files API
# Legendas geradas por gerar_legenda, por nome de arquivo. A publicação usa esta cópia exata,
# porque o texto repassado pelo modelo do agente pode corromper emojis (aparecem como "�").
_LEGENDAS: dict[str, str] = {}

# Tempo máximo (segundos) de cada chamada do Gemini ao gerar a legenda.
TIMEOUT_LEGENDA_S = int(os.getenv("GEMINI_TIMEOUT_LEGENDA_S", "30"))

# Status no banco:
#   pendente   -> reservada, ainda não enviada à Meta (pode ser escolhida de novo)
#   publicando -> envio à Meta iniciado; NUNCA é escolhida de novo automaticamente
#   publicado  -> confirmada, com post_id
#   agendado   -> aceita pela Meta para sair em data_agendada, com post_id

# Janela aceita pela Meta para scheduled_publish_time.
AGENDAMENTO_MINIMO = timedelta(minutes=10)
AGENDAMENTO_MAXIMO = timedelta(days=30)


def varrer_proxima_midia() -> str:
    """Olha as fotos e vídeos guardados, consulta o histórico e retorna o NOME do
    próximo arquivo que ainda não foi publicado nem agendado.

    Returns:
        O nome do próximo arquivo, ou uma mensagem explicando que não há mídia disponível.
    """
    try:
        arquivos = [a["nome"] for a in repositorio.listar_arquivos()]
        if not arquivos:
            return "Nenhuma foto ou vídeo encontrado. Envie mídias pelo painel ou coloque na pasta de mídias."
        historico = repositorio.registros()
    except ErroBanco as e:
        return f"Erro ao ler as mídias ou o histórico: {e}"

    travadas, disponiveis = [], []
    for nome in arquivos:
        status = (historico.get(nome) or {}).get("status")
        if status in ("publicado", "agendado"):
            continue
        # Envio iniciado e não confirmado: pode já estar no ar, então não repete.
        if status == "publicando":
            travadas.append(nome)
            continue
        disponiveis.append(nome)

    if disponiveis:
        # Sorteia entre todas as mídias que ainda não foram publicadas.
        nome = random.choice(disponiveis)
        try:
            repositorio.reservar(nome)
        except ErroBanco as e:
            return f"Erro ao reservar a mídia: {e}"
        return f"Próxima mídia encontrada. nome_arquivo: {nome}"

    if travadas:
        return (
            "Não há mídia nova. Estas ficaram com envio não confirmado (status 'publicando'): "
            f"{', '.join(travadas)}. Confira na Página se o post existe e corrija o status no banco "
            "para 'publicado' ou 'pendente'."
        )
    return "Todas as mídias já foram publicadas."


def _erro_temporario(e: Exception) -> bool:
    """True para sobrecarga/limite de taxa do Gemini (vale a pena tentar de novo)."""
    texto = str(e).lower()
    return any(
        t in texto
        for t in (
            "503", "unavailable", "overloaded", "429", "resource_exhausted", "500", "internal",
            "504", "deadline", "timeout", "timed out",
        )
    )


def _gerar_com_retentativa(client, contents) -> str:
    """Chama o Gemini com espera progressiva; se a sobrecarga persistir, usa o modelo reserva."""
    ultimo_erro = None
    for modelo in dict.fromkeys([GEMINI_MODEL, GEMINI_MODEL_RESERVA]):
        for tentativa, espera in enumerate((0, 3), start=1):
            time.sleep(espera)
            print(f"[legenda] {modelo}, tentativa {tentativa}...", flush=True)
            try:
                resposta = client.models.generate_content(model=modelo, contents=contents)
                return (resposta.text or "").strip()
            except Exception as e:
                ultimo_erro = e
                print(f"[legenda] {modelo} falhou: {str(e)[:150]}", flush=True)
                if not _erro_temporario(e):
                    raise
    raise ultimo_erro


def gerar_legenda(nome_arquivo: str, instrucoes_extras: str = "") -> str:
    """Envia a foto ou vídeo ao Gemini para que ele VEJA a mídia e escreva a
    legenda de vendas com base no briefing do negócio.

    Args:
        nome_arquivo: O nome do arquivo retornado por varrer_proxima_midia.
        instrucoes_extras: Ajustes pedidos pelo usuário (ex.: "mais curta"). Opcional.

    Returns:
        O texto da legenda, ou uma mensagem de erro começando com "Erro".
    """
    nome = repositorio.nome_seguro(nome_arquivo)
    mime = MIME_TYPES.get(os.path.splitext(nome)[1].lower())
    if not mime:
        return f"Erro: Extensão não suportada: {nome}"

    prompt = (
        "Você é um copywriter de redes sociais. Analise a mídia anexada e escreva UMA "
        "legenda de vendas *curta* e atraente em português do Brasil para o Facebook.\n"
        f"Resumo do negócio:\n{_briefing()}\n"
        "Regras: fale do que realmente aparece na mídia; no máximo 600 caracteres; até 3 "
        "emojis; sem markdown; não invente preços nem promoções. Responda só com a legenda."
    )
    if instrucoes_extras:
        prompt += f"\nAjustes pedidos (prioridade): {instrucoes_extras}"

    try:
        with repositorio.arquivo_local(nome) as caminho:
            client = genai.Client(http_options=types.HttpOptions(timeout=TIMEOUT_LEGENDA_S * 1000))
            if os.path.getsize(caminho) <= LIMITE_INLINE_BYTES:
                with open(caminho, "rb") as f:
                    midia = types.Part.from_bytes(data=f.read(), mime_type=mime)
            else:
                midia = client.files.upload(file=caminho, config={"mime_type": mime})
                limite = time.monotonic() + 300
                while getattr(midia.state, "name", str(midia.state)) != "ACTIVE":
                    if getattr(midia.state, "name", "") == "FAILED" or time.monotonic() > limite:
                        return "Erro: O Gemini não conseguiu processar o vídeo."
                    time.sleep(3)
                    midia = client.files.get(name=midia.name)

            legenda = _gerar_com_retentativa(client, [midia, prompt]).strip('"').strip()
        if not legenda:
            return "Erro: O Gemini retornou uma legenda vazia."
        _LEGENDAS[nome] = legenda
        return legenda
    except FileNotFoundError:
        return f"Erro: O arquivo de mídia não foi encontrado: {nome}"
    except Exception as e:
        return f"Erro ao gerar a legenda com o Gemini: {e}"


def publicar_no_facebook(caption: str, nome_arquivo: str) -> str:
    """Publica uma foto ou vídeo na Página do Facebook via Graph API da Meta
    e atualiza o estado da publicação no banco MySQL.

    Args:
        caption: A legenda/copy de vendas para acompanhar a mídia.
        nome_arquivo: O nome do arquivo retornado por varrer_proxima_midia.

    Returns:
        Uma mensagem informando sucesso ou o motivo da falha.
    """
    # Usa a cópia exata gerada por gerar_legenda (o texto repassado pelo modelo pode corromper emojis).
    caption = _LEGENDAS.get(repositorio.nome_seguro(nome_arquivo)) or caption
    return publicar_midia(nome_arquivo, caption)


def validar_agendamento(agendar_para: datetime) -> str | None:
    """Retorna a mensagem de erro se a data estiver fora da janela da Meta, ou None se valer."""
    agora = repositorio.agora()
    if agendar_para < agora + AGENDAMENTO_MINIMO:
        return "Erro: O agendamento precisa ser para pelo menos 10 minutos a partir de agora."
    if agendar_para > agora + AGENDAMENTO_MAXIMO:
        return "Erro: O Facebook só aceita agendar até 30 dias à frente."
    return None


def publicar_midia(nome_arquivo: str, caption: str, agendar_para: datetime | None = None) -> str:
    """Envia a mídia à Página do Facebook, na hora ou agendada.

    Args:
        nome_arquivo: Nome do arquivo na pasta de mídias.
        caption: Texto que acompanha a mídia (enviado sem alterações).
        agendar_para: Data/hora com fuso para a Meta publicar sozinha. None publica agora.
    """
    # 1º: Página conectada pelo login oficial (painel). 2º: variáveis do .env (modo desenvolvedor).
    conexao = facebook_conexao.credenciais()
    if conexao:
        page_id, token = conexao
    else:
        page_id = os.environ.get("FACEBOOK_PAGE_ID")
        token = os.environ.get("FACEBOOK_PAGE_ACCESS_TOKEN")
    if not page_id or not token:
        return "Erro: Nenhuma Página do Facebook conectada. Conecte sua Página no painel."

    nome = repositorio.nome_seguro(nome_arquivo)
    ext = os.path.splitext(nome)[1].lower()
    if ext not in EXTENSOES_VALIDAS:
        return f"Erro: Extensão não suportada: {ext}"
    is_video = ext in EXTENSOES_VIDEO

    if agendar_para is not None:
        agendar_para = repositorio.para_fuso(agendar_para)  # sem fuso = hora do negócio
        erro = validar_agendamento(agendar_para)
        if erro:
            return erro

    try:
        if not repositorio.existe_arquivo(nome):
            return f"Erro: O arquivo de mídia não foi encontrado: {nome}"
        row = repositorio.registro(nome)
        if row and row["status"] == "publicado":
            return f"Esta mídia já foi publicada (ID do Post: {row['post_id']}). Nada foi enviado."
        if row and row["status"] == "agendado":
            return f"Esta mídia já está agendada (ID do Post: {row['post_id']}). Nada foi enviado."
        if row and row["status"] == "publicando":
            return (
                "Esta mídia tem um envio anterior não confirmado. Confira na Página se o post existe "
                "antes de tentar de novo. Nada foi enviado."
            )
        repositorio.definir_status(nome, "publicando")
    except ErroBanco as e:
        return f"Erro no banco antes de publicar (nada foi enviado ao Facebook): {e}"

    if is_video:
        url = f"https://graph-video.facebook.com/{META_API_VERSION}/{page_id}/videos"
        payload = {"description": caption, "access_token": token}
        timeout = 900
    else:
        url = f"https://graph.facebook.com/{META_API_VERSION}/{page_id}/photos"
        payload = {"caption": caption, "access_token": token}
        timeout = 180

    if facebook_conexao.configurado():
        payload["appsecret_proof"] = facebook_conexao._prova(token)

    if agendar_para is not None:
        payload["published"] = "false"
        payload["scheduled_publish_time"] = str(int(agendar_para.timestamp()))
        payload["unpublished_content_type"] = "SCHEDULED"

    try:
        with repositorio.arquivo_local(nome) as media_path:
            with open(media_path, "rb") as media_file:
                response = requests.post(
                    url, data=payload, files={"source": (nome, media_file, MIME_TYPES[ext])}, timeout=timeout
                )
    except FileNotFoundError:
        _liberar_para_nova_tentativa(nome)
        return f"Erro: O arquivo de mídia não foi encontrado: {nome}"
    except ErroBanco as e:
        _liberar_para_nova_tentativa(nome)
        return f"Erro ao buscar a mídia (nada foi enviado ao Facebook): {e}"
    except requests.exceptions.ConnectionError:
        _liberar_para_nova_tentativa(nome)
        return "Erro: Sem conexão com a Graph API do Facebook. Nada foi publicado; tente de novo."
    except requests.exceptions.Timeout:
        return (
            "Erro: A chamada para a Graph API excedeu o tempo limite. O post PODE ter sido criado; "
            "confira na Página. A mídia ficou com status 'publicando' e não será reenviada sozinha."
        )
    except Exception as e:
        return (
            f"Erro inesperado no upload para o Facebook: {type(e).__name__}. Confira na Página se o post "
            "foi criado; a mídia ficou com status 'publicando'."
        )

    try:
        res_data = response.json()
    except ValueError:
        res_data = {}

    if response.status_code != 200 or "error" in res_data:
        # A Meta recusou: nada foi publicado, pode tentar de novo.
        _liberar_para_nova_tentativa(nome)
        erro = res_data.get("error") if isinstance(res_data.get("error"), dict) else {}
        if erro.get("code") == 190 and conexao:
            # Token expirado ou acesso removido pela pessoa: pede nova conexão.
            facebook_conexao.marcar_invalida()
            return "Erro: A conexão com sua Página do Facebook expirou ou foi removida. Conecte de novo no painel."
        erro_msg = erro.get("message") or response.text[:300]
        return f"Falha na Graph API da Meta: {erro_msg}"

    post_id = res_data.get("post_id") or res_data.get("id")
    status = "agendado" if agendar_para is not None else "publicado"
    # Guarda quando saiu (ou vai sair) para aparecer na semana e na agenda do painel.
    data_local = (agendar_para or repositorio.agora()).replace(tzinfo=None)

    try:
        repositorio.definir_status(nome, status, post_id, data_local)
    except ErroBanco as e:
        return (
            f"Mídia enviada ao Facebook (ID do Post: {post_id}), mas houve erro ao atualizar o "
            f"banco: {e}. Ela ficou como 'publicando' e NÃO será postada de novo; ajuste o status "
            f"para '{status}' no banco."
        )

    if agendar_para is not None:
        return (
            f"Sucesso! Mídia agendada para {data_local:%d/%m/%Y %H:%M}. ID do Post: {post_id}"
        )
    return f"Sucesso! Mídia publicada na página do Facebook. ID do Post: {post_id}"


def _liberar_para_nova_tentativa(nome: str) -> None:
    """Volta a mídia para 'pendente' quando é certo que nada foi publicado."""
    try:
        repositorio.definir_status(nome, "pendente")
    except ErroBanco:
        pass


TIMEOUT_PRIMEIRA_RESPOSTA = float(os.getenv("GEMINI_TIMEOUT_S", "25"))


def _opcoes_retry(tentativas: int):
    return types.HttpRetryOptions(attempts=tentativas, initial_delay=2, exp_base=2)


if Gemini is not None:

    class GeminiComReserva(Gemini):
        """Gemini que cai para um modelo reserva quando o principal está sobrecarregado."""

        reserva: str = GEMINI_MODEL_RESERVA

        async def generate_content_async(self, llm_request, stream=False):
            ja_emitiu = False
            gen = super().generate_content_async(llm_request, stream)
            try:
                while True:
                    try:
                        if ja_emitiu:
                            resp = await gen.__anext__()
                        else:
                            # Limita a espera pela 1ª resposta (inclui os retries internos).
                            resp = await asyncio.wait_for(
                                gen.__anext__(), timeout=TIMEOUT_PRIMEIRA_RESPOSTA
                            )
                    except StopAsyncIteration:
                        return
                    ja_emitiu = True
                    yield resp
            except Exception as e:
                # Se já enviou parte da resposta (streaming), trocar de modelo duplicaria conteúdo.
                estourou = isinstance(e, asyncio.TimeoutError)
                if ja_emitiu or not (estourou or _erro_temporario(e)):
                    raise
                motivo = "demorou demais" if estourou else "indisponível"
                print(f"[aviso] {self.model} {motivo}; usando {self.reserva}", flush=True)
                try:
                    await gen.aclose()
                except Exception:
                    pass

            llm_request.model = self.reserva
            try:
                modelo_reserva = Gemini(model=self.reserva, retry_options=_opcoes_retry(5))
            except Exception:
                modelo_reserva = Gemini(model=self.reserva)
            async for resp in modelo_reserva.generate_content_async(llm_request, stream):
                yield resp


def _modelo_do_agente():
    """Principal com poucas tentativas (troca rápido) e reserva automática em caso de 503/429."""
    if Gemini is None:
        return GEMINI_MODEL
    try:
        return GeminiComReserva(model=GEMINI_MODEL, retry_options=_opcoes_retry(2))
    except Exception:
        try:
            return GeminiComReserva(model=GEMINI_MODEL)
        except Exception:
            return GEMINI_MODEL


root_agent = Agent(
    model=_modelo_do_agente(),
    name="profissional_captacao_lead",
    description="Agente autônomo para automação de publicações em mídias sociais.",
    instruction=(
        "Você é um assistente de automação de mídias sociais. "
        "Quando o usuário digitar 'fazer' ou pedir uma postagem, siga este fluxo: "
        "1) chame varrer_proxima_midia para descobrir qual mídia postar; "
        "2) se ela retornar um nome_arquivo, chame gerar_legenda com esse nome EXATO; "
        "3) se a legenda não começar com 'Erro', chame publicar_no_facebook com a legenda "
        "retornada, sem alterá-la, e o mesmo nome_arquivo; "
        "4) informe ao usuário o resultado, repetindo a mensagem da ferramenta. "
        "Nunca escreva a legenda por conta própria e nunca invente nomes de arquivo ou IDs. "
        "Se não houver mídia disponível ou alguma ferramenta retornar erro, apenas avise o "
        "usuário e não publique nada."
    ),
    tools=[varrer_proxima_midia, gerar_legenda, publicar_no_facebook],
)