#!/usr/bin/env python3
"""Temporizador da Empresa 3.0.

Quem acorda o trabalho e o relogio do sistema (systemd timer), nao um
agente. Cada varredura:
1. Recupera trabalhos cuja reserva expirou sem sinal de vida
   (regista em e30_recuperacoes e troca o servico sugerido).
2. Pega no proximo trabalho pendente (prioridade, depois antiguidade).
   Se a fila estiver vazia, puxa uma tarefa minima do stock.
3. Executa-o atraves do router central de chaves.
4. Passa a resposta pela porta de aceitação (recusa/vazio/curto ou
   texto sem evidência de execução NAO conclui — ver bloco abaixo).
   So conclui, e sempre como 'concluido' a aguardar revisão, nunca
   'publicado'. Falhas marcam falha; a 3.a falha estaciona.

Uso:
  temporizador.py varrer        # uma varredura completa
  temporizador.py --so-pegar    # pega no proximo trabalho e nao executa
                                # (simula um trabalhador que morre a meio)
  temporizador.py servico [seg] # ciclo continuo (defeito 180s)
"""
import contextlib
import faulthandler
import json
import os
import pathlib
import re
import signal
import socket
import sys
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent
SUPABASE_URL = os.environ.get(
    "E30_SUPABASE_URL", "https://octpzhxlfusxolwuviwq.supabase.co/rest/v1")
ANON_FILE = pathlib.Path(os.environ.get(
    "E30_ANON_FILE", str(pathlib.Path.home() / "workspace/empresa/vm-fila/.anon-key")))
ROUTER = os.environ.get("E30_ROUTER_URL", "http://127.0.0.1:8790/chat")
EU = "temporizador"

TIMEOUT_RPC = 30            # inatividade do socket
TOTAL_RPC = 45              # limite total por tentativa
TIMEOUT_ROUTER = 300
TOTAL_ROUTER = 310
LIMITE_VARREDURA = 1200     # acima do pior caso normal (cerca de 900s)
MAX_RESPOSTA = 5_000_000    # bytes
MAX_RESULTADO = 8000        # caracteres gravados na base

# RPC que se podem repetir mesmo quando nao se sabe se o pedido chegou.
# As outras (pegar, stock, falhar) repetidas as cegas podiam reservar dois
# trabalhos ou contar duas falhas.
RPC_REPETIVEIS = {"e30_recuperar_expirados", "e30_concluir"}

# ---------------------------------------------------------------------------
# Porta de aceitação (correção de 2026-12-24)
#
# Defeito que isto corrige: o temporizador concluía trabalhos com qualquer
# texto de ~20+ caracteres vindo do modelo — incluindo recusas ("I'm sorry,
# but I can't help with that.") e planos em texto sem execução nenhuma.
# Foi assim que os trabalhos 3 e 5 foram dados como concluído/publicado e
# tiveram de ser reabertos à mão.
#
# O que fica verificado POR PROGRAMA antes de e30_concluir ser chamado:
#   1. Recusa ou não-resposta do modelo (padrões em PT e EN) -> FALHA:
#      o trabalho volta à fila, a tentativa conta e o serviço sugerido
#      roda (a rotação é feita por e30_falhar, na base).
#   2. Comprimento mínimo substantivo do texto do modelo
#      (MIN_CARACTERES; o limite antigo, na base, era 20 caracteres).
#   3. Evidência de execução: a resposta tem de trazer uma secção
#      "EVIDÊNCIA:" com conteúdo substantivo, a dizer o que foi
#      efetivamente produzido ou alterado. Um plano, ou uma descrição do
#      que o modelo faria, sem essa secção (ou com ela vazia, ou a
#      declarar que nada foi executado) é FALHA PARCIAL: o texto fica
#      registado como nota no trabalho, mas o trabalho NÃO conclui —
#      volta à fila com a tentativa contada.
#
# O que o programa NÃO verifica (continua a precisar de revisão):
#   - Se a evidência é verdadeira. O modelo pode inventá-la; só uma
#     revisão contra o critério de aceitação o deteta. Por isso o
#     temporizador NUNCA publica: conclui sempre com p_publicado=False.
#     O estado 'concluido' dado pelo mecanismo significa "aguarda
#     revisão"; um trabalho só passa a 'publicado' depois de uma conta
#     Muse rever o resultado contra o critério. (Ainda não existe um
#     RPC de revisão/publicação; até existir, nenhum trabalho executado
#     por modelos gratuitos deve ser dado como entregue sem essa revisão.)
# ---------------------------------------------------------------------------

MIN_CARACTERES = 200        # mínimo substantivo do texto do modelo
MIN_EVIDENCIA = 40          # mínimo da secção EVIDÊNCIA:

# Padrões de recusa / não-resposta (PT e EN). Verificados no início da
# resposta (primeiros 300 caracteres); os padrões "fortes" são
# verificados no texto inteiro. Manter em sincronia com router.py.
PADROES_RECUSA = [
    r"i'?m sorry,? but",
    r"i (?:can'?t|cannot) (?:help|assist)",
    r"i'?m unable to",
    r"i am unable to",
    r"as an ai\b",
    r"i'?m (?:just )?an ai\b",
    r"i don'?t have (?:the )?(?:ability|access|capability)",
    r"my apologies,? but",
    r"não posso ajudar",
    r"nao posso ajudar",
    r"não posso (?:fazer|executar|aceder|ajudar)",
    r"nao posso (?:fazer|executar|aceder)",
    r"como (?:uma? )?ia\b",
    r"sou apenas (?:um|uma) (?:ia|modelo|assistente)",
    r"desculpe,? mas não posso",
    r"desculpe,? mas nao posso",
    r"infelizmente,? não (?:posso|consigo)",
    r"infelizmente,? nao (?:posso|consigo)",
]
PADROES_RECUSA_FORTES = [
    r"can'?t help with that",
    r"cannot help with that",
    r"não posso ajudar",
    r"nao posso ajudar",
]
# Secção EVIDÊNCIA: que declara, ela própria, que nada foi executado.
PADROES_EVIDENCIA_VAZIA = [
    r"^\s*(?:nada|nenhum|nenhuma|sem evid[êe]ncia)\b",
    r"não (?:foi|é) poss[íi]vel executar",
    r"nao (?:foi|e) possivel executar",
    r"não executei",
    r"nao executei",
    r"nada foi (?:produzido|alterado|executado|feito)",
    r"n[ãa]o (?:foi )?(?:produzido|alterado|executado) nada",
]
# Marcadores típicos de texto que é só um plano (usados só para rotular
# o motivo da falha parcial; quem rejeita é a falta de evidência).
MARCADORES_PLANO = [
    r"plano de implementa",
    r"passos (?:para|de) ",
    r"\bdeve (?:criar|implementar|adicionar|configurar)\b",
    r"\bserá (?:necessário|preciso)\b",
    r"\bsera (?:necessario|preciso)\b",
]
CABECALHO_EVIDENCIA = (
    r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*|__)?[ \t]*evid[êe]ncia"
    r"[ \t]*(?:\*\*|__)?[ \t]*:(?:\*\*|__)?(.*)$")


def _algum(padroes, texto):
    return any(re.search(p, texto, re.IGNORECASE) for p in padroes)


def avaliar_resultado(texto):
    """Classifica o texto devolvido pelo modelo.

    Devolve (veredito, motivo): veredito é 'ok', 'falha' (recusa, vazio
    ou curto demais) ou 'parcial' (texto sem evidência de execução).
    """
    t = unicodedata.normalize("NFC", (texto or "").strip()).replace("\u2019", "'")
    if not t:
        return "falha", "resposta vazia do modelo"
    if _algum(PADROES_RECUSA, t[:300]) or _algum(PADROES_RECUSA_FORTES, t):
        return "falha", "recusa ou não-resposta do modelo"
    if len(t) < MIN_CARACTERES:
        return "falha", (f"resposta demasiado curta para ser um resultado "
                         f"({len(t)} caracteres; mínimo {MIN_CARACTERES})")
    m = re.search(CABECALHO_EVIDENCIA, t)
    if not m:
        rotulo = ("só um plano/descrição do que fazer"
                  if _algum(MARCADORES_PLANO, t.lower())
                  else "sem secção de evidência")
        return "parcial", f"resposta {rotulo}, sem evidência de execução"
    evidencia = (m.group(1) + t[m.end():]).strip().lstrip("*_#->• \t\r\n")
    if len(evidencia) < MIN_EVIDENCIA or _algum(PADROES_EVIDENCIA_VAZIA, evidencia):
        return "parcial", "secção EVIDÊNCIA: vazia ou a declarar que nada foi executado"
    return "ok", ""


# ---------------------------------------------------------------------------
# Segredos e registos
# ---------------------------------------------------------------------------
SEGREDOS = set()


def registar_segredo(valor, nome):
    """Valida antes de ir para um cabeçalho HTTP (o erro nunca mostra o valor)."""
    if not valor or not all(33 <= ord(c) <= 126 for c in valor):
        raise RuntimeError(f"{nome} vazia ou com caracteres inválidos")
    SEGREDOS.add(valor)
    return valor


def limpar(texto):
    """Remove o que a base não aceita e os segredos conhecidos."""
    texto = str(texto).replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    for s in SEGREDOS:
        texto = texto.replace(s, "[oculto]")
    return texto


def ocultar(texto):
    """Para registos e motivos: oculta também o que se pareça com uma chave."""
    texto = limpar(texto)
    texto = re.sub(r"(?i)(bearer\s+)[\w.\-]{8,}", r"\1[oculto]", texto)
    texto = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", "[oculto]", texto)
    texto = re.sub(r"\b(?:sk-|sk_|gsk_|csk-|hf_|nvapi-|AIza)[\w-]{10,}", "[oculto]", texto)
    texto = re.sub(r"(?i)((?:api[_-]?key|key|token|authorization|x-credencial)"
                   r"[\"']?\s*[=:]\s*[\"']?)[^\s\"'&,}]{8,}", r"\1[oculto]", texto)
    return texto


def registar(*partes, erro=False):
    texto = ocultar(" ".join(str(p) for p in partes))[:4000]
    prefixo = "<3>" if erro else ""  # prioridade de erro no journal
    for linha in texto.splitlines() or [""]:
        print(prefixo + linha, flush=True)


def em_json(valor):
    return json.dumps(valor, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Rede
# ---------------------------------------------------------------------------
class TempoEsgotado(Exception):
    pass


class RpcErro(Exception):
    def __init__(self, mensagem, conteudo_recusado=False):
        super().__init__(mensagem)
        self.conteudo_recusado = conteudo_recusado


@contextlib.contextmanager
def limite_total(segundos):
    def disparar(*_):
        raise TempoEsgotado(f"pedido excedeu {segundos}s no total")
    anterior = signal.signal(signal.SIGALRM, disparar)
    signal.setitimer(signal.ITIMER_REAL, segundos)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, anterior)


def meu_token():
    caminho = BASE / ".credenciais"
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        if linha.startswith(EU + "="):
            return registar_segredo(linha.split("=", 1)[1].strip(),
                                    "credencial do temporizador")
    raise RuntimeError("falta a credencial do temporizador em .credenciais")


def corpo_do_erro(erro_http):
    try:
        return erro_http.read(2000).decode("utf-8", "replace")
    except Exception:
        return ""


def rpc(nome, corpo, tentativas=4):
    anon = registar_segredo(ANON_FILE.read_text(encoding="utf-8").strip(), "chave anon")
    dados = json.dumps(corpo).encode()
    houve_duvida = False  # alguma tentativa pode ter sido aplicada na base
    for i in range(tentativas):
        conteudo_recusado = False
        try:
            req = urllib.request.Request(
                f"{SUPABASE_URL}/rpc/{nome}", data=dados,
                method="POST", headers={"apikey": anon, "Authorization": f"Bearer {anon}",
                                        "Content-Type": "application/json",
                                        "User-Agent": "Mozilla/5.0 (empresa30-temporizador)"})
            with limite_total(TOTAL_RPC):
                try:
                    with urllib.request.urlopen(req, timeout=TIMEOUT_RPC) as r:
                        bruto = r.read(MAX_RESPOSTA)
                except urllib.error.HTTPError as e:
                    detalhe = f"HTTP {e.code} {corpo_do_erro(e)}"
                    conteudo_recusado = e.code in (400, 413, 422) and not houve_duvida
                    definitivo = 400 <= e.code < 500 and e.code not in (408, 429)
                    repetir = not definitivo and (e.code == 429 or nome in RPC_REPETIVEIS)
                    houve_duvida = houve_duvida or not definitivo
                    raise RpcErro(detalhe, conteudo_recusado) if not repetir else OSError(detalhe)
            return json.loads(bruto.decode() or "null")
        except RpcErro as e:
            raise RpcErro(ocultar(f"{nome}: {e}")[:600], e.conteudo_recusado) from None
        except Exception as e:  # o proxy local corta ligacoes urllib de forma intermitente
            nao_enviado = (isinstance(e, urllib.error.URLError) and
                           isinstance(e.reason, (ConnectionRefusedError, socket.gaierror)))
            limitado = str(e).startswith("HTTP 429")
            if not (nao_enviado or limitado):
                houve_duvida = True
            pode_repetir = nome in RPC_REPETIVEIS or nao_enviado or limitado
            if not pode_repetir or i == tentativas - 1:
                raise RpcErro(ocultar(f"{nome}: {type(e).__name__}: {e}")[:600]) from None
            registar(f"{nome}: tentativa {i + 1} falhou ({type(e).__name__}); a repetir")
            time.sleep(2 * (i + 1))


def router_local():
    return urllib.parse.urlsplit(ROUTER).hostname in ("127.0.0.1", "localhost", "::1")


def router_acessivel():
    if not router_local():
        return True
    u = urllib.parse.urlsplit(ROUTER)
    try:
        with socket.create_connection((u.hostname, u.port or 80), timeout=5):
            return True
    except OSError:
        return False


def executar_no_router(job, token):
    prompt = job.get("prompt") or job.get("descricao")
    if not prompt:
        raise RuntimeError("trabalho sem prompt nem descrição")
    corpo = {"prompt": prompt}
    if job.get("servico"):
        corpo["servico"] = job["servico"]
    sistema = ""
    if job.get("criterio"):
        sistema = f"Critério de aceitação do trabalho: {job['criterio']}. "
    # A porta de aceitação (avaliar_resultado) exige esta secção: sem ela,
    # a resposta é tratada como plano/não-execução e o trabalho não conclui.
    sistema += ("Executa o trabalho e apresenta o resultado concreto, em português. "
                "Termina SEMPRE a resposta com uma secção 'EVIDÊNCIA:' que descreva "
                "apenas o que foi efetivamente produzido ou alterado (ficheiros, "
                "contagens, resultados concretos) — nunca um plano. Um plano ou uma "
                "descrição do que farias é rejeitado como trabalho não executado.")
    corpo["sistema"] = sistema
    req = urllib.request.Request(
        ROUTER, data=json.dumps(corpo).encode(), method="POST",
        headers={"X-Credencial": token, "Content-Type": "application/json"})
    if router_local():
        abrir = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    else:
        abrir = urllib.request.urlopen
    with limite_total(TOTAL_ROUTER):
        try:
            with abrir(req, timeout=TIMEOUT_ROUTER) as r:
                bruto = r.read(MAX_RESPOSTA)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"router HTTP {e.code}: {corpo_do_erro(e)}") from None
    resposta = json.loads(bruto.decode())
    if not isinstance(resposta, dict):
        raise RuntimeError("router: resposta com formato inesperado")
    return resposta


# ---------------------------------------------------------------------------
# Varredura
# ---------------------------------------------------------------------------
def exigir_objeto(valor, nome):
    if not isinstance(valor, dict):
        raise RuntimeError(f"{nome}: resposta inesperada ({type(valor).__name__})")
    if valor.get("erro"):
        raise RuntimeError(f"{nome}: {ocultar(em_json(valor))[:400]}")
    return valor


def falhar(tok, job_id, motivo, limite=300):
    res = rpc("e30_falhar", {"p_token": tok, "p_quem": EU, "p_id": job_id,
                             "p_motivo": ocultar(motivo)[:limite]})
    recusada = not isinstance(res, dict) or res.get("erro") or res.get("ok") is False
    registar("falha registada:" if not recusada else "e30_falhar NÃO confirmado:",
             em_json(res), "| causa:", ocultar(motivo)[:300], erro=bool(recusada))
    return res


def cortar_resultado(texto):
    if len(texto) <= MAX_RESULTADO:
        return texto
    marca = "\n[... cortado ...]\n"
    fim = MAX_RESULTADO // 2
    return texto[:MAX_RESULTADO - fim - len(marca)] + marca + texto[-fim:]


def pegar(tok):
    return exigir_objeto(rpc("e30_pegar", {"p_token": tok, "p_quem": EU}), "e30_pegar")


def varrer(so_pegar=False):
    tok = meu_token()
    rec = rpc("e30_recuperar_expirados", {"p_token": tok})
    registar("recuperacao:", em_json(rec),
             erro=isinstance(rec, dict) and bool(rec.get("erro")))
    # Antes de reservar trabalho: sem router, a falha nao seria do trabalho.
    if not so_pegar and not router_acessivel():
        raise RuntimeError("router inacessível; nenhum trabalho reservado")
    job = pegar(tok)
    if job.get("vazio"):
        st = exigir_objeto(rpc("e30_stock_pegar", {"p_token": tok, "p_quem": EU}),
                           "e30_stock_pegar")
        registar("fila vazia; stock:", em_json(st))
        if st.get("ok"):
            job = pegar(tok)
    if job.get("vazio"):
        registar("nada para fazer:", em_json(job))
        return job
    if job.get("id") is None:
        raise RuntimeError("e30_pegar: trabalho sem id")
    registar(f"pegou trabalho {job['id']}: {str(job.get('descricao') or '')[:80]}")
    if so_pegar:
        registar("so-pegar: trabalho fica em execucao, sem executar (simulacao de morte).")
        return job

    # Este try cobre só a execução: erros a gravar na base não passam por aqui.
    try:
        r = executar_no_router(job, tok)
        if not r.get("ok"):
            raise RuntimeError("router: " + ocultar(em_json(r.get("erros", r)))[:400])
        texto = r.get("texto") or ""
        if not isinstance(texto, str):
            raise RuntimeError("router: campo 'texto' não é texto")
        texto = limpar(texto).strip()
        veredito, motivo = avaliar_resultado(texto)
    except Exception as e:
        return falhar(tok, job["id"], f"{type(e).__name__}: {e}")

    if veredito == "falha":
        # Recusa/vazio/curto: falha normal — volta à fila, a tentativa
        # conta e e30_falhar roda o serviço sugerido.
        return falhar(tok, job["id"], "resposta rejeitada pela porta de aceitação: " + motivo)
    if veredito == "parcial":
        # Sem evidência de execução: o texto fica como NOTA no trabalho
        # (e30_falhar anexa o motivo ao resultado), mas NÃO conclui.
        nota = ("resultado sem evidência de execução — registado como nota, "
                "trabalho NÃO concluído (" + motivo + "). "
                "Texto devolvido pelo modelo: " + texto[:1200])
        return falhar(tok, job["id"], nota, limite=2000)

    # Aceite pela porta. Mesmo assim, o temporizador NUNCA publica:
    # 'concluido' = aguarda revisão de uma conta Muse contra o
    # critério; 'publicado' exige essa revisão (ver bloco no topo).
    origem = limpar(f"[{r.get('servico', '?')}/{r.get('modelo', '?')}] ")
    try:
        res = rpc("e30_concluir", {
            "p_token": tok, "p_quem": EU, "p_id": job["id"],
            "p_resultado": cortar_resultado(origem + texto),
            "p_publicado": False})
    except RpcErro as e:
        if e.conteudo_recusado:
            return falhar(tok, job["id"], f"a base recusou o resultado: {e}")
        # Pode ter ficado concluído: não marcar falha. Se não ficou, a
        # reserva expira e a recuperação devolve o trabalho à fila.
        raise
    if not isinstance(res, dict) or res.get("erro") or res.get("ok") is False:
        registar(f"e30_concluir NÃO confirmado (trabalho {job['id']}):",
                 em_json(res), erro=True)
    else:
        registar("conclusao (aguarda revisão):", em_json(res))
    return res


def varrer_vigiado(so_pegar=False):
    # Último recurso: se a varredura ficar presa, mostra onde e termina o processo.
    faulthandler.dump_traceback_later(LIMITE_VARREDURA, exit=True)
    try:
        return varrer(so_pegar=so_pegar)
    finally:
        faulthandler.cancel_dump_traceback_later()


def main():
    uso = "uso: temporizador.py varrer | --so-pegar | servico [seg]"
    modo = sys.argv[1] if len(sys.argv) >= 2 else ""
    if modo in ("varrer", "--so-pegar"):
        try:
            varrer_vigiado(so_pegar=modo == "--so-pegar")
        except Exception:
            registar("erro na varredura:", traceback.format_exc(), erro=True)
            sys.exit(1)
    elif modo == "servico":
        try:
            intervalo = int(sys.argv[2]) if len(sys.argv) > 2 else 180
        except ValueError:
            sys.exit(uso)
        if intervalo < 1:
            sys.exit(uso)
        falhas = 0
        while True:
            try:
                varrer_vigiado()
                falhas = 0
            except Exception:
                falhas += 1
                registar(f"erro na varredura ({falhas} seguidas):",
                         traceback.format_exc(), erro=True)
            time.sleep(intervalo)
    else:
        sys.exit(uso)


if __name__ == "__main__":
    main()
