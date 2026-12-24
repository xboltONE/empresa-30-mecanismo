#!/bin/bash
# Instalacao do mecanismo da Empresa 3.0 na VM (amigo-vm).
# Pacote publico: este script NAO contem credenciais nem chaves.
# Correr a partir da pasta do pacote ja obtida na VM (por exemplo,
# a pasta clonada do repositorio publico empresa-30-mecanismo):
#   bash instalar.sh
#
# O que faz:
# - copia o codigo e as unidades systemd para ~/empresa-agentes/empresa30;
# - aproveita os ficheiros de chave que ja existirem em ~/empresa-agentes
#   (groq*.key, gemini*.key, ...) — nao pede chaves novas;
# - credenciais do router: se ainda nao existirem na VM, gera-as
#   localmente (valores aleatorios fortes), guarda-as com permissoes 600
#   e regista os hashes na base (e30_private.tokens). Se ja existirem,
#   nao as substitui.
set -e
DEST="$HOME/empresa-agentes/empresa30"
mkdir -p "$DEST"
cp router.py temporizador.py prova.py \
   empresa30-router.service empresa30-temporizador.service \
   empresa30-temporizador.timer "$DEST"/

# --- chave anonima do Supabase (so ela da acesso as funcoes RPC) ---
if cp "$HOME/workspace/empresa/vm-fila/.anon-key" "$DEST/anon.key" 2>/dev/null \
   || cp "$HOME/empresa-agentes/fila-anon" "$DEST/anon.key" 2>/dev/null; then
  chmod 600 "$DEST/anon.key"
else
  echo "ERRO: nao encontrei a chave anonima do Supabase" \
       "(.anon-key nem fila-anon). Sem ela o router e o temporizador" \
       "nao conseguem falar com a base. Instalacao interrompida."
  exit 1
fi

echo "== Ficheiros de chave encontrados em ~/empresa-agentes =="
ls "$HOME"/empresa-agentes/*.key 2>/dev/null | xargs -n1 basename || echo "(nenhum)"

# --- credenciais do router (uma por conta: amigo, parceiro, colega,
#     router, temporizador). Geradas na VM quando faltam; nunca
#     substituidas quando ja existem. ---
REGISTO="existentes"
if [ -f "$DEST/.credenciais" ]; then
  echo "== Credenciais ja existem em $DEST/.credenciais — nao foram substituidas. =="
else
  echo "== A gerar credenciais novas na VM =="
  E30_DEST="$DEST" python3 - <<'PYEOF'
import hashlib, json, os, pathlib, secrets

dest = pathlib.Path(os.environ["E30_DEST"])
nomes = ["amigo", "parceiro", "colega", "router", "temporizador"]
cred = {n: secrets.token_hex(32) for n in nomes}

fic = dest / ".credenciais"
fic.write_text("".join(f"{n}={v}\n" for n, v in cred.items()))
os.chmod(fic, 0o600)

hashes = {n: hashlib.sha256(v.encode()).hexdigest() for n, v in cred.items()}
fic_h = dest / "router-credenciais.json"
fic_h.write_text(json.dumps(hashes, indent=1) + "\n")
os.chmod(fic_h, 0o600)

# SQL de registo dos hashes na base (so hashes — nunca os valores).
vals = ", ".join(
    f"('{n}', '{h}', true)" for n, h in hashes.items())
sql = ("insert into e30_private.tokens (nome, hash, ativo) values "
       + vals +
       " on conflict (nome) do update set hash = excluded.hash, ativo = true;")
fic_s = dest / "registar-hashes.sql"
fic_s.write_text(sql + "\n")
os.chmod(fic_s, 0o600)
print("credenciais geradas:", ", ".join(nomes))
PYEOF
  REGISTO="pendente"
  # Registo dos hashes na base (schema privado e30_private.tokens,
  # validacao por sha256 — o mesmo desenho das funcoes RPC e30_*).
  # A VM nao tem acesso directo a esse schema; o registo faz-se pela
  # API de gestao do Supabase, apenas se existir um token de gestao na
  # VM (variavel E30_SUPABASE_MGMT_TOKEN ou ficheiro
  # ~/empresa-agentes/supabase-mgmt.key). Sem token, os hashes ficam em
  # registar-hashes.sql para serem registados a partir da maquina de
  # gestao — o resumo final diz isso sem mostrar valores.
  MGMT="${E30_SUPABASE_MGMT_TOKEN:-}"
  if [ -z "$MGMT" ] && [ -f "$HOME/empresa-agentes/supabase-mgmt.key" ]; then
    MGMT="$(cat "$HOME/empresa-agentes/supabase-mgmt.key")"
  fi
  if [ -n "$MGMT" ]; then
    if E30_SQL="$(cat "$DEST/registar-hashes.sql")" E30_MGMT="$MGMT" python3 - <<'PYEOF'
import json, os, urllib.request
sql = os.environ["E30_SQL"]
req = urllib.request.Request(
    "https://api.supabase.com/v1/projects/octpzhxlfusxolwuviwq/database/query",
    data=json.dumps({"query": sql}).encode(), method="POST",
    headers={"Authorization": "Bearer " + os.environ["E30_MGMT"],
             "Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=60) as r:
    r.read()
print("hashes registados na base (e30_private.tokens)")
PYEOF
    then
      REGISTO="feito"
    else
      echo "AVISO: o registo automatico dos hashes falhou; fica pendente (ver resumo)."
    fi
  fi
fi
chmod 600 "$DEST/.credenciais" 2>/dev/null || true
[ -f "$DEST/router-credenciais.json" ] && chmod 600 "$DEST/router-credenciais.json"

sudo cp "$DEST"/empresa30-router.service "$DEST"/empresa30-temporizador.service \
        "$DEST"/empresa30-temporizador.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now empresa30-router.service
sudo systemctl enable --now empresa30-temporizador.timer
sleep 3
sudo systemctl --no-pager status empresa30-router.service | head -5
echo "== Teste real atraves do router (credencial amigo) =="
cd "$DEST" && E30_MODO=ficheiros python3 router.py testar amigo \
  "Responde numa frase curta: o router da Empresa 3.0 esta a funcionar na VM?"
echo "== Primeira varredura do temporizador =="
python3 temporizador.py varrer || true
echo "== Resumo da instalacao =="
echo "- Codigo e servicos instalados em $DEST (router na porta 8790, temporizador de 3 em 3 min)."
echo "- Chaves das IAs: o router usa os ficheiros *.key encontrados em ~/empresa-agentes (lista acima)."
if [ "$REGISTO" = "feito" ]; then
  echo "- Credenciais: geradas na VM e hashes registados na base."
elif [ "$REGISTO" = "pendente" ]; then
  echo "- Credenciais: geradas na VM (ficheiro .credenciais, permissoes 600)."
  echo "  Hashes ainda NAO registados na base: correr o SQL de $DEST/registar-hashes.sql"
  echo "  a partir da maquina de gestao (so contem hashes). Ate la, as chamadas RPC"
  echo "  do temporizador devolvem 'credencial invalida'."
else
  echo "- Credenciais: ja existiam na VM; nada foi substituido."
fi
echo "INSTALACAO CONCLUIDA"
