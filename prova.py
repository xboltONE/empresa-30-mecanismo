#!/usr/bin/env python3
"""Prova da Empresa 3.0 — gerada por codigo, so com factos da base.

Le a fila (e30_trabalhos), o stock (e30_stock), o registo do router
(e30_chamadas) e as recuperacoes (e30_recuperacoes) e imprime um
resumo: entregas, recuperacoes, chamadas por conta e por servico e
o maior intervalo sem progresso. Nenhum texto e escrito por agentes.

Uso: prova.py [dias]   (defeito 7)
"""
import json, subprocess, sys

HELPER = "/home/hatch/workspace/custom-connectors/custom.supabase/bin/supabase_api.py"
REF = "octpzhxlfusxolwuviwq"
DIAS = int(sys.argv[1]) if len(sys.argv) > 1 else 7


def sql(q):
    r = subprocess.run(["python3", HELPER, "sql", REF],
                       input=q, capture_output=True, text=True, timeout=120)
    return json.loads(r.stdout) if r.stdout.strip() else []


def main():
    print(f"# Prova da Empresa 3.0 — últimos {DIAS} dias (gerada por código)\n")

    ent = sql(f"""select estado, count(*) as n from e30_trabalhos
                  where criado_em > now() - interval '{DIAS} days'
                  group by estado order by estado;""")
    print("## Trabalhos por estado")
    for e in ent:
        print(f"- {e['estado']}: {e['n']}")
    if not ent:
        print("- (sem trabalhos no período)")

    pub = sql(f"""select id, projeto, descricao, concluido_em from e30_trabalhos
                  where estado in ('publicado','concluido')
                    and concluido_em > now() - interval '{DIAS} days'
                  order by concluido_em;""")
    print(f"\n## Entregas concluídas/publicadas: {len(pub)}")
    for p in pub:
        print(f"- #{p['id']} [{p['projeto']}] {p['descricao'][:90]} — {p['concluido_em']}")

    rec = sql(f"""select count(*) as n from e30_recuperacoes
                  where criado_em > now() - interval '{DIAS} days';""")
    print(f"\n## Recuperações de trabalhos expirados: {rec[0]['n'] if rec else 0}")
    for r in sql(f"""select trabalho_id, dono_anterior, servico_anterior, servico_novo, criado_em
                     from e30_recuperacoes
                     where criado_em > now() - interval '{DIAS} days' order by criado_em;"""):
        print(f"- trabalho {r['trabalho_id']}: era de {r['dono_anterior']} "
              f"({r['servico_anterior']}) → relançado com {r['servico_novo']} em {r['criado_em']}")

    print("\n## Chamadas ao router por conta e serviço")
    for c in sql(f"""select quem, servico, ok, count(*) as n from e30_chamadas
                     where criado_em > now() - interval '{DIAS} days'
                     group by quem, servico, ok order by quem, servico, ok;"""):
        print(f"- {c['quem']} / {c['servico']}: {'ok' if c['ok'] else 'falha'} × {c['n']}")

    gap = sql(f"""with t as (
                    select concluido_em,
                           lag(concluido_em) over (order by concluido_em) as ant
                    from e30_trabalhos where concluido_em is not null)
                  select coalesce(max(extract(epoch from (concluido_em - ant))/3600), 0)::numeric(10,2) as horas
                  from t where ant is not null;""")
    print(f"\n## Maior intervalo entre entregas: {gap[0]['horas'] if gap else 0} horas")

    st = sql("select estado, count(*) as n from e30_stock group by estado order by estado;")
    print("\n## Stock de tarefas mínimas")
    for s in st:
        print(f"- {s['estado']}: {s['n']}")
    if not st:
        print("- (stock vazio)")


if __name__ == "__main__":
    main()
