# Instalar o mecanismo da Empresa 3.0 na VM — passo único

Estado em 2026-12-24: o mecanismo está construído e provado nesta máquina
contra a base real (fila, router, temporizador, recuperação e prova).
Na VM `amigo-vm` já correm o agente executor v2 e a chave Groq — provado
hoje por inventário pedido pela `fila_mensagens` (resposta em ~18 s).
Falta só copiar o mecanismo para lá; o SSH direto a partir daqui não
chega à VM (foi assim também nas instalações anteriores), por isso a
instalação é a entrada única do costume pelo terminal da consola AWS
(EC2 Instance Connect), com o Diego ou com o Amigo em sessão de browser.

## Passos

1. Obter o pacote na VM a partir do repositório público
   `https://github.com/xboltONE/empresa-30-mecanismo` (a VM não precisa
   de autenticação GitHub):
   `git clone https://github.com/xboltONE/empresa-30-mecanismo.git`
   e entrar na pasta clonada. O repositório só contém código — sem
   credenciais nem chaves. As credenciais do router são geradas
   localmente na VM pela primeira execução do `instalar.sh` (valores
   aleatórios fortes, ficheiro com permissões 600, hashes registados na
   base em `e30_private.tokens`; se já existirem credenciais na VM, o
   script não as substitui).
2. `bash instalar.sh` — o script:
   - copia os ficheiros e põe permissões 600 nas credenciais;
   - **lista os ficheiros de chave que já existem na VM** (`groq*.key`,
     `gemini*.key`, `mistral*.key`, `cohere*.key`, `openrouter*.key`,
     `vaaya*.key`) — o router usa os que lá estiverem, sem pedir chaves
     novas; só se configura o que faltar;
   - instala e liga os serviços systemd (router sempre ligado;
     temporizador de 3 em 3 minutos);
   - faz uma chamada real de teste através do router e a primeira
     varredura do temporizador.
3. Confirmar no relatório do script: chamada de teste com resposta e
   varredura sem erro. A prova semanal gera-se com `prova.py` a partir
   da base, em qualquer máquina com acesso de gestão.

## O que o router espera encontrar na VM

- Chaves Groq: `groq.key` (confirmada hoje pelo inventário do agente).
- Chaves Gemini: ficheiros `gemini*.key` que o Diego diz já lá estarem
  de trabalho anterior — o script de instalação lista-os; a partir daqui
  não foi possível confirmar os nomes (o agente executor só responde a
  `inventario` e `analise:`, não lista ficheiros, e não há SSH direto).
  Se faltarem, o router trabalha com as que houver e faz fallback entre
  serviços; a colocação de chaves novas é feita pelo Diego no terminal,
  como das outras vezes.
