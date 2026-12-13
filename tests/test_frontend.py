"""Frontend (sem navegador): sintaxe dos scripts, ordem de carregamento,
elementos usados pelo JS e arquivos referenciados no index.html."""

import re
from pathlib import Path

import esprima
import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
SCRIPTS = re.findall(r'<script src="/static/(js/[^"]+)"', HTML)
STYLES = re.findall(r'<link rel="stylesheet" href="/static/([^"]+)"', HTML)


def _js(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def _parseable(code: str) -> str:
    # esprima só entende ES2017: troca encadeamento opcional e "??".
    return code.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")


def test_index_referencia_todos_os_arquivos():
    assert SCRIPTS[0] == "js/core.js" and SCRIPTS[-1] == "js/main.js"
    on_disk = {p.relative_to(STATIC).as_posix() for p in (STATIC / "js").glob("*.js")}
    assert set(SCRIPTS) == on_disk, "todo .js da pasta deve estar no index.html (e vice-versa)"
    for path in STYLES:
        assert (STATIC / path).is_file(), path
    assert {p.relative_to(STATIC).as_posix() for p in (STATIC / "css").glob("*.css")} == set(STYLES)


@pytest.mark.parametrize("name", SCRIPTS)
def test_sintaxe(name):
    esprima.parseScript(_parseable(_js(name)))


def _top_level(program):
    names = set()
    for node in program.body:
        if node.type == "FunctionDeclaration":
            names.add(node.id.name)
        elif node.type == "VariableDeclaration":
            names.update(d.id.name for d in node.declarations if d.id.type == "Identifier")
    return names


EAGER = {"forEach", "map", "filter", "some", "every", "reduce", "find", "findIndex", "flatMap"}


def _eager(node, out):
    """Nomes usados no carregamento do script (fora de funções chamadas depois)."""
    if node is None:
        return
    if isinstance(node, list):
        for item in node:
            _eager(item, out)
        return
    if not hasattr(node, "type"):
        return
    kind = node.type
    if kind in ("FunctionExpression", "ArrowFunctionExpression", "FunctionDeclaration"):
        return
    if kind == "Identifier":
        out.add(node.name)
        return
    if kind == "MemberExpression":
        _eager(node.object, out)
        if node.computed:
            _eager(node.property, out)
        return
    if kind == "Property":
        if node.computed:
            _eager(node.key, out)
        _eager(node.value, out)
        return
    if kind == "CallExpression":
        _eager(node.callee, out)
        callee = node.callee
        eager_cb = callee.type == "MemberExpression" and not callee.computed and callee.property.name in EAGER
        for arg in node.arguments:
            if eager_cb and arg.type in ("FunctionExpression", "ArrowFunctionExpression"):
                _eager(arg.body, out)
            else:
                _eager(arg, out)
        return
    for key, value in vars(node).items():
        if key not in ("type", "loc", "range") and (isinstance(value, list) or hasattr(value, "type")):
            _eager(value, out)


def test_ordem_de_carregamento():
    """Os scripts dividem o mesmo escopo global: nada pode usar, ao carregar,
    algo de um arquivo que vem depois — nem declarar o mesmo nome duas vezes."""
    declared_in: dict[str, str] = {}
    programs = {}
    for name in SCRIPTS:
        programs[name] = esprima.parseScript(_parseable(_js(name)))
        for ident in _top_level(programs[name]):
            assert ident not in declared_in, f"{ident} declarado em {declared_in.get(ident)} e {name}"
            declared_in[ident] = name

    problems = []
    for index, name in enumerate(SCRIPTS):
        loaded = set(SCRIPTS[: index + 1])
        for node in programs[name].body:
            if node.type == "FunctionDeclaration":
                continue
            used: set[str] = set()
            _eager(node, used)
            problems += [(name, ident, declared_in[ident]) for ident in used if declared_in.get(ident, name) not in loaded]
    assert not problems


def test_elementos_usados_pelo_js_existem():
    all_js = "\n".join(_js(name) for name in SCRIPTS)
    html_ids = set(re.findall(r'id="([^"]+)"', HTML))
    dynamic_ids = set(re.findall(r'id="([\w-]+)"', all_js)) | set(re.findall(r"\.id = '([\w-]+)'", all_js))
    used = set(re.findall(r"\$\('([\w-]+)'\)", all_js))
    missing = sorted(used - html_ids - dynamic_ids)
    assert not missing, missing


def _function_body(code: str, name: str) -> str:
    start = code.index(f"function {name}(")
    depth, i = 0, code.index("{", start)
    for j in range(i, len(code)):
        depth += {"{": 1, "}": -1}.get(code[j], 0)
        if depth == 0:
            return code[start : j + 1]
    raise AssertionError(name)


def test_encerrar_libera_o_estado_de_gravacao():
    """Sem isto, o atendimento encerrado não podia ser excluído no Histórico
    e as notas digitadas não habilitavam o botão Gerar."""
    body = _function_body(_js("js/capture.js"), "stopCapture")
    assert body.rstrip("}").rstrip().count("state.stopping = false") >= 1


def test_status_nao_vai_para_dentro_do_registro():
    """Mensagens como 'Gerando registro SGD…' eram gravadas como versão e copiadas."""
    code = _js("js/sgd.js")
    writes = re.findall(r"\$\('sgdOutput'\)\.value = '([^']+)'", code)
    assert not writes, writes


def test_sem_textos_do_botao_analisar_antigo():
    all_js = "\n".join(_js(name) for name in SCRIPTS)
    assert "Analisar" not in all_js


def test_pagina_de_privacidade():
    from fastapi.testclient import TestClient

    from jdrel.main import app

    response = TestClient(app).get("/privacidade")
    assert response.status_code == 200 and "text/html" in response.headers["content-type"]
    assert "Política de Privacidade" in response.text and "mailto:gf37140@gmail.com" in response.text
    assert 'href="/privacidade"' in HTML
