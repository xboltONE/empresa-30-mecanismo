#!/usr/bin/env python3
"""Router central de chaves da Empresa 3.0.

Um unico servico guarda as chaves das IAs gratuitas. As contas Muse
(amigo, parceiro, colega) chamam com uma credencial propria cada uma
e nunca veem as chaves. O router escolhe o servico, faz fallback
automatico quando um falha, roda entre varias chaves do mesmo servico
e regista cada tentativa na base (e30_chamadas, via RPC com token).

Modos de acesso aos servicos (E30_MODO):
- "ficheiros"   (na VM): chama as APIs diretamente com ficheiros de
  chave encontrados em E30_CHAVES_DIR (descoberta automatica:
  groq*.key, gemini*.key, mistral*.key, cohere*.key, openrouter*.key,
  vaaya*.key). Aproveita os ficheiros que ja la estiverem.
- "connectores" (nesta maquina, testes): delega nos helpers dos
  connectors ja ligados, cujas chaves vivem no cofre. Nenhuma chave
  e copiada.

Uso:
  router.py servir [--porta 8790]     # servico HTTP
  router.py testar <quem>             # chamada de teste com a credencial
                                      # guardada em .credenciais (so local)

Protocolo: POST /chat, header "X-Credencial: <token>", corpo JSON
{"prompt": "...", "servico": "groq"?, "modelo": "..."?, "sistema": "..."?}
Resposta: {"ok": true, "servico": ..., "modelo": ..., "texto": ...}
"""
import hashlib, json, os, pathlib, subprocess, sys, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

BASE = pathlib.Path(__file__).resolve().parent
MODO = os.environ.get("E30_MODO", "connectores")
CHAVES_DIR = pathlib.Path(os.environ.get(
    "E30_CHAVES_DIR", str(pathlib.Path.home() / "empresa-agentes")))
SUPABASE_URL = os.environ.get(
    "E30_SUPABASE_URL", "https://octpzhxlfusxolwuviwq.supabase.co/rest/v1")
ANON_FILE = pathlib.Path(os.environ.get(
    "E30_ANON_FILE", str(pathlib.Path.home() / "workspace/empresa/vm-fila/.anon-key")))
CRED_FILE = BASE / ".credenciais"
HASH_FILE = BASE / "router-credenciais.json"

ORDEM = ["groq", "vaaya", "gemini", "openrouter", "mistral", "cohere"]
MODELOS = {
    "groq": "openai/gpt-oss-120b",
    "vaaya": "openai/gpt-oss-120b:free",
    "gemini": "gemini-flash-latest",
    "openrouter": "openai/gpt-oss-120b:free",
    "mistral": "mistral-small-latest",
    "cohere": "command-r-08-2024",
}
CONNECTORES = {
    "groq": "custom.groq", "gemini": "custom.gemini", "mistral": "custom.mistral",
    "openrouter": "custom.openrouter", "vaaya": "custom.vaaya",
}
CONN_DIR = pathlib.Path.home() / "workspace/custom-connectors"

# ---------------------------------------------------------------------------
# Deteção de recusa / não-resposta (correção de 2026-12-24)
#
# Um serviço que devolve uma recusa ("I'm sorry, but I can't help with
# that.") ou uma resposta vazia NAO conta como sucesso: o router trata-a
# como tentativa falhada, regista-a em e30_chamadas com ok=false e roda
# para o serviço seguinte — tal como faz com erros técnicos. Foi uma
# recusa destas, aceite como resultado, que "concluiu" o trabalho 5.
# O router NAO impõe comprimento mínimo nem evidência de execução: isso
# é a porta de aceitação do temporizador, que conhece o trabalho e o
# critério. Aqui só se rejeita o que não é resposta de todo.
# Manter os padrões em sincronia com temporizador.py.
# ---------------------------------------------------------------------------
import re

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


def resposta_recusada(texto):
    """True se o texto é vazio ou uma recusa/não-resposta do modelo."""
    t = (texto or "").strip()
    if not t:
        return True
    return (any(re.search(p, t[:300], re.IGNORECASE) for p in PADROES_RECUSA)
            or any(re.search(p, t, re.IGNORECASE) for p in PADROES_RECUSA_FORTES))


def ler_credenciais():
    d = {}
    if CRED_FILE.exists():
        for linha in CRED_FILE.read_text().splitlines():
            if "=" in linha:
                k, v = linha.split("=", 1)
                d[k.strip()] = v.strip()
    return d


def mapa_hashes():
    """nome -> sha256 da credencial. Aceita ficheiro de hashes; sem ele,
    calcula a partir de .credenciais local (a VM so recebe os hashes)."""
    if HASH_FILE.exists():
        return json.loads(HASH_FILE.read_text())
    return {k: hashlib.sha256(v.encode()).hexdigest()
            for k, v in ler_credenciais().items()}


def quem_chama(token):
    if not token:
        return None
    h = hashlib.sha256(token.encode()).hexdigest()
    for nome, hh in mapa_hashes().items():
        if hh == h and nome in ("amigo", "parceiro", "colega", "temporizador"):
            return nome
    return None


def rpc(nome_funcao, corpo, tentativas=3):
    anon = ANON_FILE.read_text().strip()
    ultimo = None
    for i in range(tentativas):
        try:
            req = urllib.request.Request(
                f"{SUPABASE_URL}/rpc/{nome_funcao}",
                data=json.dumps(corpo).encode(), method="POST",
                headers={"apikey": anon, "Authorization": f"Bearer {anon}",
                         "Content-Type": "application/json",
                         "User-Agent": "Mozilla/5.0 (empresa30-router)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode() or "null")
        except Exception as e:  # proxy local intermitente; repetir nao duplica o registo de forma grave
            ultimo = e
            time.sleep(2 * (i + 1))
    raise ultimo


def registar(quem, servico, modelo, ok, detalhe=""):
    try:
        tok = ler_credenciais().get("router")
        if tok:
            rpc("e30_registar_chamada", {
                "p_token": tok, "p_quem": quem, "p_servico": servico,
                "p_modelo": modelo, "p_ok": ok, "p_detalhe": detalhe[:400]})
    except Exception:
        pass  # registar nunca pode derrubar a chamada


# ---------- adaptadores: modo connectores (chaves no cofre) ----------

def via_connector(servico, modelo, prompt, sistema):
    nome = CONNECTORES.get(servico)
    if not nome:
        raise RuntimeError(f"sem connector de chat para {servico}")
    cli = CONN_DIR / nome / "bin" / f"{nome.split('.')[1]}_api.py"
    texto = (sistema + "\n\n" if sistema else "") + prompt
    r = subprocess.run([sys.executable, str(cli), "chat", modelo, texto],
                       capture_output=True, text=True, timeout=240)
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        raise RuntimeError((r.stderr or out or "sem resposta")[:300])
    return out


# ---------- adaptadores: modo ficheiros (chaves na VM) ----------

def ficheiros_chave(padrao):
    return sorted(CHAVES_DIR.glob(padrao))


def http_json(url, chave, corpo, extra=None):
    headers = {"Authorization": f"Bearer {chave}", "Content-Type": "application/json",
               "User-Agent": "Mozilla/5.0 (empresa30-router)"}
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, data=json.dumps(corpo).encode(),
                                 method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode())


def openai_compativel(url, chaves, modelo, prompt, sistema):
    msgs = ([{"role": "system", "content": sistema}] if sistema else []) + \
           [{"role": "user", "content": prompt}]
    ultimo = None
    for f in chaves:
        try:
            r = http_json(url, f.read_text().strip(),
                          {"model": modelo, "messages": msgs})
            return r["choices"][0]["message"]["content"]
        except Exception as e:
            ultimo = e
    raise RuntimeError(str(ultimo)[:300] if ultimo else "sem chaves")


def via_ficheiros(servico, modelo, prompt, sistema):
    if servico == "groq":
        return openai_compativel(
            "https://api.groq.com/openai/v1/chat/completions",
            ficheiros_chave("groq*.key"), modelo, prompt, sistema)
    if servico == "gemini":
        return openai_compativel(
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            ficheiros_chave("gemini*.key"), modelo, prompt, sistema)
    if servico == "mistral":
        return openai_compativel(
            "https://api.mistral.ai/v1/chat/completions",
            ficheiros_chave("mistral*.key"), modelo, prompt, sistema)
    if servico == "openrouter":
        return openai_compativel(
            "https://openrouter.ai/api/v1/chat/completions",
            ficheiros_chave("openrouter*.key"), modelo, prompt, sistema)
    if servico == "vaaya":
        return openai_compativel(
            "https://vaaya.ai/api/llm/v1/chat/completions",
            ficheiros_chave("vaaya*.key"), modelo, prompt, sistema)
    if servico == "cohere":
        chaves = ficheiros_chave("cohere*.key")
        msgs = ([{"role": "system", "content": sistema}] if sistema else []) + \
               [{"role": "user", "content": prompt}]
        ultimo = None
        for f in chaves:
            try:
                r = http_json("https://api.cohere.com/v2/chat",
                              f.read_text().strip(),
                              {"model": modelo, "messages": msgs})
                return r["message"]["content"][0]["text"]
            except Exception as e:
                ultimo = e
        raise RuntimeError(str(ultimo)[:300] if ultimo else "sem chaves")
    raise RuntimeError(f"servico desconhecido: {servico}")


def chamar(quem, prompt, servico=None, modelo=None, sistema=None):
    ordem = ([servico] if servico else []) + [s for s in ORDEM if s != servico]
    erros = []
    for s in ordem:
        m = modelo if (servico == s and modelo) else MODELOS[s]
        try:
            texto = (via_ficheiros if MODO == "ficheiros" else via_connector)(
                s, m, prompt, sistema)
            if resposta_recusada(texto):
                raise RuntimeError("resposta de recusa/vazia do modelo "
                                   "(rejeitada pelo router; roda para o serviço seguinte)")
            registar(quem, s, m, True)
            return {"ok": True, "servico": s, "modelo": m, "texto": texto}
        except Exception as e:
            erros.append(f"{s}: {e}")
            registar(quem, s, m, False, str(e))
    return {"ok": False, "erros": erros}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        if self.path != "/chat":
            return self._resp(404, {"ok": False, "erro": "rota desconhecida"})
        quem = quem_chama(self.headers.get("X-Credencial", ""))
        if not quem:
            return self._resp(401, {"ok": False, "erro": "credencial invalida"})
        try:
            corpo = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except Exception:
            return self._resp(400, {"ok": False, "erro": "JSON invalido"})
        if not corpo.get("prompt"):
            return self._resp(400, {"ok": False, "erro": "falta prompt"})
        r = chamar(quem, corpo["prompt"], corpo.get("servico"),
                   corpo.get("modelo"), corpo.get("sistema"))
        self._resp(200 if r["ok"] else 502, r)

    def _resp(self, cod, obj):
        dados = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(cod)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "servir":
        porta = 8790
        if "--porta" in sys.argv:
            porta = int(sys.argv[sys.argv.index("--porta") + 1])
        print(f"router empresa30 na porta {porta} (modo {MODO})", flush=True)
        HTTPServer(("127.0.0.1", porta), Handler).serve_forever()
    elif len(sys.argv) >= 3 and sys.argv[1] == "testar":
        quem = sys.argv[2]
        prompt = sys.argv[3] if len(sys.argv) > 3 else \
            "Responde em portugues, numa frase curta: o router da Empresa 3.0 esta a funcionar?"
        servico = sys.argv[4] if len(sys.argv) > 4 else None
        print(json.dumps(chamar(quem, prompt, servico), ensure_ascii=False, indent=1))
    else:
        sys.exit("uso: router.py servir [--porta N] | testar <quem> [prompt] [servico]")
