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
import json, os, pathlib, sys, time, urllib.request

BASE = pathlib.Path(__file__).resolve().parent
SUPABASE_URL = os.environ.get(
    "E30_SUPABASE_URL", "https://octpzhxlfusxolwuviwq.supabase.co/rest/v1")
ANON_FILE = pathlib.Path(os.environ.get(
    "E30_ANON_FILE", str(pathlib.Path.home() / "workspace/empresa/vm-fila/.anon-key")))
ROUTER = os.environ.get("E30_ROUTER_URL", "http://127.0.0.1:8790/chat")
EU = "temporizador"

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
import re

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


def _algum(padroes, texto):
    return any(re.search(p, texto, re.IGNORECASE) for p in padroes)


def avaliar_resultado(texto):
    """Classifica o texto devolvido pelo modelo.

    Devolve (veredito, motivo): veredito é 'ok', 'falha' (recusa, vazio
    ou curto demais) ou 'parcial' (texto sem evidência de execução).
    """
    t = (texto or "").strip()
    if not t:
        return "falha", "resposta vazia do modelo"
    if _algum(PADROES_RECUSA, t[:300]) or _algum(PADROES_RECUSA_FORTES, t):
        return "falha", "recusa ou não-resposta do modelo"
    if len(t) < MIN_CARACTERES:
        return "falha", (f"resposta demasiado curta para ser um resultado "
                         f"({len(t)} caracteres; mínimo {MIN_CARACTERES})")
    m = re.search(r"(?im)^\s*evid[êe]ncia\s*:\s*(.*)$", t)
    if not m:
        rotulo = ("só um plano/descrição do que fazer"
                  if _algum(MARCADORES_PLANO, t.lower())
                  else "sem secção de evidência")
        return "parcial", f"resposta {rotulo}, sem evidência de execução"
    evidencia = (m.group(1) + t[m.end():]).strip()
    if len(evidencia) < MIN_EVIDENCIA or _algum(PADROES_EVIDENCIA_VAZIA, evidencia):
        return "parcial", "secção EVIDÊNCIA: vazia ou a declarar que nada foi executado"
    return "ok", ""


def meu_token():
    for linha in (BASE / ".credenciais").read_text().splitlines():
        if linha.startswith(EU + "="):
            return linha.split("=", 1)[1].strip()
    raise SystemExit("falta a credencial do temporizador em .credenciais")


def rpc(nome, corpo, tentativas=4):
    anon = ANON_FILE.read_text().strip()
    ultimo = None
    for i in range(tentativas):
        try:
            req = urllib.request.Request(
                f"{SUPABASE_URL}/rpc/{nome}", data=json.dumps(corpo).encode(),
                method="POST", headers={"apikey": anon, "Authorization": f"Bearer {anon}",
                                        "Content-Type": "application/json",
                                        "User-Agent": "Mozilla/5.0 (empresa30-temporizador)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode() or "null")
        except Exception as e:  # o proxy local corta ligacoes urllib de forma intermitente
            ultimo = e
            time.sleep(2 * (i + 1))
    raise ultimo


def executar_no_router(job, token):
    corpo = {"prompt": job.get("prompt") or job["descricao"]}
    if job.get("servico"):
        corpo["servico"] = job["servico"]
    sistema = ""
    if job.get("criterio"):
        sistema = ("Critério de aceitação do trabalho: " + job["criterio"] + ". ")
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
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read().decode())


def varrer(so_pegar=False):
    tok = meu_token()
    rec = rpc("e30_recuperar_expirados", {"p_token": tok})
    print("recuperacao:", json.dumps(rec, ensure_ascii=False), flush=True)
    job = rpc("e30_pegar", {"p_token": tok, "p_quem": EU})
    if job.get("vazio"):
        st = rpc("e30_stock_pegar", {"p_token": tok, "p_quem": EU})
        print("fila vazia; stock:", json.dumps(st, ensure_ascii=False), flush=True)
        if st.get("ok"):
            job = rpc("e30_pegar", {"p_token": tok, "p_quem": EU})
    if job.get("vazio") or job.get("erro"):
        print("nada para fazer:", json.dumps(job, ensure_ascii=False), flush=True)
        return job
    print(f"pegou trabalho {job['id']}: {job['descricao'][:80]}", flush=True)
    if so_pegar:
        print("so-pegar: trabalho fica em execucao, sem executar (simulacao de morte).", flush=True)
        return job
    try:
        r = executar_no_router(job, tok)
        if not r.get("ok"):
            raise RuntimeError("router: " + json.dumps(r.get("erros", r), ensure_ascii=False)[:400])
        texto = (r.get("texto") or "").strip()
        veredito, motivo = avaliar_resultado(texto)
        if veredito == "falha":
            # Recusa/vazio/curto: falha normal — volta à fila, a tentativa
            # conta e e30_falhar roda o serviço sugerido.
            res = rpc("e30_falhar", {"p_token": tok, "p_quem": EU, "p_id": job["id"],
                                     "p_motivo": ("resposta rejeitada pela porta de "
                                                  "aceitação: " + motivo)[:300]})
            print("resposta rejeitada (falha):", motivo, "|",
                  json.dumps(res, ensure_ascii=False), flush=True)
            return res
        if veredito == "parcial":
            # Sem evidência de execução: o texto fica como NOTA no trabalho
            # (e30_falhar anexa o motivo ao resultado), mas NÃO conclui.
            nota = ("resultado sem evidência de execução — registado como nota, "
                    "trabalho NÃO concluído (" + motivo + "). "
                    "Texto devolvido pelo modelo: " + texto[:1200])
            res = rpc("e30_falhar", {"p_token": tok, "p_quem": EU, "p_id": job["id"],
                                     "p_motivo": nota[:2000]})
            print("resposta sem evidência (falha parcial):", motivo, "|",
                  json.dumps(res, ensure_ascii=False), flush=True)
            return res
        # Aceite pela porta. Mesmo assim, o temporizador NUNCA publica:
        # 'concluido' = aguarda revisão de uma conta Muse contra o
        # critério; 'publicado' exige essa revisão (ver bloco no topo).
        res = rpc("e30_concluir", {
            "p_token": tok, "p_quem": EU, "p_id": job["id"],
            "p_resultado": (f"[{r['servico']}/{r['modelo']}] " + texto)[:8000],
            "p_publicado": False})
        print("conclusao (aguarda revisão):", json.dumps(res, ensure_ascii=False), flush=True)
        return res
    except Exception as e:
        res = rpc("e30_falhar", {"p_token": tok, "p_quem": EU, "p_id": job["id"],
                                 "p_motivo": str(e)[:300]})
        print("falha registada:", json.dumps(res, ensure_ascii=False), "| causa:", e, flush=True)
        return res


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "varrer":
        varrer()
    elif len(sys.argv) >= 2 and sys.argv[1] == "--so-pegar":
        varrer(so_pegar=True)
    elif len(sys.argv) >= 2 and sys.argv[1] == "servico":
        intervalo = int(sys.argv[2]) if len(sys.argv) > 2 else 180
        while True:
            try:
                varrer()
            except Exception as e:
                print("erro na varredura:", e, flush=True)
            time.sleep(intervalo)
    else:
        sys.exit("uso: temporizador.py varrer | --so-pegar | servico [seg]")
