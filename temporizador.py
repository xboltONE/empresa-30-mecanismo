#!/usr/bin/env python3
"""Temporizador da Empresa 3.0.

Quem acorda o trabalho e o relogio do sistema (systemd timer), nao um
agente. Cada varredura:
1. Recupera trabalhos cuja reserva expirou sem sinal de vida
   (regista em e30_recuperacoes e troca o servico sugerido).
2. Pega no proximo trabalho pendente (prioridade, depois antiguidade).
   Se a fila estiver vazia, puxa uma tarefa minima do stock.
3. Executa-o atraves do router central de chaves.
4. Conclui com resultado (ou marca falha; a 3.a falha estaciona).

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
    if job.get("criterio"):
        corpo["sistema"] = ("Critério de aceitação do trabalho: " + job["criterio"] +
                            ". Responde de forma concreta e curta, em português.")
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
        res = rpc("e30_concluir", {
            "p_token": tok, "p_quem": EU, "p_id": job["id"],
            "p_resultado": (f"[{r['servico']}/{r['modelo']}] " + r["texto"])[:8000],
            "p_publicado": job.get("tipo") == "entrega"})
        print("conclusao:", json.dumps(res, ensure_ascii=False), flush=True)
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
