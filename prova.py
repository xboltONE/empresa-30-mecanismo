#!/usr/bin/env python3
"""Prova da Empresa 3.0 — gerada por codigo, so com factos da base.

Le a fila (e30_trabalhos), o stock (e30_stock), o registo do router
(e30_chamadas) e as recuperacoes (e30_recuperacoes) e imprime um
resumo: entregas, recuperacoes, chamadas por conta e por servico e
o maior intervalo sem progresso. Nenhum texto e escrito por agentes.

Uso: prova.py [dias]   (defeito 7)

Termina com codigo 1 se alguma consulta falhar.
"""
import json, subprocess, sys

HELPER = "/home/hatch/workspace/custom-connectors/custom.supabase/bin/supabase_api.py"
REF = "octpzhxlfusxolwuviwq"
USO = "Uso: prova.py [dias]   (inteiro positivo, defeito 7)"

falhas = []


def ler_dias():
    if len(sys.argv) <= 1:
        return 7
    try:
        dias = int(sys.argv[1])
    except ValueError:
        sys.exit(USO)
    if dias <= 0:
        sys.exit(USO)
    return dias


def txt(valor, limite=None):
    """Texto numa so linha; nulo aparece como '?'."""
    if valor is None:
        return "?"
    s = " ".join(str(valor).split())
    return s[:limite] if limite else s


def falha(motivo):
    motivo = txt(motivo, 200)
    falhas.append(motivo)
    print(f"- (consulta falhou: {motivo})")


def sql(q, colunas):
    """Devolve (linhas, None) ou (None, motivo da falha)."""
    try:
        r = subprocess.run(["python3", HELPER, "sql", REF],
                           input=q, capture_output=True, text=True,
                           encoding="utf-8", timeout=120)
    except subprocess.TimeoutExpired:
        return None, "o helper excedeu 120 s"
    except (OSError, UnicodeError) as e:
        return None, f"erro ao correr o helper: {e}"

    saida = r.stdout.strip()
    if r.returncode != 0:
        detalhe = r.stderr.strip() or saida or "sem mensagem"
        return None, f"helper terminou com código {r.returncode}: {detalhe}"
    if not saida:
        return None, f"helper não devolveu nada {r.stderr.strip()}"
    try:
        dados = json.loads(saida)
    except ValueError:
        return None, f"resposta não é JSON: {saida}"
    if not isinstance(dados, list) or not all(
            isinstance(linha, dict) and colunas <= linha.keys() for linha in dados):
        return None, f"formato inesperado: {saida}"
    return dados, None


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    dias = ler_dias()

    print(f"# Prova da Empresa 3.0 — últimos {dias} dias (gerada por código)\n")

    ent, erro = sql(f"""select estado, count(*) as n from e30_trabalhos
                        where criado_em > now() - interval '{dias} days'
                        group by estado order by estado;""",
                    {"estado", "n"})
    print("## Trabalhos por estado")
    if erro:
        falha(erro)
    elif not ent:
        print("- (sem trabalhos no período)")
    else:
        for e in ent:
            print(f"- {txt(e['estado'])}: {txt(e['n'])}")

    pub, erro = sql(f"""select id, projeto, descricao, concluido_em from e30_trabalhos
                        where estado in ('publicado','concluido')
                          and concluido_em > now() - interval '{dias} days'
                        order by concluido_em;""",
                    {"id", "projeto", "descricao", "concluido_em"})
    print(f"\n## Entregas concluídas/publicadas: {'?' if erro else len(pub)}")
    if erro:
        falha(erro)
    else:
        for p in pub:
            print(f"- #{txt(p['id'])} [{txt(p['projeto'])}] "
                  f"{txt(p['descricao'], 90)} — {txt(p['concluido_em'])}")

    rec, erro_total = sql(f"""select count(*) as n from e30_recuperacoes
                              where criado_em > now() - interval '{dias} days';""",
                          {"n"})
    if not erro_total and len(rec) != 1:
        erro_total = "a contagem não devolveu exatamente uma linha"
    print(f"\n## Recuperações de trabalhos expirados: "
          f"{'?' if erro_total else txt(rec[0]['n'])}")
    if erro_total:
        falha(erro_total)
    linhas, erro = sql(f"""select trabalho_id, dono_anterior, servico_anterior, servico_novo, criado_em
                           from e30_recuperacoes
                           where criado_em > now() - interval '{dias} days' order by criado_em;""",
                       {"trabalho_id", "dono_anterior", "servico_anterior",
                        "servico_novo", "criado_em"})
    if erro:
        falha(erro)
    else:
        for r in linhas:
            print(f"- trabalho {txt(r['trabalho_id'])}: era de {txt(r['dono_anterior'])} "
                  f"({txt(r['servico_anterior'])}) → relançado com {txt(r['servico_novo'])} "
                  f"em {txt(r['criado_em'])}")

    print("\n## Chamadas ao router por conta e serviço")
    chamadas, erro = sql(f"""select quem, servico, ok, count(*) as n from e30_chamadas
                             where criado_em > now() - interval '{dias} days'
                             group by quem, servico, ok order by quem, servico, ok;""",
                         {"quem", "servico", "ok", "n"})
    if erro:
        falha(erro)
    else:
        for c in chamadas:
            if c["ok"] is None:
                resultado = "sem resultado"
            else:
                resultado = "ok" if c["ok"] else "falha"
            print(f"- {txt(c['quem'])} / {txt(c['servico'])}: {resultado} × {txt(c['n'])}")

    gap, erro = sql(f"""with t as (
                          select concluido_em,
                                 lag(concluido_em) over (order by concluido_em) as ant
                          from e30_trabalhos
                          where estado in ('publicado','concluido')
                            and concluido_em > now() - interval '{dias} days')
                        select max(extract(epoch from (concluido_em - ant))/3600)::numeric(10,2) as horas
                        from t where ant is not null;""",
                    {"horas"})
    if not erro and len(gap) != 1:
        erro = "o intervalo não devolveu exatamente uma linha"
    if erro:
        print("\n## Maior intervalo entre entregas: ?")
        falha(erro)
    elif gap[0]["horas"] is None:
        print("\n## Maior intervalo entre entregas: sem dados (menos de 2 entregas no período)")
    else:
        print(f"\n## Maior intervalo entre entregas: {gap[0]['horas']} horas")

    st, erro = sql("select estado, count(*) as n from e30_stock group by estado order by estado;",
                   {"estado", "n"})
    print("\n## Stock de tarefas mínimas")
    if erro:
        falha(erro)
    elif not st:
        print("- (stock vazio)")
    else:
        for s in st:
            print(f"- {txt(s['estado'])}: {txt(s['n'])}")

    if falhas:
        print(f"\nATENÇÃO: relatório incompleto, {len(falhas)} consulta(s) falharam.")
        sys.exit(1)


if __name__ == "__main__":
    main()
