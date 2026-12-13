"""Regras e gravação do registro SGD."""

from __future__ import annotations

from typing import Any
import uuid

from fastapi import HTTPException

from jdrel.config import utc_now
from jdrel.database import db, write_audit
from jdrel.services.gemini import extract_json

LENGTH_INSTRUCTIONS = {
    "normal": (
        "Use tamanho moderado, objetivo e suficiente "
        "para o histórico técnico."
    ),
    "short": (
        "Produza a versão mais curta possível sem remover "
        "fatos técnicos essenciais."
    ),
    "didactic": (
        "Produza uma versão mais explicativa, com passos "
        "claros, mas sem redundância."
    ),
}


def sgd_instructions(length_instruction: str) -> str:
    """Regras do registro SGD (usadas na geração e na análise combinada)."""
    return f"""
Gere um registro para o SGD em português brasileiro,
linguagem técnica, profissional e objetiva.

Retorne SOMENTE JSON com as chaves 'modulo', 'assunto', 'duvida' e 'registro':

- 'modulo': nome curto do sistema/módulo tratado (ex.: Onvio, Folha,
  Escrita Fiscal, Contábil). Use 'Geral' se não for possível identificar.
- 'assunto': "<Módulo> - <dúvida resumida>", em uma linha de até 120
  caracteres, no estilo de título (ex.: "Onvio - Como preencher a
  planilha padrão de cadastro de usuários de cliente?").
- 'duvida': interpretação da dúvida do cliente, escrita em primeira pessoa
  como se fosse o cliente, em 1 ou 2 frases objetivas, pronta para colar
  no SGD (ex.: "Preciso de auxílio para saber como preencher a planilha
  padrão de cadastro de usuários de cliente."). Sem nomes ou dados pessoais.
- 'registro': o registro do procedimento, escrito em PRIMEIRA PESSOA,
  como se o próprio técnico tivesse escrito no SGD, no formato abaixo.

FORMATO DO 'registro' (texto simples, sem markdown e sem títulos de seção):

<1 frase curta com o que o cliente relatou ou solicitou, em 3ª pessoa
 (ex.: "Cliente relatou que o envio de arquivos parou.")>
Procedimentos realizados:
1. <passo feito pelo técnico, com verbo no passado em 1ª pessoa:
   Acessei, Verifiquei, Identifiquei, Reiniciei, Configurei, Orientei...>
2. <próximo passo>
N. <último passo NUMERADO, com o resultado confirmado (ex.: "3. Confirmei
   com o cliente que o envio voltou a funcionar.")>
Se o resultado não foi confirmado, não crie esse passo: escreva, sem
número, a linha "Resultado não confirmado durante o atendimento."

Orientação: <somente se houver orientação ao cliente ou passos ainda
 não executados; omita a linha se não houver>

Referência: <url>  (uma linha por artigo usado, no máximo 2)

REGRAS OBRIGATÓRIAS:
- Cada passo numerado é algo que o técnico realmente fez, confirmado
  pela transcrição, pela tela ou pelas notas. Não invente ações,
  configurações alteradas ou testes realizados.
- Escreva com naturalidade, como um técnico experiente descreve o próprio
  atendimento: frases curtas e diretas, sem repetir o relato do cliente
  e sem expressões como "o técnico" ou "foi realizado".
- Explicar ou mostrar algo ao cliente é um passo ("Orientei o cliente a...").
- Não declare resolvido sem evidência explícita na transcrição,
  na tela ou nas notas do técnico.
- Recomendações ainda não executadas vão na linha "Orientação", nunca
  como passo numerado.
- Não inclua artigos inexistentes nem crie links.
- Artigos locais importados são referências, não prova de que foram seguidos.
- BASE DE PROCEDIMENTOS: os artigos da Central fornecidos (informados pelo
  técnico, ARTIGOS OFICIAIS DA CENTRAL CORRESPONDENTES ou artigos de origem
  "Central de Soluções") trazem o procedimento oficial da dúvida. Use o que
  corresponder ao atendimento como apoio:
  * nos passos numerados, use os nomes exatos de menus, botões e campos do
    artigo (ex.: "Controle > Permissões > Usuários"), mas SOMENTE para os
    passos que a transcrição, a tela ou as notas confirmam que foram feitos;
  * passos do artigo que não foram feitos no atendimento vão na linha
    "Orientação", como orientação ao cliente;
  * se o atendimento não tiver relação real com o artigo, ignore-o e não
    o cite.
- Artigos da Central INFORMADOS PELO TÉCNICO foram usados no atendimento.
- Termine com uma linha "Referência: <url>" para cada artigo informado
  pelo técnico e para o artigo da Central efetivamente usado como apoio
  (no máximo 2 referências). Sem artigo usado, omita a linha.
- Não repita conversa informal.
- Não exponha dados pessoais desnecessários.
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
