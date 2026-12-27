#!/usr/bin/env python3
"""Router central de chaves da Empresa 3.0.

Um unico servico guarda as chaves das IAs gratuitas. As contas Muse
(amigo, parceiro, colega) chamam com uma credencial propria cada uma
e nunca veem as chaves. O router escolhe o servico, faz fallback
automatico quando um falha, roda entre varias chaves do mesmo servico
e regista cada tentativa na base (e30_chamadas, via RPC com token).

Modos de acesso aos servicos (E30_MODO):
- "ficheiros"   (na VM): chama as APIs diretamente com ficheiros de
  chave procurados nas pastas provaveis da VM (E30_CHAVES_DIR primeiro,
  depois ~/empresa-agentes, ~/empresa-agentes/empresa30 e
  ~/vm-exec/chaves — com a "~" resolvida pelas homes candidatas de
  _casas_candidatas, nunca pela home de root em servico systemd),
  pelos padroes groq*.key, gemini*.key,
  mistral*.key, cohere*.key, openrouter*.key, vaaya*.key, zai*.key,
  cloudflare*.key, sambanova*.key, llm7*.key. O servico cloudflare
  le ainda o id da conta (que nao e segredo) de um ficheiro
  cloudflare-conta.txt procurado nas mesmas pastas das chaves.
  No arranque
  regista que servicos encontrou (so nomes de ficheiros). Aproveita
  os ficheiros que ja la estiverem.
- "connectores" (nesta maquina, testes): delega nos helpers dos
  connectors ja ligados, cujas chaves vivem no cofre. Nenhuma chave
  e copiada.

Autenticacao de quem chama (fonte unica: a base):
- As credenciais de amigo, parceiro e colega sao validadas contra
  e30_private.tokens, atraves da RPC e30_validar (que usa por dentro
  e30_private.valida — o mesmo mecanismo que valida as credenciais
  de todas as RPC e30_*). Cada conta gera a sua credencial onde
  estiver e regista na base apenas o hash sha256; o valor nunca e
  partilhado com ninguem. A mesma credencial funciona igual no
  router local e no router da VM.
- Sem resposta da base, o router cai para o ficheiro local de
  hashes (bootstrap/resiliencia). Detalhes junto a quem_chama.

Uso:
  router.py servir [--porta 8790]     # servico HTTP
  router.py testar <quem>             # chamada de teste com a credencial
                                      # guardada em .credenciais (so local)

Protocolo: POST /chat, header "X-Credencial: <token>", corpo JSON
{"prompt": "...", "servico": "groq"?, "modelo": "..."?, "sistema": "..."?}
Resposta: {"ok": true, "servico": ..., "modelo": ..., "texto": ...}

Enderecos de escuta (E30_BIND):
- Lista de enderecos separados por virgulas onde o servico ouve.
  Omisao segura: so 127.0.0.1 (a propria maquina; e assim que o
  temporizador da VM fala com o router).
- Para o Parceiro e o Colega alcancarem o router da VM a partir das
  maquinas deles, acrescenta-se o endereco da rede privada da VM
  (Tailscale): E30_BIND=127.0.0.1,<ip-privado-da-VM>. Descobre-se
  esse endereco na VM com `tailscale ip -4` (ou `ip -4 addr`).
- SEGURANCA: a abertura e so de rede, nunca de autenticacao — todas
  as chamadas continuam a exigir credencial valida contra a base.
  E o codigo recusa no arranque enderecos wildcard (0.0.0.0, ::)
  e enderecos publicos: o router nunca ouve para a internet.
"""
import hashlib, ipaddress, json, os, pathlib, socket, subprocess, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

BASE = pathlib.Path(__file__).resolve().parent
MODO = os.environ.get("E30_MODO", "connectores")
CHAVES_DIR = pathlib.Path(os.environ.get(
    "E30_CHAVES_DIR", str(pathlib.Path.home() / "empresa-agentes")))


def _casas_candidatas():
    """Homes onde podem viver os ficheiros de chave, por ordem de
    confianca. NAO basta Path.home(): como servico systemd sem
    User=, o processo corre como root e Path.home() devolve /root.
    Foi esse o defeito de 2026-12-24 na VM: o router so via as
    chaves da pasta absoluta de E30_CHAVES_DIR (as groq*.key) e
    nunca as gemini*.key de ~/vm-exec/chaves do utilizador ubuntu,
    porque "~/vm-exec/chaves" resolvia para /root/vm-exec/chaves.
    Fontes, por ordem:
    1. E30_CASA — configuracao explicita (a unidade systemd define
       E30_CASA=/home/ubuntu);
    2. a home derivada do sitio onde o codigo esta instalado
       (…/<home>/empresa-agentes/empresa30/router.py) — funciona
       qualquer que seja o utilizador do processo;
    3. Path.home() — correto quando o processo corre como o
       utilizador dono das chaves (a unidade corre com User=ubuntu).
    """
    casas = []

    def junta(p):
        if p:
            pp = pathlib.Path(p)
            if pp not in casas:
                casas.append(pp)

    junta(os.environ.get("E30_CASA"))
    partes = BASE.parts
    if "empresa-agentes" in partes:
        i = partes.index("empresa-agentes")
        junta(pathlib.Path(*partes[:i]) if i else pathlib.Path("/"))
    junta(pathlib.Path.home())
    return casas


# Pastas onde o modo "ficheiros" procura ficheiros de chave, por ordem:
# E30_CHAVES_DIR primeiro (a pasta configurada no servico), depois,
# para cada home candidata, os sitios provaveis na VM onde ja existem
# chaves de trabalho anterior. Sem repetidos; a procura nao e
# recursiva.
PASTAS_CHAVES = []
for _p in [CHAVES_DIR] + [
        _casa / _sub
        for _casa in _casas_candidatas()
        for _sub in ("empresa-agentes", "empresa-agentes/empresa30",
                     "vm-exec/chaves")]:
    if _p not in PASTAS_CHAVES:
        PASTAS_CHAVES.append(_p)
PADROES_CHAVE = {
    "groq": "groq*.key", "gemini": "gemini*.key", "mistral": "mistral*.key",
    "cohere": "cohere*.key", "openrouter": "openrouter*.key",
    "vaaya": "vaaya*.key", "zai": "zai*.key",
    "cloudflare": "cloudflare*.key", "sambanova": "sambanova*.key",
    "llm7": "llm7*.key",
}
SUPABASE_URL = os.environ.get(
    "E30_SUPABASE_URL", "https://octpzhxlfusxolwuviwq.supabase.co/rest/v1")
ANON_FILE = pathlib.Path(os.environ.get(
    "E30_ANON_FILE", str(pathlib.Path.home() / "workspace/empresa/vm-fila/.anon-key")))
CRED_FILE = BASE / ".credenciais"
HASH_FILE = BASE / "router-credenciais.json"

ORDEM = ["groq", "vaaya", "gemini", "zai", "openrouter", "mistral",
         "cohere", "cloudflare", "sambanova", "llm7"]
MODELOS = {
    "groq": "openai/gpt-oss-120b",
    "vaaya": "openai/gpt-oss-120b:free",
    "gemini": "gemini-flash-latest",
    "zai": "glm-4.7-flash",
    "openrouter": "openai/gpt-oss-120b:free",
    "mistral": "mistral-small-latest",
    "cohere": "command-r-08-2024",
    "cloudflare": "@cf/meta/llama-3.1-8b-instruct-fp8-fast",
    "sambanova": "gpt-oss-120b",
    "llm7": "default",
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


# ---------------------------------------------------------------------------
# Autenticacao de quem chama (passagem a producao, 2026-12-24)
#
# Fonte unica: a base. O router valida a credencial de quem chama
# contra e30_private.tokens, atraves da RPC publica e30_validar, que
# por dentro usa e30_private.valida — exatamente o mesmo mecanismo
# que valida as credenciais de todas as RPC e30_* (e30_pegar,
# e30_concluir, ...). Assim, uma credencial registada na base funciona
# igual no router local e no router da VM: cada conta (amigo,
# parceiro, colega) gera a sua credencial onde estiver e regista na
# base apenas o hash sha256 (e30_private.tokens); o valor nunca e
# partilhado com ninguem, nem precisa de existir em ficheiro no router.
#
# Fallback local: se a base nao responder (rede intermitente, chave
# anonima em falta), o router aceita os hashes do ficheiro local
# (router-credenciais.json, ou calculados de .credenciais — ver
# mapa_hashes). E bootstrap e resiliencia, nao uma segunda fonte:
# o temporizador chama o router de 3 em 3 minutos e o ciclo nao pode
# parar porque a base falhou um instante. A base e consultada
# primeiro e e a unica fonte onde credenciais novas ou rodadas
# passam a existir.
#
# Credenciais internas do proprio servidor:
# - "router": NUNCA e aceite como quem chama (nao esta em
#   NOMES_ACEITES). Serve apenas para o router se autenticar as RPC
#   da base ao registar as chamadas (ver registar) e continua a ser
#   lida do ficheiro local .credenciais, como ate aqui.
# - "temporizador": e validado como as outras credenciais (base
#   primeiro, ficheiro local como fallback), porque e ele quem pede
#   trabalho ao router em cada varredura.
# ---------------------------------------------------------------------------
NOMES_ACEITES = ("amigo", "parceiro", "colega", "temporizador")
_cache_validacao = {}  # sha256(token) -> (nome, instante de expiracao)
CACHE_VALIDACAO_S = 120


def validar_na_base(token):
    """Nome dono do token segundo a base (RPC e30_validar), ou None
    se a credencial nao for valida ou a base nao responder."""
    h = hashlib.sha256(token.encode()).hexdigest()
    agora = time.time()
    nome, expira = _cache_validacao.get(h, (None, 0))
    if nome and agora < expira:
        return nome
    try:
        r = rpc("e30_validar", {"p_token": token}, tentativas=2)
    except Exception:
        return None
    if isinstance(r, dict) and r.get("ok") and r.get("quem") in NOMES_ACEITES:
        _cache_validacao[h] = (r["quem"], agora + CACHE_VALIDACAO_S)
        return r["quem"]
    return None


def quem_chama(token):
    if not token:
        return None
    nome = validar_na_base(token)
    if nome:
        return nome
    h = hashlib.sha256(token.encode()).hexdigest()
    for n, hh in mapa_hashes().items():
        if hh == h and n in NOMES_ACEITES:
            return n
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
    """Ficheiros de chave que correspondem ao padrao, procurados em
    todas as pastas conhecidas (PASTAS_CHAVES), sem repetidos."""
    vistos, encontrados = set(), []
    for pasta in PASTAS_CHAVES:
        try:
            candidatos = sorted(pasta.glob(padrao))
        except Exception:
            continue
        for f in candidatos:
            if str(f) not in vistos:
                vistos.add(str(f))
                encontrados.append(f)
    return encontrados


def inventario_chaves():
    """servico -> [nomes de ficheiros de chave encontrados].
    So nomes de ficheiros e servicos — nunca valores. Usado no
    arranque do servico (modo ficheiros) para registar o que ha."""
    inv = {}
    for servico, padrao in PADROES_CHAVE.items():
        nomes = [f.name for f in ficheiros_chave(padrao)]
        if nomes:
            inv[servico] = nomes
    return inv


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


def conta_cloudflare():
    """Id da conta Cloudflare para o endpoint Workers AI, lido do
    ficheiro cloudflare-conta.txt procurado nas mesmas pastas das
    chaves (PASTAS_CHAVES), pela mesma ordem. O id da conta nao e
    segredo (esta publicado no CONNECTOR.md do custom.cloudflare);
    por isso vive num ficheiro de texto simples ao lado das chaves
    e nao num ficheiro .key. Devolve None se nao houver ficheiro
    ou se estiver vazio."""
    for pasta in PASTAS_CHAVES:
        f = pasta / "cloudflare-conta.txt"
        try:
            if f.exists():
                texto = f.read_text().strip()
                if texto:
                    return texto
        except Exception:
            continue
    return None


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
    if servico == "zai":
        return openai_compativel(
            "https://api.z.ai/api/paas/v4/chat/completions",
            ficheiros_chave("zai*.key"), modelo, prompt, sistema)
    if servico == "cloudflare":
        conta = conta_cloudflare()
        if not conta:
            raise RuntimeError(
                "cloudflare: falta cloudflare-conta.txt com o id da "
                "conta nas pastas de chaves conhecidas")
        return openai_compativel(
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{conta}/ai/v1/chat/completions",
            ficheiros_chave("cloudflare*.key"), modelo, prompt, sistema)
    if servico == "sambanova":
        return openai_compativel(
            "https://api.sambanova.ai/v1/chat/completions",
            ficheiros_chave("sambanova*.key"), modelo, prompt, sistema)
    if servico == "llm7":
        return openai_compativel(
            "https://api.llm7.io/v1/chat/completions",
            ficheiros_chave("llm7*.key"), modelo, prompt, sistema)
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


_REDE_TAILSCALE = ipaddress.ip_network("100.64.0.0/10")


def enderecos_escuta():
    """Enderecos onde o router ouve, lidos de E30_BIND (lista
    separada por virgulas). Omisao segura: ["127.0.0.1"].

    So sao aceites enderecos de loopback, de redes privadas, de
    link-local e da gama Tailscale (100.64.0.0/10 — que o modulo
    ipaddress nao classifica como privada). Wildcard (0.0.0.0, ::)
    e enderecos publicos sao recusados com erro no arranque: o
    router nunca ouve para a internet. Mesmo ouvindo na rede
    privada, todas as chamadas continuam a exigir credencial
    valida contra a base (ver quem_chama)."""
    brutos = [e.strip() for e in
              os.environ.get("E30_BIND", "127.0.0.1").split(",")]
    ends = []
    for b in brutos:
        if not b:
            continue
        try:
            ip = ipaddress.ip_address(b)
        except ValueError:
            raise SystemExit(f"E30_BIND: endereco invalido: {b!r}")
        if ip.is_unspecified:
            raise SystemExit(
                "E30_BIND: wildcard (0.0.0.0/::) recusado — o router "
                "nunca ouve em todos os enderecos, isso abria-o a "
                "internet. Indica enderecos concretos: 127.0.0.1 e "
                "o endereco da rede privada (tailscale ip -4).")
        if not (ip.is_loopback or ip.is_private or ip.is_link_local
                or ip in _REDE_TAILSCALE):
            raise SystemExit(
                f"E30_BIND: {b} nao e loopback nem rede privada — "
                "recusado. O router so ouve dentro da maquina e na "
                "rede privada.")
        if b not in ends:
            ends.append(b)
    return ends or ["127.0.0.1"]


class _Servidor(HTTPServer):
    def __init__(self, endereco, handler):
        if ipaddress.ip_address(endereco[0]).version == 6:
            self.address_family = socket.AF_INET6
        super().__init__(endereco, handler)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "servir":
        porta = 8790
        if "--porta" in sys.argv:
            porta = int(sys.argv[sys.argv.index("--porta") + 1])
        ends = enderecos_escuta()
        print(f"router empresa30 na porta {porta} (modo {MODO}) "
              f"a ouvir em {', '.join(ends)}", flush=True)
        if MODO == "ficheiros":
            inv = inventario_chaves()
            if inv:
                for s, nomes in inv.items():
                    print(f"chaves {s}: {', '.join(nomes)}", flush=True)
            else:
                print("chaves: nenhum ficheiro de chave encontrado "
                      "nas pastas conhecidas", flush=True)
        servidores = [_Servidor((e, porta), Handler) for e in ends]
        for s in servidores[:-1]:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            servidores[-1].serve_forever()
        except KeyboardInterrupt:
            pass
    elif len(sys.argv) >= 3 and sys.argv[1] == "testar":
        quem = sys.argv[2]
        if MODO == "ficheiros":
            print("inventario de chaves:",
                  json.dumps(inventario_chaves(), ensure_ascii=False),
                  flush=True)
        prompt = sys.argv[3] if len(sys.argv) > 3 else \
            "Responde em portugues, numa frase curta: o router da Empresa 3.0 esta a funcionar?"
        servico = sys.argv[4] if len(sys.argv) > 4 else None
        print(json.dumps(chamar(quem, prompt, servico), ensure_ascii=False, indent=1))
    else:
        sys.exit("uso: router.py servir [--porta N] | testar <quem> [prompt] [servico]")
