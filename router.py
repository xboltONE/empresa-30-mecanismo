#!/usr/bin/env python3
"""Router de chaves da Empresa 3.0 — v3.3 (quarentena e falha rápida).

Sucessor de router-novos-servicos.py. Desenho completo em
~/workspace/empresa/empresa-30/projetos/router-quarentena.md.

O que muda face à v2 e porquê (Diego, 2026-12-29: o router esperava
demasiado entre tentativas, insistia nas chaves que já falhavam e
assim "matava" as chaves gratuitas; crítica do Claude web ao desenho
inicial e revisão dele ao código incorporadas — voltas 1 e 2 na
conversa «Correção do router de chaves»):

1. Falha rápida: timeout de ligação de 5 s e de leitura de 75 s por
   tentativa; no máximo 4 tentativas por pedido, 2 por serviço, e
   prazo total de 180 s contado desde a entrada do pedido. Erros de
   limite ou de chave passam logo ao serviço seguinte.
2. Quarentena por balde (serviço + modelo) e por chave, em SQLite
   ao lado do router (sobrevive a reinícios, WAL ligado). Tabela:
   - 429 de minuto -> a CHAVE sai com espera de 60 s a duplicar até
     1 h (Retry-After ou retryDelay mandam, quando existirem);
     3 chaves do mesmo balde em 429 em 10 min quarentenam o BALDE
     (é o sinal de projeto partilhado);
   - 429 diário ("per day"/"PerDay" no corpo inteiro) -> a chave
     sai até ao reset do serviço (Gemini 08:00 UTC, resto 00:00
     UTC); 2 chaves em 429 diário quarentenam o balde até ao reset;
   - 401/403 e 400 com "api key not valid" -> só essa chave fora,
     até reativação manual;
   - 404 -> serviço + modelo fora, até reativação manual
     (erro de configuração, não de cota);
   - 503/5xx/timeout -> ao fim de 3 seguidos no balde, o balde sai
     por 30 s, depois 2 min, depois 10 min; em meio-aberto, um só
     5xx repõe logo a quarentena no nível seguinte;
   - outros 400/413/422 -> o pedido pode estar mal: roda para o
     serviço seguinte e só se devolve 400 ao chamador se DOIS
     serviços recusarem;
   - sem ficheiros de chave -> o serviço nem é tentado.
3. Acesso só com motivo (regra do Diego): não há sondagem. Quando
   a quarentena expira, o próximo pedido real faz UMA tentativa
   nesse balde (meio-aberto), com o estado relido já dentro do
   semáforo do balde; se falhar, a quarentena renova maior.
4. Prevenir o 429: contadores por balde (dia) e intervalo mínimo
   entre chamadas ao mesmo balde; rotação round-robin pelas
   chaves saudáveis de cada balde (deduplicadas por impressão
   digital), em vez de começar sempre pela primeira chave.
5. Cohere é reserva: fim da ordem, teto diário de chamadas, e só
   entra quando a frente está em quarentena — nunca porque um
   balde da frente está apenas ocupado ou dentro do intervalo.
   Mistral, OpenRouter e SambaNova começam desativados (sem
   chaves, 404 de permissão e decisão do Diego) e só voltam com
   o comando de reativação.
6. Nada disponível -> HTTP 503 com Retry-After (segundos até ao
   fim da quarentena mais curta); falhas com tentativas também
   levam Retry-After. Os chamadores esperam em vez de insistirem.
7. Concorrência: servidor com threads, máximo de 4 pedidos em
   simultâneo e 1 chamada de cada vez por balde.
8. Segurança das chaves: cada chave é validada ao ler (uma linha,
   sem espaços) e nenhum texto de erro chega aos registos ou ao
   chamador sem passar por um filtro que apaga os valores das
   chaves lidas neste processo. O registo na base é assíncrono
   (fila com thread própria) para uma base em baixo nunca
   prender uma chamada nem um semáforo.

Comandos:
  router-v3.py servir [--porta 8790]
  router-v3.py testar <quem> [prompt] [servico]
  router-v3.py estado
  router-v3.py reativar <servico> [ficheiro-de-chave]

Protocolo: POST /chat, header "X-Credencial: <token>", corpo JSON
{"prompt": "...", "servico": "groq"?, "modelo": "..."?, "sistema": "..."?}
Resposta: {"ok": true, "servico": ..., "modelo": ..., "texto": ...}
ou {"ok": false, "erros": [...], "retry_after": N} (502), ou, sem
nada disponível, {"ok": false, "indisponivel": true,
"retry_after": N} (503), ou 400 se dois serviços recusarem o pedido.

Endereços de escuta (E30_BIND): como na v2 — só loopback, redes
privadas e gama Tailscale; wildcard e endereços públicos recusados.
Autenticação de quem chama: como na v2 (base via RPC e30_validar,
com fallback para o ficheiro local de hashes).
"""
import hashlib, http.client, ipaddress, json, os, pathlib, queue, random, re, socket, sqlite3, subprocess, sys, threading, time, urllib.parse, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

BASE = pathlib.Path(__file__).resolve().parent
MODO = os.environ.get("E30_MODO", "connectores")
CHAVES_DIR = pathlib.Path(os.environ.get(
    "E30_CHAVES_DIR", str(pathlib.Path.home() / "empresa-agentes")))


def _casas_candidatas():
    """Homes onde podem viver os ficheiros de chave — igual à v2
    (ver o comentário extenso lá: o defeito de 2026-12-24 era o
    router como root só ver a sua própria home)."""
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
ESTADO_FILE = pathlib.Path(os.environ.get(
    "E30_ESTADO", str(BASE / "router-estado.db")))

# Ordem útil (desenho, ponto 7): os saudáveis primeiro, a reserva
# (Cohere) no fim. Serviços fora desta lista não são chamados.
ORDEM = ["gemini", "cloudflare", "groq", "vaaya", "zai", "cohere"]
RESERVA = {"cohere"}
# Desativados à nascença (desenho, ponto 7): sem chaves, 404 de
# configuração e decisão do Diego. Só voltam com `reativar`.
DESATIVADOS_INICIAIS = {
    "mistral": "sem ficheiros de chave configurados",
    "openrouter": "404: falta o passo de permissão na conta",
    "sambanova": "fora por decisão do Diego",
}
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

# Afinação (desenho, pontos 1, 4 e 5). Valores em segundos.
TIMEOUT_LIGAR = 5
TIMEOUT_LEITURA = 75
PRAZO_PEDIDO = 180
MAX_TENTATIVAS = 4
MAX_POR_SERVICO = 2
MAX_SIMULTANEOS = 4
MIN_RESTANTE_TENTATIVA = 20  # não arrancar tentativas condenadas
INTERVALO_MIN = {"gemini": 4.0, "groq": 2.0}  # resto: 1.0
INTERVALO_MIN_DEFEITO = 1.0
TETO_DIARIO = {"cohere": 30}  # reserva: 1.000/mês na chave de teste
QUARENTENA_429_BASE = 60
QUARENTENA_429_TETO = 3600
QUARENTENA_5XX = [30, 120, 600]
RETRY_AFTER_INDEFINIDO = 3600  # 401/404: só a reativação resolve
HORA_RESET = {"gemini": 8}  # resto: 0 (00:00 UTC)

# ---------------------------------------------------------------------------
# Deteção de recusa / não-resposta — igual à v2 (uma recusa ou uma
# resposta vazia NÃO conta como sucesso; manter em sincronia com
# temporizador.py).
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Valores de chaves lidos neste processo: servem só para os apagar
# de qualquer texto de erro antes de ele sair do router (registo
# ou resposta). Nunca são escritos em lado nenhum.
# ---------------------------------------------------------------------------
_valores_chaves = set()
_lock_valores = threading.Lock()


def _nota_valor(valor):
    if valor and len(valor) >= 8:
        with _lock_valores:
            _valores_chaves.add(valor)


def limpa(texto):
    """Substitui por *** qualquer valor de chave conhecido e
    qualquer sequência longa com ar de chave (revisão, volta 3:
    no modo connectores o router nunca lê as chaves, por isso o
    conjunto de valores não chega). Filtrar sempre ANTES de
    cortar o texto — uma chave apanhada pelo corte passaria
    em parte."""
    t = str(texto)
    with _lock_valores:
        valores = list(_valores_chaves)
    for v in valores:
        if v in t:
            t = t.replace(v, "***")
    return re.sub(r"[A-Za-z0-9_\-\.]{24,}",
                  lambda m: m[0] if m[0].rstrip(".").endswith(".key")
                  else "***", t)


# ---------------------------------------------------------------------------
# Credenciais de quem chama e RPC da base — igual à v2.
# ---------------------------------------------------------------------------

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
        try:
            return json.loads(HASH_FILE.read_text())
        except Exception:
            pass
    return {n: hashlib.sha256(t.encode()).hexdigest()
            for n, t in ler_credenciais().items()}


NOMES_ACEITES = ("amigo", "parceiro", "colega", "temporizador")
_cache_validacao = {}  # sha256(token) -> (nome, instante de expiracao)
CACHE_VALIDACAO_S = 120


def rpc(nome_funcao, corpo, tentativas=3, timeout=30):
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
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode() or "null")
        except Exception as e:  # proxy local intermitente; repetir nao duplica o registo de forma grave
            ultimo = e
            time.sleep(2 * (i + 1))
    raise ultimo


def validar_na_base(token):
    """Nome dono do token segundo a base (RPC e30_validar), ou None
    se a credencial nao for valida ou a base nao responder."""
    h = hashlib.sha256(token.encode()).hexdigest()
    agora = time.time()
    nome, expira = _cache_validacao.get(h, (None, 0))
    if nome and agora < expira:
        return nome
    try:
        r = rpc("e30_validar", {"p_token": token}, tentativas=2, timeout=8)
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


# ---------------------------------------------------------------------------
# Registo na base: assíncrono (revisão do Claude, ponto 8). Uma
# fila e uma thread; registar() nunca bloqueia nem levanta.
# ---------------------------------------------------------------------------
_fila_registos = queue.Queue(maxsize=1000)


def _trabalhador_registos():
    while True:
        item = _fila_registos.get()
        try:
            quem, servico, modelo, ok, detalhe = item
            tok = ler_credenciais().get("router")
            if tok:
                rpc("e30_registar_chamada", {
                    "p_token": tok, "p_quem": quem, "p_servico": servico,
                    "p_modelo": modelo, "p_ok": ok,
                    "p_detalhe": limpa(detalhe)[:400]})
        except Exception:
            pass  # registar nunca pode derrubar uma chamada
        finally:
            _fila_registos.task_done()


threading.Thread(target=_trabalhador_registos, daemon=True).start()


def registar(quem, servico, modelo, ok, detalhe=""):
    try:
        _fila_registos.put_nowait((quem, servico, modelo, ok, detalhe))
    except queue.Full:
        pass  # fila cheia: perde-se o registo, nunca a chamada


def descarregar_registos(timeout=10):
    """Espera que a fila de registos esvazie (saída dos comandos)."""
    limite = time.time() + timeout
    while _fila_registos.unfinished_tasks and time.time() < limite:
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# Estado: quarentenas, contadores e rotação (SQLite na VM, WAL).
# Tabelas:
#   chaves(fp, servico, ficheiro, quarentena_ate, motivo, nivel_429)
#   baldes(servico, modelo, quarentena_ate, motivo, falhas_seguidas,
#          nivel_429, nivel_5xx, ultima_chamada)
#   contadores(servico, dia, chamadas)
#   meta(chave, valor) — cursor round-robin, serviços desativados e
#          strikes de 429 por balde (janela curta, em JSON)
# quarentena_ate é epoch UTC; INF = sem prazo (só reativação manual).
# ---------------------------------------------------------------------------
INF = float("inf")
_lock = threading.Lock()
_db = None


def _bd():
    global _db
    if _db is None:
        _db = sqlite3.connect(str(ESTADO_FILE), check_same_thread=False)
        _db.execute("PRAGMA journal_mode=WAL")
        _db.execute("PRAGMA busy_timeout=5000")
        _db.executescript("""
        CREATE TABLE IF NOT EXISTS chaves(
            fp TEXT PRIMARY KEY, servico TEXT, ficheiro TEXT,
            quarentena_ate REAL DEFAULT 0, motivo TEXT DEFAULT '',
            nivel_429 INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS baldes(
            servico TEXT, modelo TEXT, quarentena_ate REAL DEFAULT 0,
            motivo TEXT DEFAULT '', falhas_seguidas INTEGER DEFAULT 0,
            nivel_429 INTEGER DEFAULT 0, nivel_5xx INTEGER DEFAULT 0,
            ultima_chamada REAL DEFAULT 0,
            PRIMARY KEY(servico, modelo));
        CREATE TABLE IF NOT EXISTS contadores(
            servico TEXT, dia TEXT, chamadas INTEGER DEFAULT 0,
            PRIMARY KEY(servico, dia));
        CREATE TABLE IF NOT EXISTS meta(
            chave TEXT PRIMARY KEY, valor TEXT);
        """)
        colunas = [r[1] for r in _db.execute("PRAGMA table_info(chaves)")]
        if "nivel_429" not in colunas:
            _db.execute("ALTER TABLE chaves ADD COLUMN "
                        "nivel_429 INTEGER DEFAULT 0")
        with _db:
            if not _db.execute(
                    "SELECT valor FROM meta WHERE chave='seed_v3'").fetchone():
                for s, motivo in DESATIVADOS_INICIAIS.items():
                    _db.execute(
                        "INSERT OR REPLACE INTO meta(chave, valor) "
                        "VALUES(?, ?)", (f"desativado:{s}", motivo))
                _db.execute(
                    "INSERT INTO meta(chave, valor) VALUES('seed_v3', '1')")
    return _db


def _balde(servico, modelo):
    db = _bd()
    row = db.execute(
        "SELECT quarentena_ate, motivo, falhas_seguidas, nivel_429, "
        "nivel_5xx, ultima_chamada FROM baldes "
        "WHERE servico=? AND modelo=?", (servico, modelo)).fetchone()
    if row is None:
        return {"ate": 0.0, "motivo": "", "falhas": 0, "n429": 0,
                "n5xx": 0, "ultima": 0.0}
    return {"ate": row[0], "motivo": row[1], "falhas": row[2],
            "n429": row[3], "n5xx": row[4], "ultima": row[5]}


def _grava_balde(servico, modelo, b):
    db = _bd()
    with db:
        db.execute(
            "INSERT INTO baldes(servico, modelo, quarentena_ate, motivo, "
            "falhas_seguidas, nivel_429, nivel_5xx, ultima_chamada) "
            "VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(servico, modelo) DO UPDATE SET "
            "quarentena_ate=excluded.quarentena_ate, "
            "motivo=excluded.motivo, "
            "falhas_seguidas=excluded.falhas_seguidas, "
            "nivel_429=excluded.nivel_429, nivel_5xx=excluded.nivel_5xx, "
            "ultima_chamada=excluded.ultima_chamada",
            (servico, modelo, b["ate"], b["motivo"], b["falhas"],
             b["n429"], b["n5xx"], b["ultima"]))


def servico_desativado(servico):
    with _lock:
        row = _bd().execute(
            "SELECT valor FROM meta WHERE chave=?",
            (f"desativado:{servico}",)).fetchone()
    return row[0] if row else None


def _chave_row(fp):
    row = _bd().execute(
        "SELECT quarentena_ate, nivel_429 FROM chaves WHERE fp=?",
        (fp,)).fetchone()
    return (row[0], row[1]) if row else (0.0, 0)


def chave_quarentena(fp):
    with _lock:
        return _chave_row(fp)[0]


def quarentenar_chave(fp, servico, ficheiro, ate, motivo, nivel_429=None):
    with _lock:
        db = _bd()
        with db:
            if nivel_429 is None:
                db.execute(
                    "INSERT INTO chaves(fp, servico, ficheiro, "
                    "quarentena_ate, motivo) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(fp) DO UPDATE SET "
                    "quarentena_ate=excluded.quarentena_ate, "
                    "motivo=excluded.motivo",
                    (fp, servico, ficheiro, ate, motivo))
            else:
                db.execute(
                    "INSERT INTO chaves(fp, servico, ficheiro, "
                    "quarentena_ate, motivo, nivel_429) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(fp) DO UPDATE SET "
                    "quarentena_ate=excluded.quarentena_ate, "
                    "motivo=excluded.motivo, nivel_429=excluded.nivel_429",
                    (fp, servico, ficheiro, ate, motivo, nivel_429))


def balde_quarentena(servico, modelo):
    with _lock:
        return _balde(servico, modelo)["ate"]


def registar_chamada_balde(servico, modelo):
    """Marca o instante da chamada ao balde (intervalo mínimo) e
    soma o contador diário do serviço."""
    agora = time.time()
    dia = time.strftime("%Y-%m-%d", time.gmtime(agora))
    with _lock:
        b = _balde(servico, modelo)
        b["ultima"] = agora
        _grava_balde(servico, modelo, b)
        db = _bd()
        with db:
            db.execute(
                "INSERT INTO contadores(servico, dia, chamadas) "
                "VALUES(?,?,1) ON CONFLICT(servico, dia) DO UPDATE "
                "SET chamadas=chamadas+1", (servico, dia))


def chamadas_hoje(servico):
    dia = time.strftime("%Y-%m-%d", time.gmtime())
    with _lock:
        row = _bd().execute(
            "SELECT chamadas FROM contadores WHERE servico=? AND dia=?",
            (servico, dia)).fetchone()
    return row[0] if row else 0


def proxima_chave(servico, ficheiros):
    """Round-robin persistido pelas chaves não quarentenadas,
    deduplicadas por impressão digital (a mesma chave em dois
    ficheiros conta uma vez). Devolve (ficheiro, fp) ou
    (None, None). Ficheiros ilegíveis são saltados."""
    agora = time.time()
    livres, vistos = [], set()
    for f in ficheiros:
        try:
            fp = hashlib.sha256(f.read_bytes()).hexdigest()
        except Exception:
            continue
        if fp in vistos:
            continue
        vistos.add(fp)
        if chave_quarentena(fp) <= agora:
            livres.append((f, fp))
    if not livres:
        return None, None
    with _lock:
        db = _bd()
        row = db.execute("SELECT valor FROM meta WHERE chave=?",
                         (f"cursor:{servico}",)).fetchone()
        idx = int(row[0]) if row else 0
        escolha = livres[idx % len(livres)]
        with db:
            db.execute(
                "INSERT INTO meta(chave, valor) VALUES(?, ?) "
                "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                (f"cursor:{servico}", str(idx + 1)))
    return escolha


def _espera_chaves(servico, ficheiros):
    """Instante em que a primeira chave do serviço volta a estar
    livre. INF só se todas as chaves estiverem sem prazo."""
    agora = time.time()
    if ficheiros and ficheiros[0] is None:  # modo connectores
        ate = chave_quarentena(f"connector:{servico}")
        if ate == INF:
            return agora + RETRY_AFTER_INDEFINIDO
        return max(ate, agora + 1)
    fins = []
    for f in ficheiros or []:
        try:
            fp = hashlib.sha256(f.read_bytes()).hexdigest()
        except Exception:
            continue
        fins.append(chave_quarentena(fp))
    if not fins:
        return agora + RETRY_AFTER_INDEFINIDO
    menor = min(fins)
    if menor == INF:
        return agora + RETRY_AFTER_INDEFINIDO
    return max(menor, agora + 1)


def _proximo_reset(servico):
    """Próximo reset diário do serviço em UTC (Gemini 08:00,
    resto 00:00)."""
    import calendar
    hora = HORA_RESET.get(servico, 0)
    agora = time.gmtime()
    base = calendar.timegm(agora[:3] + (hora, 0, 0) + agora[6:])
    if base <= time.time():
        base += 86400
    return base


def _strike_429(servico, modelo, janela_s, limiar):
    """Regista um 429 no balde e diz se os strikes dentro da
    janela chegaram ao limiar (sinal de projeto partilhado)."""
    agora = time.time()
    chave_meta = f"strikes429:{servico}:{modelo}"
    with _lock:
        db = _bd()
        row = db.execute("SELECT valor FROM meta WHERE chave=?",
                         (chave_meta,)).fetchone()
        try:
            marcas = json.loads(row[0]) if row else []
        except Exception:
            marcas = []
        marcas = [t for t in marcas if agora - t < janela_s] + [agora]
        with db:
            db.execute(
                "INSERT INTO meta(chave, valor) VALUES(?, ?) "
                "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                (chave_meta, json.dumps(marcas)))
    return len(marcas) >= limiar


def aplicar_erro(servico, modelo, fp, ficheiro, erro, meio_aberto=False):
    """Aplica a tabela de quarentenas ao erro classificado.
    Devolve a ação: 'chave' (tentar outra chave do mesmo balde),
    'balde' (passar ao serviço seguinte) ou 'pedido' (dois serviços
    já recusaram o pedido; tratar no chamador)."""
    agora = time.time()
    tipo = erro["tipo"]
    if tipo == "pedido":
        return "pedido"
    if tipo == "chave":
        quarentenar_chave(fp, servico, ficheiro, INF,
                          f"{erro['status']}: {erro['resumo']}")
        return "chave"
    if tipo == "config":
        with _lock:
            b = _balde(servico, modelo)
            b["ate"], b["motivo"] = INF, f"404/config: {erro['resumo']}"
            _grava_balde(servico, modelo, b)
        return "balde"
    if tipo == "limite_diario":
        reset = _proximo_reset(servico)
        # Fora do Gemini respeita-se o Retry-After quando é mais
        # curto que o reset. No Gemini a chave fica fora até ao
        # reset: uma espera curta voltaria a chamá-la o dia todo.
        if erro.get("retry_after") and servico != "gemini":
            ate = min(reset, agora + erro["retry_after"])
        else:
            ate = reset
        quarentenar_chave(fp, servico, ficheiro, ate,
                          f"429 diário: {erro['resumo']}")
        if _strike_429(servico, modelo, 3600, 2):
            with _lock:
                b = _balde(servico, modelo)
                b["ate"] = ate
                b["motivo"] = f"429 diário x2 chaves: {erro['resumo']}"
                _grava_balde(servico, modelo, b)
        return "balde"
    if tipo == "limite":
        with _lock:
            _, nivel = _chave_row(fp)
        if erro.get("retry_after"):
            # O tempo do fornecedor é exato: sem jitter, para
            # nunca voltar antes (revisão, volta 3).
            espera = erro["retry_after"]
            novo_nivel = nivel
        else:
            espera = min(QUARENTENA_429_TETO,
                         QUARENTENA_429_BASE * (2 ** nivel))
            espera *= random.uniform(1.0, 1.1)
            novo_nivel = min(nivel + 1, 6)
        quarentenar_chave(fp, servico, ficheiro, agora + espera,
                          f"429: {erro['resumo']}", nivel_429=novo_nivel)
        if _strike_429(servico, modelo, 600, 3):
            with _lock:
                b = _balde(servico, modelo)
                b["ate"] = agora + espera
                b["motivo"] = f"429 x3 chaves: {erro['resumo']}"
                _grava_balde(servico, modelo, b)
        return "balde"
    if tipo == "servidor":
        with _lock:
            b = _balde(servico, modelo)
            if meio_aberto:
                espera = QUARENTENA_5XX[min(b["n5xx"],
                                             len(QUARENTENA_5XX) - 1)]
                b["ate"] = agora + espera
                b["motivo"] = f"5xx em meio-aberto: {erro['resumo']}"
                b["n5xx"] = min(b["n5xx"] + 1, len(QUARENTENA_5XX) - 1)
                b["falhas"] = 0
                _grava_balde(servico, modelo, b)
                return "balde"
            b["falhas"] += 1
            if b["falhas"] >= 3:
                espera = QUARENTENA_5XX[min(b["n5xx"],
                                             len(QUARENTENA_5XX) - 1)]
                b["ate"] = agora + espera
                b["motivo"] = f"5xx/timeout x3: {erro['resumo']}"
                b["n5xx"] = min(b["n5xx"] + 1, len(QUARENTENA_5XX) - 1)
                b["falhas"] = 0
                _grava_balde(servico, modelo, b)
                return "balde"
            _grava_balde(servico, modelo, b)
        return "chave"  # outra chave pode cair noutro servidor
    return "balde"


def sucesso_balde(servico, modelo, fp):
    with _lock:
        b = _balde(servico, modelo)
        b["falhas"], b["n429"], b["n5xx"] = 0, 0, 0
        if b["ate"] <= time.time():
            b["ate"], b["motivo"] = 0.0, ""
        _grava_balde(servico, modelo, b)
        db = _bd()
        with db:
            db.execute(
                "UPDATE chaves SET nivel_429=0 WHERE fp=?", (fp,))
            # Um sucesso limpa os strikes de 429 do balde
            # (revisão, volta 3: 429s intercalados com sucessos
            # não podem fechar o balde).
            db.execute("DELETE FROM meta WHERE chave=?",
                       (f"strikes429:{servico}:{modelo}",))


# ---------------------------------------------------------------------------
# Erros classificados das chamadas HTTP.
# ---------------------------------------------------------------------------

class ErroChamada(Exception):
    def __init__(self, tipo, resumo, status=None, retry_after=None):
        super().__init__(resumo)
        self.erro = {"tipo": tipo, "resumo": limpa(resumo)[:200],
                     "status": status, "retry_after": retry_after}


_CHAVE_INVALIDA = ("api key not valid", "api_key_invalid",
                   "invalid api key", "api key invalid",
                   "invalid_api_key")


def _classifica_http(status, corpo, cabecalhos):
    texto = corpo or ""
    limpo = limpa(texto)  # filtrar ANTES de qualquer corte
    baixo = texto.lower()
    ra = cabecalhos.get("Retry-After") if cabecalhos else None
    retry_after = None
    if ra:
        try:
            retry_after = float(ra)
        except ValueError:
            retry_after = None
    if retry_after is None:
        m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', texto)
        if m:
            retry_after = float(m.group(1))
    # "inf", "nan", negativos ou mais de um dia: ignorar.
    if retry_after is not None and not 0 < retry_after <= 86400:
        retry_after = None
    if status == 429:
        if "per day" in baixo or "perday" in baixo or "daily" in baixo:
            return ErroChamada("limite_diario", "HTTP 429 diário",
                               status, retry_after)
        return ErroChamada("limite", "HTTP 429", status, retry_after)
    if status in (401, 402, 403):
        return ErroChamada("chave", f"HTTP {status}", status)
    if status == 400 and any(p in baixo for p in _CHAVE_INVALIDA):
        return ErroChamada("chave", "HTTP 400: chave inválida", status)
    if status == 404:
        return ErroChamada("config", "HTTP 404", status)
    if status in (400, 413, 422):
        return ErroChamada("pedido",
                           f"HTTP {status}: {limpo[:120]}", status)
    if 500 <= status < 600:
        return ErroChamada("servidor", f"HTTP {status}", status)
    return ErroChamada("servidor",
                       f"HTTP {status}: {limpo[:120]}", status)


def http_json(url, chave, corpo, timeout_leitura=None, extra=None):
    """POST JSON: ligação em 5 s, leitura limitada por
    timeout_leitura (defeito TIMEOUT_LEITURA). Levanta ErroChamada
    classificado em qualquer falha."""
    leitura = timeout_leitura or TIMEOUT_LEITURA
    u = urllib.parse.urlsplit(url)
    porta = u.port or (443 if u.scheme == "https" else 80)
    caminho = u.path + (("?" + u.query) if u.query else "")
    headers = {"Authorization": f"Bearer {chave}",
               "Content-Type": "application/json",
               "User-Agent": "Mozilla/5.0 (empresa30-router)"}
    if extra:
        headers.update(extra)
    esgotado = threading.Event()
    relogio = conn = None
    try:
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(u.hostname, porta,
                                               timeout=TIMEOUT_LIGAR)
        else:
            conn = http.client.HTTPConnection(u.hostname, porta,
                                              timeout=TIMEOUT_LIGAR)
        conn.request("POST", caminho, body=json.dumps(corpo).encode(),
                     headers=headers)
        sock = conn.sock
        sock.settimeout(leitura)

        def cortar():
            esgotado.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        relogio = threading.Timer(leitura, cortar)
        relogio.daemon = True
        relogio.start()
        resp = conn.getresponse()
        dados = resp.read().decode("utf-8", "replace")
        if esgotado.is_set():
            raise TimeoutError
    except (socket.timeout, TimeoutError):
        raise ErroChamada("servidor", "timeout")
    except Exception as e:
        if esgotado.is_set():
            raise ErroChamada("servidor", "timeout")
        raise ErroChamada("servidor", f"{type(e).__name__}: {e}")
    finally:
        if relogio:
            relogio.cancel()
        if conn:
            conn.close()
    if resp.status != 200:
        raise _classifica_http(resp.status, dados, resp.headers)
    try:
        return json.loads(dados)
    except Exception:
        raise ErroChamada("servidor", "resposta não-JSON")


# ---------------------------------------------------------------------------
# Adaptadores: UMA tentativa, UMA chave. (Na v2, openai_compativel
# percorria todas as chaves com timeout de 180 s cada — era esse o
# defeito central.)
# ---------------------------------------------------------------------------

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
    So nomes de ficheiros e servicos — nunca valores."""
    inv = {}
    for servico, padrao in PADROES_CHAVE.items():
        nomes = [f.name for f in ficheiros_chave(padrao)]
        if nomes:
            inv[servico] = nomes
    return inv


def conta_cloudflare():
    """Id da conta Cloudflare, lido de cloudflare-conta.txt nas
    pastas das chaves (igual à v2; o id não é segredo)."""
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


_URLS = {
    "cohere": "https://api.cohere.com/v2/chat",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "mistral": "https://api.mistral.ai/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "vaaya": "https://vaaya.ai/api/llm/v1/chat/completions",
    "zai": "https://api.z.ai/api/paas/v4/chat/completions",
    "sambanova": "https://api.sambanova.ai/v1/chat/completions",
    "llm7": "https://api.llm7.io/v1/chat/completions",
}


def ler_chave(ficheiro):
    """Lê e valida uma chave: uma linha, sem espaços. Um ficheiro
    mal formado conta como erro dessa chave (revisão, ponto 1:
    sem esta validação, a chave inteira podia acabar no texto de
    uma exceção e daí nos registos)."""
    bruto = ficheiro.read_text()
    for linha in bruto.splitlines():
        _nota_valor(linha.strip())
    valor = bruto.strip()
    _nota_valor(valor)
    if not valor or any(c.isspace() for c in valor):
        raise ErroChamada("chave", "ficheiro de chave mal formado")
    return valor


def tentar_ficheiro(servico, modelo, prompt, sistema, ficheiro,
                    timeout_leitura):
    """Uma tentativa com a chave de `ficheiro`. Levanta ErroChamada."""
    def texto_ou_erro(t):
        if t is not None and not isinstance(t, str):
            raise ErroChamada("servidor",
                              "resposta com formato inesperado")
        return t

    chave = ler_chave(ficheiro)
    msgs = ([{"role": "system", "content": sistema}] if sistema else []) + \
           [{"role": "user", "content": prompt}]
    if servico == "cohere":
        r = http_json(_URLS["cohere"], chave,
                      {"model": modelo, "messages": msgs},
                      timeout_leitura=timeout_leitura)
        try:
            return texto_ou_erro(r["message"]["content"][0]["text"])
        except Exception:
            raise ErroChamada("servidor",
                              "resposta com formato inesperado (cohere)")
    if servico == "cloudflare":
        conta = conta_cloudflare()
        if not conta:
            raise ErroChamada(
                "config",
                "cloudflare: falta cloudflare-conta.txt nas pastas de chaves")
        url = ("https://api.cloudflare.com/client/v4/accounts/"
               f"{conta}/ai/v1/chat/completions")
    else:
        url = _URLS.get(servico)
        if not url:
            raise ErroChamada("config", f"serviço desconhecido: {servico}")
    r = http_json(url, chave, {"model": modelo, "messages": msgs},
                  timeout_leitura=timeout_leitura)
    try:
        return texto_ou_erro(r["choices"][0]["message"]["content"])
    except Exception:
        raise ErroChamada("servidor",
                          "resposta com formato inesperado")


def tentar_connector(servico, modelo, prompt, sistema, restante):
    """Uma tentativa via CLI do connector (modo connectores).
    O erro do CLI vem em texto; só se confia num código HTTP
    quando ele aparece junto de uma palavra de contexto (http,
    status, erro...), nunca num número solto."""
    nome = CONNECTORES.get(servico)
    if not nome:
        raise ErroChamada("config", f"sem connector de chat para {servico}")
    cli = CONN_DIR / nome / "bin" / f"{nome.split('.')[1]}_api.py"
    texto = (sistema + "\n\n" if sistema else "") + prompt
    try:
        r = subprocess.run([sys.executable, str(cli), "chat", modelo, texto],
                           capture_output=True, text=True,
                           timeout=max(5.0, min(TIMEOUT_LEITURA + 15,
                                                restante)))
    except subprocess.TimeoutExpired:
        raise ErroChamada("servidor", "timeout do connector")
    out = (r.stdout or "").strip()
    if r.returncode == 0 and out:
        return out
    bruto = r.stderr or out or "sem resposta"  # filtrado à saída
    m = re.search(r"(?:http|status|code|código|erro|error)\D{0,12}(\d{3})",
                  bruto, re.IGNORECASE)
    if m:
        raise _classifica_http(int(m.group(1)), bruto, {})
    raise ErroChamada("servidor", bruto)  # ErroChamada filtra e corta


# ---------------------------------------------------------------------------
# O motor: chamar()
# ---------------------------------------------------------------------------
_semaforo_global = threading.Semaphore(MAX_SIMULTANEOS)
_semaforos_balde = {}


def _semaforo_balde(servico, modelo):
    chave = (servico, modelo)
    with _lock:
        if chave not in _semaforos_balde:
            _semaforos_balde[chave] = threading.Semaphore(1)
    return _semaforos_balde[chave]


def chamar(quem, prompt, servico=None, modelo=None, sistema=None,
           prazo_abs=None):
    prazo_abs = prazo_abs or (time.time() + PRAZO_PEDIDO)
    espera = prazo_abs - time.time()
    if espera <= 0 or not _semaforo_global.acquire(timeout=espera):
        return {"ok": False, "indisponivel": True, "retry_after": 30}
    try:
        return _chamar(quem, prompt, servico, modelo, sistema, prazo_abs)
    finally:
        _semaforo_global.release()


def _chamar(quem, prompt, servico, modelo, sistema, prazo):
    tentativas = 0
    erros = []
    esperas = []
    recusas = 0
    # O serviço explicitamente pedido vai sempre à frente,
    # mesmo que seja a reserva (revisão, volta 3).
    frente = ([servico] if servico else []) + \
             [s for s in ORDEM if s != servico and s not in RESERVA]
    reserva = [s for s in ORDEM if s in RESERVA and s != servico]

    def corre_servico(s):
        """Corre um serviço. Devolve (tipo, resultado) com tipo em
        'ok', 'falhou', 'suave' (ocupado/intervalo), 'duro'
        (quarentena/config/sem chaves) ou 'pedido' (recusa 4xx)."""
        nonlocal tentativas, recusas
        m = modelo if (servico == s and modelo) else MODELOS.get(s)
        if not m or servico_desativado(s):
            return "duro", None
        if MODO == "ficheiros":
            padrao = PADROES_CHAVE.get(s)
            if not padrao:
                return "duro", None  # serviço desconhecido
            ficheiros = ficheiros_chave(padrao)
            if not ficheiros:
                return "duro", None  # sem chaves: nem é tentado
            if s == "cloudflare" and not conta_cloudflare():
                return "duro", None  # falta a conta: não grava estado
        else:
            if s not in CONNECTORES:
                return "duro", None  # sem connector: salta sem gravar
            ficheiros = [None]
        teto = TETO_DIARIO.get(s)
        if teto and chamadas_hoje(s) >= teto:
            esperas.append(_proximo_reset(s))
            return "duro", None
        sem_balde = _semaforo_balde(s, m)
        if not sem_balde.acquire(blocking=False):
            esperas.append(time.time() + 15)
            return "suave", None
        try:
            # Estado relido já dentro do semáforo (revisão, ponto 5).
            agora = time.time()
            with _lock:
                b = _balde(s, m)
            if b["ate"] == INF:
                esperas.append(agora + RETRY_AFTER_INDEFINIDO)
                return "duro", None
            if b["ate"] > agora:
                esperas.append(b["ate"])
                return "duro", None
            meio_aberto = b["ate"] > 0
            intervalo = INTERVALO_MIN.get(s, INTERVALO_MIN_DEFEITO)
            if agora - b["ultima"] < intervalo:
                esperas.append(b["ultima"] + intervalo)
                return "suave", None
            tentadas = set()
            feitas = 0
            while (tentativas < MAX_TENTATIVAS
                   and feitas < MAX_POR_SERVICO
                   and time.time() < prazo):
                if MODO == "ficheiros":
                    f, fp = proxima_chave(s, ficheiros)
                    if f is None or fp in tentadas:
                        break
                    tentadas.add(fp)
                    nome_f = f.name
                else:
                    f, fp, nome_f = None, f"connector:{s}", s
                    if chave_quarentena(fp) > time.time():
                        break
                restante = prazo - time.time()
                if restante < MIN_RESTANTE_TENTATIVA:
                    break  # não arrancar tentativas condenadas
                tentativas += 1
                feitas += 1
                registar_chamada_balde(s, m)
                try:
                    if MODO == "ficheiros":
                        texto = tentar_ficheiro(
                            s, m, prompt, sistema, f,
                            min(TIMEOUT_LEITURA, restante))
                    else:
                        texto = tentar_connector(
                            s, m, prompt, sistema, restante)
                except ErroChamada as e:
                    registar(quem, s, m, False,
                             f"{nome_f}: {e.erro['resumo']}")
                    erros.append(f"{s}/{nome_f}: {e.erro['resumo']}")
                    if e.erro["tipo"] == "pedido":
                        return "pedido", None
                    acao = aplicar_erro(s, m, fp, nome_f, e.erro,
                                        meio_aberto=meio_aberto)
                    if acao == "balde" or meio_aberto:
                        break
                    continue  # 'chave': tentar a próxima chave
                except Exception as e:  # nunca rebentar sem resposta
                    resumo = limpa(f"{type(e).__name__}: {e}")[:200]
                    registar(quem, s, m, False, f"{nome_f}: {resumo}")
                    erros.append(f"{s}/{nome_f}: {resumo}")
                    acao = aplicar_erro(
                        s, m, fp, nome_f,
                        {"tipo": "servidor", "resumo": resumo,
                         "status": None, "retry_after": None},
                        meio_aberto=meio_aberto)
                    if acao == "balde" or meio_aberto:
                        break
                    continue
                if resposta_recusada(texto):
                    registar(quem, s, m, False,
                             f"{nome_f}: recusa/resposta vazia")
                    erros.append(f"{s}/{nome_f}: recusa/resposta vazia")
                    break  # como na v2: recusa roda para outro serviço
                sucesso_balde(s, m, fp)
                registar(quem, s, m, True)
                return "ok", {"ok": True, "servico": s, "modelo": m,
                              "texto": texto}
            if feitas == 0:
                # Sem nenhuma chave livre: a espera é o fim da
                # quarentena mais curta das chaves do serviço —
                # 3600 só se todas forem sem prazo (revisão,
                # volta 3).
                esperas.append(_espera_chaves(s, ficheiros))
                return "duro", None
            return "falhou", None
        finally:
            sem_balde.release()

    suave = False
    for s in frente:
        if tentativas >= MAX_TENTATIVAS or time.time() >= prazo:
            break
        tipo, resultado = corre_servico(s)
        if tipo == "ok":
            return resultado
        if tipo == "suave":
            suave = True
        if tipo == "pedido":
            recusas += 1
            if recusas >= 2:
                return {"ok": False, "pedido_invalido": True,
                        "erros": erros}
    # A reserva só entra com a frente em quarentena (revisão,
    # ponto 10): frente apenas ocupada ou em intervalo não a gasta.
    if not suave:
        for s in reserva:
            if tentativas >= MAX_TENTATIVAS or time.time() >= prazo:
                break
            tipo, resultado = corre_servico(s)
            if tipo == "ok":
                return resultado
            if tipo == "pedido":
                recusas += 1
                if recusas >= 2:
                    return {"ok": False, "pedido_invalido": True,
                            "erros": erros}
    if tentativas == 0:
        if esperas:
            retry = max(1, int(min(esperas) - time.time()) + 1)
        else:
            retry = RETRY_AFTER_INDEFINIDO
        return {"ok": False, "indisponivel": True, "retry_after": retry}
    if esperas:
        retry = max(30, int(min(esperas) - time.time()) + 1)
    else:
        retry = 60
    return {"ok": False, "erros": erros, "retry_after": retry}


# ---------------------------------------------------------------------------
# Servidor HTTP (threads) e comandos.
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        prazo_abs = time.time() + PRAZO_PEDIDO  # o prazo nasce à entrada
        if self.path != "/chat":
            return self._resp(404, {"ok": False, "erro": "rota desconhecida"})
        quem = quem_chama(self.headers.get("X-Credencial", ""))
        if not quem:
            return self._resp(401, {"ok": False, "erro": "credencial invalida"})
        try:
            corpo = json.loads(self.rfile.read(
                int(self.headers.get("Content-Length", 0))))
        except Exception:
            return self._resp(400, {"ok": False, "erro": "JSON invalido"})
        if not isinstance(corpo, dict):
            return self._resp(400, {"ok": False, "erro": "JSON invalido"})
        if not corpo.get("prompt"):
            return self._resp(400, {"ok": False, "erro": "falta prompt"})
        for campo in ("prompt", "servico", "modelo", "sistema"):
            if corpo.get(campo) is not None and \
                    not isinstance(corpo[campo], str):
                return self._resp(400, {
                    "ok": False, "erro": f"{campo} tem de ser texto"})
        r = chamar(quem, corpo["prompt"], corpo.get("servico"),
                   corpo.get("modelo"), corpo.get("sistema"),
                   prazo_abs=prazo_abs)
        if r.get("ok"):
            return self._resp(200, r)
        if r.get("pedido_invalido"):
            return self._resp(400, r)
        if r.get("indisponivel"):
            return self._resp(503, r,
                              {"Retry-After": str(r["retry_after"])})
        return self._resp(502, r,
                          {"Retry-After": str(r.get("retry_after", 60))})

    def _resp(self, cod, obj, extra=None):
        dados = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(cod)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(dados)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(dados)


_REDE_TAILSCALE = ipaddress.ip_network("100.64.0.0/10")


def enderecos_escuta():
    """Enderecos onde o router ouve, lidos de E30_BIND — regras
    iguais às da v2: wildcard e endereços públicos recusados."""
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
                "nunca ouve em todos os enderecos.")
        if not (ip.is_loopback or ip.is_private or ip.is_link_local
                or ip in _REDE_TAILSCALE):
            raise SystemExit(
                f"E30_BIND: {b} nao e loopback nem rede privada — recusado.")
        if b not in ends:
            ends.append(b)
    return ends or ["127.0.0.1"]


class _Servidor(ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def __init__(self, endereco, handler):
        if ipaddress.ip_address(endereco[0]).version == 6:
            self.address_family = socket.AF_INET6
        super().__init__(endereco, handler)


def cmd_estado():
    agora = time.time()
    db = _bd()
    print("== Serviços desativados ==")
    for (chave, valor) in db.execute(
            "SELECT chave, valor FROM meta WHERE chave LIKE 'desativado:%'"):
        print(f"- {chave.split(':', 1)[1]}: {valor}")
    print("== Baldes em quarentena ==")
    algum = False
    for row in db.execute(
            "SELECT servico, modelo, quarentena_ate, motivo FROM baldes "
            "WHERE quarentena_ate > ?", (agora,)):
        algum = True
        ate = "sem prazo (manual)" if row[2] == INF else \
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row[2]))
        print(f"- {row[0]}/{row[1]} até {ate}: {row[3]}")
    if not algum:
        print("- (nenhum)")
    print("== Chaves em quarentena ==")
    algum = False
    for row in db.execute(
            "SELECT servico, ficheiro, quarentena_ate, motivo FROM chaves "
            "WHERE quarentena_ate > ?", (agora,)):
        algum = True
        ate = "sem prazo (manual)" if row[2] == INF else \
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row[2]))
        print(f"- {row[0]}/{row[1]} até {ate}: {row[3]}")
    if not algum:
        print("- (nenhuma)")
    print("== Chamadas hoje ==")
    dia = time.strftime("%Y-%m-%d", time.gmtime())
    for row in db.execute(
            "SELECT servico, chamadas FROM contadores WHERE dia=? "
            "ORDER BY servico", (dia,)):
        print(f"- {row[0]}: {row[1]}")


def cmd_reativar(servico, ficheiro=None):
    db = _bd()
    with _lock, db:
        db.execute("DELETE FROM meta WHERE chave=?",
                   (f"desativado:{servico}",))
        db.execute("DELETE FROM meta WHERE chave LIKE ?",
                   (f"strikes429:{servico}:%",))
        db.execute("DELETE FROM baldes WHERE servico=?", (servico,))
        if ficheiro:
            alvo = None
            for f in ficheiros_chave(PADROES_CHAVE.get(servico, "")):
                if f.name == ficheiro:
                    alvo = hashlib.sha256(f.read_bytes()).hexdigest()
            if alvo:
                db.execute("DELETE FROM chaves WHERE fp=?", (alvo,))
            else:
                print(f"ficheiro {ficheiro} não encontrado nas pastas "
                      f"de chaves de {servico}")
                return
        else:
            db.execute("DELETE FROM chaves WHERE servico=?", (servico,))
    print(f"{servico} reativado"
          + (f" (chave {ficheiro})" if ficheiro else ""))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "servir":
        porta = 8790
        if "--porta" in sys.argv:
            porta = int(sys.argv[sys.argv.index("--porta") + 1])
        ends = enderecos_escuta()
        print(f"router empresa30 v3 na porta {porta} (modo {MODO}) "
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
        print(json.dumps(chamar(quem, prompt, servico),
                         ensure_ascii=False, indent=1))
        descarregar_registos()
    elif len(sys.argv) >= 2 and sys.argv[1] == "estado":
        cmd_estado()
    elif len(sys.argv) >= 3 and sys.argv[1] == "reativar":
        cmd_reativar(sys.argv[2],
                     sys.argv[3] if len(sys.argv) > 3 else None)
    else:
        sys.exit("uso: router-v3.py servir [--porta N] | testar <quem> "
                 "[prompt] [servico] | estado | reativar <servico> "
                 "[ficheiro]")
