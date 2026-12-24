-- e30_validar — validação de credenciais contra a base (projeto empresa-diego).
-- Criada em 2026-12-24, na passagem a produção da Empresa 3.0: o router
-- central (local ou na VM) valida quem chama contra a fonte única
-- e30_private.tokens, em vez de depender de ficheiros locais de hashes.
-- A função é uma casca fina sobre e30_private.valida(p_token), que
-- devolve o nome dono do token (sha256, só tokens ativos) ou null.
-- Devolve {"ok": true, "quem": nome} ou {"erro": "credencial invalida"}.
-- Não regista nada nem tem efeitos laterais: é só validação.
-- Este ficheiro é o registo da definição; a função vive na base e é
-- aplicada por SQL de gestão (Management API).

CREATE OR REPLACE FUNCTION public.e30_validar(p_token text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'e30_private', 'public'
AS $function$
declare v_nome text;
begin
  v_nome := e30_private.valida(p_token);
  if v_nome is null then return jsonb_build_object('erro','credencial invalida'); end if;
  return jsonb_build_object('ok', true, 'quem', v_nome);
end $function$;
