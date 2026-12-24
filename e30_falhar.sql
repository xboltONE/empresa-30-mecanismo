-- e30_falhar — definição em vigor na base (projeto empresa-diego).
-- Correção de 2026-12-24: ao falhar, a função roda o serviço sugerido
-- (mesma rotação de e30_recuperar_expirados), para a nova tentativa não
-- repetir o serviço/modelo que acabou de falhar ou recusar. Antes desta
-- correção, a rotação só acontecia na recuperação de reservas expiradas.
-- O resto da função é igual à versão original da Etapa 3.
-- Este ficheiro é o registo da definição; a função vive na base e é
-- aplicada por SQL de gestão (Management API).

CREATE OR REPLACE FUNCTION public.e30_falhar(p_token text, p_quem text, p_id bigint, p_motivo text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'e30_private', 'public'
AS $function$
declare v_tent int;
begin
  if e30_private.valida(p_token, p_quem) is null then return jsonb_build_object('erro','credencial invalida'); end if;
  select tentativas into v_tent from public.e30_trabalhos where id = p_id;
  update public.e30_trabalhos
     set estado = case when v_tent >= 3 then 'estacionado' else 'pendente' end,
         dono = null, reserva_ate = null, atualizado_em = now(),
         servico = case servico
                     when 'groq' then 'vaaya' when 'vaaya' then 'gemini'
                     when 'gemini' then 'openrouter' when 'openrouter' then 'mistral'
                     when 'mistral' then 'groq' else 'vaaya' end,
         resultado = left(coalesce(resultado,'') || ' [falha: ' || coalesce(p_motivo,'') || ']', 8000)
   where id = p_id and estado='em_execucao' and dono = p_quem;
  if not found then return jsonb_build_object('erro','trabalho nao e teu ou nao esta em execucao'); end if;
  return jsonb_build_object('ok', true, 'estacionado', v_tent >= 3);
end $function$;
