"""Painel web local para escolher mídia, gerar legenda e publicar ou agendar no Facebook.

Uso (de qualquer pasta):
    python my_first_agent/painel.py
Depois abra http://127.0.0.1:8080 no navegador (deixe o terminal aberto).

Usa só a biblioteca padrão do Python + as funções do agent.py. Escuta apenas em
127.0.0.1, então só este computador acessa o painel.
"""
import filecmp
import json
import mimetypes
import os
import shutil
import sys
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# O agent.py lê as variáveis na importação, então o .env precisa ser carregado antes.
try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(BASE_DIR, ".env"))
except ImportError:
    pass

sys.path.insert(0, BASE_DIR)
import agent  # noqa: E402
import facebook_conexao  # noqa: E402

PORTA = int(os.getenv("PAINEL_PORTA", "8080"))
INDEX_HTML = os.path.join(BASE_DIR, "web", "index.html")
ARQUIVO_CONFIG = os.path.join(BASE_DIR, "config_postagem.json")

# Último erro da conexão com o Facebook, lido uma vez pela página (não vai na URL).
_erro_conexao: dict = {}

# Andamento do agendamento diário (roda em segundo plano; a página consulta a cada 2 s).
_progresso = {"rodando": False, "total": 0, "feitos": 0, "atual": "", "resultados": [], "aviso": ""}
_trava = threading.Lock()


def ler_config() -> dict:
    try:
        with open(ARQUIVO_CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def salvar_config(config: dict) -> None:
    with open(ARQUIVO_CONFIG, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def ler_resumo() -> str:
    try:
        with open(agent.ARQUIVO_RESUMO, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def proximos_horarios(horario: str, quantidade: int) -> list[datetime]:
    """Um horário por dia, começando no 1º dia livre, dentro da janela da Meta (10 min a 30 dias).

    Dias que já têm post agendado no banco são pulados, para não postar duas vezes no mesmo dia.
    """
    hora, minuto = (int(x) for x in horario.split(":"))
    agora = datetime.now().astimezone()
    dias_ocupados = set()
    conn = agent._conectar()
    try:
        cur = conn.cursor()
        cur.execute("SELECT data_agendada FROM historico_posts WHERE status = 'agendado'")
        for (data,) in cur.fetchall():
            if data:
                dias_ocupados.add(data.date())
    finally:
        conn.close()

    horarios = []
    dia = agora.replace(hour=hora, minute=minuto, second=0, microsecond=0)
    while len(horarios) < quantidade:
        if dia > agora + agent.AGENDAMENTO_MAXIMO:
            break
        if dia >= agora + agent.AGENDAMENTO_MINIMO + timedelta(minutes=2) and dia.date() not in dias_ocupados:
            horarios.append(dia)
        dia += timedelta(days=1)
    return horarios


def _agendar_em_segundo_plano(horario: str) -> None:
    def registrar(nome, ok, msg):
        with _trava:
            _progresso["resultados"].append({"nome": nome, "ok": ok, "mensagem": msg})
            _progresso["feitos"] += 1

    try:
        novas = [m["nome"] for m in listar_midias() if m["status"] == "nova"]
        horarios = proximos_horarios(horario, len(novas))
        sobra = len(novas) - len(horarios)
        with _trava:
            _progresso["total"] = len(horarios)
            if not novas:
                _progresso["aviso"] = "Não há mídias novas para agendar."
            elif sobra > 0:
                _progresso["aviso"] = (
                    f"{sobra} mídia(s) ficaram para depois: o Facebook só aceita agendar até 30 dias "
                    "à frente. Volte daqui a alguns dias e clique em agendar de novo."
                )

        pendentes = list(novas)
        for quando in horarios:
            # Se uma mídia falhar, tenta a próxima no mesmo dia, para não deixar dia vazio.
            while pendentes:
                nome = pendentes.pop(0)
                with _trava:
                    _progresso["atual"] = f"{nome} → {quando:%d/%m %H:%M}"
                legenda = agent.gerar_legenda(nome)
                if legenda.startswith("Erro"):
                    registrar(nome, False, legenda)
                    continue
                msg = agent.publicar_midia(nome, legenda, quando)
                registrar(nome, msg.startswith("Sucesso"), msg)
                if msg.startswith("Sucesso"):
                    break
    except Exception as e:
        with _trava:
            _progresso["aviso"] = f"Erro: {e}"
    finally:
        with _trava:
            _progresso["rodando"] = False
            _progresso["atual"] = ""


def listar_midias() -> list[dict]:
    """Todas as mídias da pasta, com o status registrado no banco."""
    os.makedirs(agent.PASTA_MIDIAS, exist_ok=True)
    nomes = sorted(
        f for f in os.listdir(agent.PASTA_MIDIAS) if f.lower().endswith(agent.EXTENSOES_VALIDAS)
    )
    registros = {}
    conn = agent._conectar()
    try:
        cur = conn.cursor()
        cur.execute("SELECT filepath, status, post_id, data_agendada FROM historico_posts")
        for filepath, status, post_id, data_agendada in cur.fetchall():
            registros[os.path.basename(filepath)] = (status, post_id, data_agendada)
    finally:
        conn.close()

    agora = datetime.now()
    midias = []
    for nome in nomes:
        status, post_id, data_agendada = registros.get(nome, ("nova", None, None))
        if status == "pendente":
            status = "nova"  # só foi sorteada pelo agente, nada foi enviado
        if status == "agendado" and data_agendada and data_agendada <= agora:
            status = "publicado"  # a Meta já publicou na hora marcada
        midias.append(
            {
                "nome": nome,
                "video": nome.lower().endswith(agent.EXTENSOES_VIDEO),
                "status": status,
                "post_id": post_id,
                "data_agendada": data_agendada.strftime("%Y-%m-%dT%H:%M") if data_agendada else None,
            }
        )
    return midias


class Painel(BaseHTTPRequestHandler):
    def _json(self, dados, codigo=200):
        corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _host_local(self) -> bool:
        """Só aceita o painel aberto como localhost/127.0.0.1 (protege contra DNS rebinding)."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("localhost", "127.0.0.1", "::1")

    def _post_confiavel(self) -> bool:
        """POST só da própria página: outro site aberto no navegador não consegue disparar ações."""
        origem = self.headers.get("Origin")
        if origem:
            hostname = (urlparse(origem).hostname or "").lower()
            if hostname not in ("localhost", "127.0.0.1", "::1"):
                return False
        # Cabeçalho próprio obriga o navegador a fazer "preflight", que este servidor não autoriza.
        return self.headers.get("X-Vitrine") == "1"

    def _redirecionar(self, destino: str):
        self.send_response(302)
        self.send_header("Location", destino)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _retorno_facebook(self, query: dict):
        """Volta do diálogo oficial da Meta."""
        if query.get("error"):
            motivo = query.get("error_reason", [""])[0]
            situacao = "cancelado" if motivo == "user_denied" or query["error"][0] == "access_denied" else "erro"
            self._redirecionar(f"/?conexao={situacao}#conectar")
            return
        try:
            resultado = facebook_conexao.concluir_login(
                query.get("code", [""])[0], query.get("state", [""])[0]
            )
        except facebook_conexao.ErroConexao as e:
            _erro_conexao.update(mensagem=str(e), de_novo=bool(getattr(e, "pedir_de_novo", False)))
            self._redirecionar("/?conexao=erro#conectar")
            return
        self._redirecionar(f"/?conexao={'ok' if resultado['etapa'] == 'conectada' else 'escolher'}#conectar")

    def _ler_json(self) -> dict:
        tamanho = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(tamanho) or b"{}")

    def do_GET(self):
        if not self._host_local():
            self.send_error(403)
            return
        url = urlparse(self.path)
        caminho = url.path
        if caminho == "/conectar/facebook":
            try:
                destino = facebook_conexao.url_de_login(pedir_de_novo=bool(parse_qs(url.query).get("de_novo")))
            except facebook_conexao.ErroConexao as e:
                _erro_conexao.update(mensagem=str(e), de_novo=False)
                self._redirecionar("/?conexao=erro#conectar")
                return
            self._redirecionar(destino)
        elif caminho == "/conectar/facebook/retorno":
            self._retorno_facebook(parse_qs(url.query))
        elif caminho == "/api/facebook/status":
            dados = facebook_conexao.status()
            dados["paginas"] = facebook_conexao.paginas_para_escolher()
            if _erro_conexao:
                dados["erro_conexao"] = dict(_erro_conexao)
                _erro_conexao.clear()
            self._json(dados)
        elif caminho == "/":
            with open(INDEX_HTML, "rb") as f:
                corpo = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
        elif caminho == "/configurar":
            # Endereço antigo: tudo agora fica na página principal.
            self.send_response(302)
            self.send_header("Location", "/#configurar")
            self.end_headers()
        elif caminho == "/api/config":
            try:
                midias = listar_midias()
            except Exception as e:
                self._json({"erro": f"Erro ao ler mídias/banco: {e}"}, 500)
                return
            contagem = {}
            for m in midias:
                contagem[m["status"]] = contagem.get(m["status"], 0) + 1
            self._json(
                {
                    "horario": ler_config().get("horario", ""),
                    "resumo": ler_resumo(),
                    "contagem": contagem,
                }
            )
        elif caminho == "/api/progresso":
            with _trava:
                self._json(dict(_progresso, resultados=list(_progresso["resultados"])))
        elif caminho == "/api/midias":
            try:
                self._json({"midias": listar_midias()})
            except Exception as e:
                self._json({"erro": f"Erro ao ler mídias/banco: {e}"}, 500)
        elif caminho.startswith("/midia/"):
            # _caminho_da_midia usa só o nome final: impede sair da pasta de mídias.
            arquivo = agent._caminho_da_midia(unquote(caminho[len("/midia/"):]))
            if not arquivo.lower().endswith(agent.EXTENSOES_VALIDAS) or not os.path.isfile(arquivo):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header(
                "Content-Type", mimetypes.guess_type(arquivo)[0] or "application/octet-stream"
            )
            self.send_header("Content-Length", str(os.path.getsize(arquivo)))
            self.end_headers()
            with open(arquivo, "rb") as f:
                try:
                    shutil.copyfileobj(f, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # navegador cancelou (comum com vídeo)
        else:
            self.send_error(404)

    def do_POST(self):
        if not self._host_local() or not self._post_confiavel():
            self.send_error(403)
            return
        url = urlparse(self.path)
        caminho = url.path
        if caminho == "/api/upload":
            self._receber_arquivo(parse_qs(url.query).get("nome", [""])[0])
            return
        try:
            dados = self._ler_json()
        except ValueError:
            self._json({"erro": "JSON inválido."}, 400)
            return

        if caminho.startswith("/api/facebook/"):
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
            return

        if caminho in ("/api/publicar", "/api/agendar_diario") and not facebook_conexao.credenciais():
            self._json(
                {"erro": "Conecte sua Página do Facebook antes de agendar.", "precisa_conectar": True}, 409
            )
            return

        if caminho == "/api/legenda":
            texto = agent.gerar_legenda(dados.get("nome", ""), dados.get("instrucoes", ""))
            if texto.startswith("Erro"):
                self._json({"erro": texto}, 502)
            else:
                self._json({"legenda": texto})

        elif caminho == "/api/publicar":
            nome = dados.get("nome", "")
            legenda = (dados.get("legenda") or "").strip()
            if not legenda:
                self._json({"erro": "Escreva ou gere uma legenda antes de publicar."}, 400)
                return
            agendar_para = None
            if dados.get("data_hora"):
                try:
                    # "2026-12-10T14:30" vindo do navegador = hora local deste computador.
                    agendar_para = datetime.fromisoformat(dados["data_hora"]).astimezone()
                except ValueError:
                    self._json({"erro": "Data/hora inválida."}, 400)
                    return
            msg = agent.publicar_midia(nome, legenda, agendar_para)
            if msg.startswith("Sucesso"):
                self._json({"mensagem": msg})
            else:
                self._json({"erro": msg}, 400)
        elif caminho == "/api/resumo":
            texto = (dados.get("texto") or "").strip()
            if not texto:
                self._json({"erro": "O arquivo resumo está vazio."}, 400)
                return
            with open(agent.ARQUIVO_RESUMO, "w", encoding="utf-8") as f:
                f.write(texto + "\n")
            self._json({"mensagem": "Resumo salvo."})

        elif caminho == "/api/agendar_diario":
            horario = dados.get("horario", "")
            try:
                hora, minuto = (int(x) for x in horario.split(":"))
                assert 0 <= hora <= 23 and 0 <= minuto <= 59
            except (ValueError, AssertionError):
                self._json({"erro": "Horário inválido. Use HH:MM."}, 400)
                return
            if not ler_resumo().strip():
                self._json({"erro": "Envie o arquivo resumo antes de agendar."}, 400)
                return
            with _trava:
                if _progresso["rodando"]:
                    self._json({"erro": "Já existe um agendamento em andamento."}, 409)
                    return
                _progresso.update(
                    rodando=True, total=0, feitos=0, atual="", resultados=[], aviso=""
                )
            salvar_config({**ler_config(), "horario": f"{hora:02d}:{minuto:02d}"})
            threading.Thread(
                target=_agendar_em_segundo_plano, args=(f"{hora:02d}:{minuto:02d}",), daemon=True
            ).start()
            self._json({"mensagem": "Agendamento iniciado."})
        else:
            self.send_error(404)

    def _receber_arquivo(self, nome_original: str):
        """Grava um arquivo enviado pela página na pasta de mídias (corpo = bytes do arquivo)."""
        nome = os.path.basename(unquote(nome_original).replace("\\", "/")).strip()
        tamanho = int(self.headers.get("Content-Length") or 0)
        if not nome or not nome.lower().endswith(agent.EXTENSOES_VALIDAS):
            self.rfile.read(tamanho)
            self._json({"erro": f"Tipo de arquivo não aceito: {nome}"}, 400)
            return
        os.makedirs(agent.PASTA_MIDIAS, exist_ok=True)
        destino = os.path.join(agent.PASTA_MIDIAS, nome)
        temporario = destino + ".parcial"
        restante = tamanho
        with open(temporario, "wb") as f:
            while restante > 0:
                bloco = self.rfile.read(min(1024 * 1024, restante))
                if not bloco:
                    break
                f.write(bloco)
                restante -= len(bloco)
        if restante > 0:
            os.remove(temporario)
            self._json({"erro": f"Envio de {nome} interrompido."}, 400)
            return
        if os.path.exists(destino):
            if filecmp.cmp(temporario, destino, shallow=False):
                os.remove(temporario)
                self._json({"mensagem": "já existia", "nome": nome})
                return
            # Mesmo nome, conteúdo diferente: guarda com outro nome em vez de sobrescrever.
            base, ext = os.path.splitext(nome)
            n = 2
            while os.path.exists(os.path.join(agent.PASTA_MIDIAS, f"{base}_{n}{ext}")):
                n += 1
            nome = f"{base}_{n}{ext}"
            destino = os.path.join(agent.PASTA_MIDIAS, nome)
        os.replace(temporario, destino)
        self._json({"mensagem": "enviado", "nome": nome})

    def log_message(self, formato, *args):
        if "/midia/" in self.path or "/api/progresso" in self.path:  # menos ruído no terminal
            return
        if "/conectar/facebook/retorno" in self.path:
            # Nunca grava o `code` de autorização no terminal.
            args = tuple(
                a.split("?", 1)[0] + "?…" if isinstance(a, str) and "/conectar/facebook/retorno" in a else a
                for a in args
            )
        super().log_message(formato, *args)


def main():
    servidor = ThreadingHTTPServer(("127.0.0.1", PORTA), Painel)
    print(f"Painel rodando em http://127.0.0.1:{PORTA}  (Ctrl+C para parar)", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
