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

1. Copiar a pasta `mecanismo/` para `~/empresa-agentes/empresa30/` na VM
   (ou `git pull` se estiver no repositório) e entrar nela.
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

## Abrir o router à rede privada (para Parceiro e Colega chamarem)

Por omissão o router ouve só em `127.0.0.1` dentro da VM — o
temporizador fala com ele assim, mas nenhuma outra máquina o
alcança. Para o Parceiro e o Colega chamarem o router da VM a
partir das máquinas deles, acrescenta-se o endereço da **rede
privada** da VM aos endereços de escuta:

1. Descobrir o endereço privado da VM: `tailscale ip -4`
   (alternativa: `ip -4 addr show` e usar o endereço da interface
   Tailscale ou da rede local — nunca um endereço público).
2. Escrevê-lo no ficheiro de ambiente do serviço,
   `/home/ubuntu/empresa-agentes/empresa30/router.env`, numa linha:
   `E30_BIND=127.0.0.1,<endereco-privado-da-VM>`
   (o `127.0.0.1` fica sempre, para o temporizador não partir;
   a unidade `empresa30-router.service` lê este ficheiro com
   `EnvironmentFile=`, com precedência sobre o valor por omissão).
3. `sudo systemctl daemon-reload` (só se a unidade mudou) e
   `sudo systemctl restart empresa30-router.service`.
4. Provar: a linha de arranque no journal diz
   `a ouvir em 127.0.0.1, <endereco-privado>` e
   `curl -s -X POST http://<endereco-privado>:8790/chat ...`
   a partir da própria VM responde com credencial válida e
   devolve 401 sem credencial.

Segurança: a abertura é só de rede. Todas as chamadas continuam a
exigir credencial válida contra a base, e o código recusa no
arranque endereços wildcard (`0.0.0.0`, `::`) e endereços
públicos — o router nunca ouve para a internet.

## O que o router espera encontrar na VM

- Chaves Groq: `groq.key` (confirmada hoje pelo inventário do agente).
- Chaves Gemini: ficheiros `gemini*.key` que o Diego diz já lá estarem
  de trabalho anterior — o script de instalação lista-os; a partir daqui
  não foi possível confirmar os nomes (o agente executor só responde a
  `inventario` e `analise:`, não lista ficheiros, e não há SSH direto).
  Se faltarem, o router trabalha com as que houver e faz fallback entre
  serviços; a colocação de chaves novas é feita pelo Diego no terminal,
  como das outras vezes.
