"""Regras e gravação do registro SGD."""

from __future__ import annotations

from typing import Any
import uuid

from fastapi import HTTPException

from jdrel.config import utc_now
from jdrel.database import db, write_audit
from jdrel.services.gemini import extract_json
from jdrel.services.modules import canonical_module

LENGTH_INSTRUCTIONS = {
    "normal": (
        "Tamanho: resposta de 1 a 2 parágrafos curtos, com o necessário "
        "para o cliente entender o que aconteceu e o que fazer, se houver "
        "algo pendente."
    ),
    "short": (
        "Tamanho: a resposta mais curta possível (2 a 4 frases), sem perder "
        "a causa encontrada, o que foi feito e como ficou."
    ),
    "didactic": (
        "Tamanho: resposta mais explicativa, para o cliente conseguir "
        "repetir sozinho. Depois do texto, liste o caminho em passos "
        "numerados (1., 2., 3.) com os nomes exatos de menus e botões, "
        "sem repetir o que já foi dito."
    ),
}


# Problema principal → módulo, quando o nome do assunto não deixa claro.
# (Na Central, o Agente de Comunicação fica em Utilitários; o OnBalance não
# tem módulo próprio, os artigos dele ficam em Geral e Importação Padrão, mas
# aqui ele tem módulo e fila próprios: SUtecnicaOnb.)
MODULE_HINTS = (
    "Agente de Comunicação (instalar, atualizar, parado, não inicia) → Utilitários; "
    "OnBalance (integração com a Domínio, importação de notas ou contas pelo "
    "OnBalance) → OnBalance, mesmo que o artigo da Central seja de outro módulo"
)

# O módulo decide a fila na Base de Procedimentos: tem que ser o do motivo do
# contato, não o do último assunto da conversa (caso real: Agente de
# Comunicação parado, resolvido, e depois uma dúvida de Folha → foi para Folha).
_MAIN_PROBLEM = """  Escolha pelo PROBLEMA PRINCIPAL: o motivo do contato, normalmente o
  primeiro problema que o cliente relatou. Assuntos que surgiram depois,
  com o principal já resolvido, NÃO mudam o módulo (eles podem aparecer
  no 'registro')."""


def _module_rule(modules: list[str] | None) -> str:
    if not modules:
        return f"""- 'modulo': nome curto do sistema/módulo tratado (ex.: Onvio, Folha,
  Escrita Fiscal, Contábil, Backup em Nuvem). Use 'Geral' só se não for
  possível identificar.
{_MAIN_PROBLEM}
  Referência: {MODULE_HINTS}."""
    return f"""- 'modulo': o sistema/módulo do problema principal. Escolha UM destes
  nomes, escrito exatamente assim: {", ".join(modules)}.
  A Base de Procedimentos usa esse nome para filtrar e para pôr o
  atendimento na fila certa. Se nenhum servir, use um nome curto e claro.
  Use 'Geral' só se não for possível identificar.
{_MAIN_PROBLEM}
  Referência: {MODULE_HINTS}."""


def sgd_instructions(length_instruction: str, modules: list[str] | None = None) -> str:
    """Regras do registro SGD (usadas na geração e na análise combinada)."""
    return f"""
Gere um registro para o SGD em português brasileiro.

Retorne SOMENTE JSON com as chaves 'modulo', 'assunto', 'duvida' e 'registro':

{_module_rule(modules)}
- 'assunto': "<Módulo> - <dúvida resumida>", em uma linha de até 120
  caracteres, no estilo de título (ex.: "Onvio - Como preencher a
  planilha padrão de cadastro de usuários de cliente?"). Resuma o
  problema principal (o mesmo do 'modulo').
- 'duvida': a dúvida do cliente escrita em primeira pessoa, como o próprio
  cliente falaria, em 1 ou 2 frases (ex.: "Preciso de ajuda para preencher
  a planilha padrão de cadastro de usuários de cliente."). Sem nomes ou
  dados pessoais.
- 'registro': a RESPOSTA DO TÉCNICO AO CLIENTE. O cliente lê esse texto no
  SGD: escreva como o próprio técnico respondendo ao cliente depois do
  atendimento, em PRIMEIRA PESSOA, falando diretamente com ele ("você").

COMO ESCREVER O 'registro' (texto simples, sem markdown e sem títulos):

Escreva uma resposta curta, cordial e clara, em parágrafos, como um técnico
atencioso responde ao cliente que acabou de atender. Siga esta ordem:
1) retome em poucas palavras o que o cliente trouxe, já falando com ele
   (ex.: "Conforme conversamos, o backup em nuvem não estava rodando e o
   agente mostrava um aviso vermelho."). Varie a abertura; um "Olá!" curto
   no início é opcional. Não use "Prezado(a) cliente" nem saudações longas;
2) explique o que foi encontrado, em linguagem que o cliente entende (a
   causa, a mensagem de erro, a configuração que estava diferente),
   quando isso aparecer nas evidências;
3) conte o que foi feito. Use "fiz/verifiquei/ajustei" para o que o
   técnico fez e "fizemos/acessamos/alteramos juntos" ou "você fez" para
   o que o cliente executou com a orientação do técnico. Cite os nomes
   exatos de telas, guias, menus e botões, porque o cliente vai querer
   achar o mesmo caminho depois;
4) como ficou:
   * se o cliente confirmou que funcionou, diga isso de forma simples
     (ex.: "Depois do ajuste, você testou o envio e ele voltou a funcionar.");
   * se não houve confirmação, diga com honestidade e deixe claro o que
     ele precisa conferir (ex.: "Como o backup ainda estava rodando quando
     encerramos, peço que confira o resultado na guia Histórico.");
5) se ficou algo para o cliente fazer, explique o passo de forma direta,
   como uma orientação ("Para concluir, acesse a guia Agenda e ...");
6) feche com UMA frase curta e natural colocando-se à disposição, e varie
   (ex.: "Se o aviso aparecer de novo, é só nos chamar."). Evite fechos
   prontos e formais como "Permanecemos à disposição para quaisquer
   esclarecimentos".

Se um artigo da Central foi usado, depois do texto coloque, em linhas
separadas, "Passo a passo na Central de Soluções: <url>" para cada artigo
(no máximo 2). Sem artigo usado, não coloque a linha.

TOM E ESTILO:
- Primeira pessoa do técnico, falando com o cliente ("você"). Nunca fale
  do cliente em 3ª pessoa ("o cliente relatou", "cliente solicitou").
- Português profissional, cordial e humano, sem formalidade exagerada e
  sem gírias. Frases de tamanho variado, claras para quem não é técnico.
- Não comece todas as frases com o mesmo verbo (evite "Orientei...
  Expliquei... Detalhei..." em sequência). Conte o que aconteceu.
- NÃO use: "Procedimentos realizados", "Resultado não confirmado durante o
  atendimento", "foi realizado", "foi efetuado", "o técnico", "o analista",
  "o cliente", "Prezado", "Diante do exposto", "Sendo assim", "Vale
  ressaltar", nem listas numeradas (exceto no modo mais didático, se
  pedido abaixo).

EXEMPLO DE ESTILO (não copie o conteúdo, só o jeito de escrever):
"Olá! Conforme conversamos, o Agente de Comunicação tinha parado e os
arquivos não estavam sendo enviados. Ao acessar o servidor, vi que o
serviço estava parado desde a última atualização do Windows. Reiniciei o
agente em Utilitários > Agente de Comunicação e deixei a inicialização
como automática, para que ele volte sozinho se o computador reiniciar.
Depois você reenviou um arquivo de teste e o envio saiu normalmente.
Se voltar a acontecer, é só nos chamar.
Passo a passo na Central de Soluções: https://..."

REGRAS OBRIGATÓRIAS (fidelidade aos fatos):
- Só conte como feito o que a transcrição, a tela ou as notas do técnico
  confirmam. Não invente ações, configurações alteradas, testes, causas
  ou mensagens de erro.
- Não diga que resolveu sem evidência explícita de que o cliente confirmou
  ou de que o resultado apareceu na tela.
- O que foi só recomendado e ainda não foi feito aparece como orientação
  ao cliente, nunca como algo já feito.
- Explicar ou mostrar algo ao cliente conta como ação ("mostrei onde
  fica...", "expliquei que...").
- Não prometa prazos, retornos, visitas ou soluções que não apareçam nas
  evidências.
- Não inclua artigos inexistentes nem crie links.
- Artigos locais importados são referências, não prova de que foram seguidos.
- BASE DE PROCEDIMENTOS: os artigos da Central fornecidos (informados pelo
  técnico, ARTIGOS OFICIAIS DA CENTRAL CORRESPONDENTES ou artigos de origem
  "Central de Soluções") trazem o procedimento oficial da dúvida. Use o que
  corresponder ao atendimento como apoio:
  * use os nomes exatos de menus, botões e campos do artigo (ex.:
    "Controle > Permissões > Usuários"), mas SOMENTE nas ações que a
    transcrição, a tela ou as notas confirmam que foram feitas;
  * passos do artigo que não foram feitos entram como orientação ao
    cliente;
  * se o atendimento não tiver relação real com o artigo, ignore-o e não
    o cite.
- Artigos da Central INFORMADOS PELO TÉCNICO foram usados no atendimento:
  cite-os na linha "Passo a passo na Central de Soluções".
- Não reproduza conversa informal nem falas literais.
- Não exponha dados pessoais (nomes, CPF, telefone, e-mail, senhas), nem
  mesmo o nome do cliente na saudação.
- {length_instruction}

"""


def save_generated_sgd(
    attendance_id: str,
    user: dict[str, str],
    generated: Any,
    version_label: str,
    audit_detail: str,
) -> dict[str, str]:
    """Grava o SGD gerado (texto, módulo, assunto, dúvida e versão)."""
    data = extract_json(generated) if isinstance(generated, str) else generated
    data = data if isinstance(data, dict) else {}

    if isinstance(data.get("registro"), list):
        # Às vezes o modelo devolve o registro como lista de linhas.
        data["registro"] = "\n".join(str(line) for line in data["registro"])

    # Texto puro (sem JSON) vem em resposta_textual. Um JSON sem "registro"
    # é erro: antes o JSON inteiro era gravado como se fosse o registro.
    register = str(
        data.get("registro")
        or data.get("resposta_textual")
        or ""
    ).strip()
    module = str(data.get("modulo") or "").strip()[:60] or "Geral"
    subject = str(data.get("assunto") or "").strip()[:200]
    question = str(data.get("duvida") or "").strip()[:2000]

    if not register:
        raise HTTPException(
            status_code=502,
            detail="O Gemini não devolveu o texto do registro SGD.",
        )

    with db() as conn:
        module = canonical_module(conn, module) or "Geral"
        conn.execute(
            """
            UPDATE attendances
            SET sgd_text = ?, sgd_module = ?, sgd_subject = ?, sgd_question = ?
            WHERE id = ?
            """,
            (register, module, subject, question, attendance_id),
        )
        conn.execute(
            """
            INSERT INTO sgd_versions(
                id, attendance_id, user_id, content, label, created_at
            )
            VALUES(?,?,?,?,?,?)
            """,
            (
                str(uuid.uuid4()),
                attendance_id,
                user["id"],
                register,
                version_label,
                utc_now(),
            ),
        )

    write_audit(user["id"], "sgd_generated", attendance_id, audit_detail)

    return {
        "registro": register,
        "modulo": module,
        "assunto": subject,
        "duvida": question,
    }
