"""MCP Resource: 시맨틱 레이어 카탈로그(테이블·지표·용어·예시)를 Markdown 으로 노출한다.

* 카탈로그에는 테넌트 데이터가 없다. DB 를 조회하지 않고, 인증된 사용자 누구에게나 같은 내용을 준다.
* 본문은 knowledge/documents.py 가 YAML 에서 만든 KnowledgeDoc.content 를
  Markdown 으로 다듬은 것이다. 내용은 프로세스 안에서 한 번만 만든다
  (카탈로그는 배포 단위로만 바뀐다).
* tables/{name} 의 name 은 카탈로그의 dict 키로만 쓴다. 파일 경로로 쓰지 않는다.
"""

from functools import lru_cache
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError

from app.knowledge.documents import KnowledgeDoc, default_catalog

MIME = "text/markdown"
TABLES_URI = "klicklab://catalog/tables"
TABLE_URI_TEMPLATE = "klicklab://catalog/tables/{name}"
METRICS_URI = "klicklab://catalog/metrics"
GLOSSARY_URI = "klicklab://catalog/glossary"
EXAMPLES_URI = "klicklab://catalog/examples"

_TABLE_HEADINGS = {"컬럼:": "### 컬럼", "참고:": "### 참고"}


def _docs(kind: str) -> list[KnowledgeDoc]:
    return [d for d in default_catalog() if d.kind == kind]


def _table_body(doc: KnowledgeDoc) -> list[str]:
    """테이블 content(첫 줄은 제목) → Markdown 줄 목록."""
    out: list[str] = []
    section = ""
    for line in doc.content.splitlines()[1:]:
        if line in _TABLE_HEADINGS:
            section = line
            out += ["", _TABLE_HEADINGS[line]]
        elif line.startswith("grain: "):
            out.append(f"- **grain**: {line.removeprefix('grain: ')}")
        elif line.startswith("이런 질문에 쓴다: "):
            out += ["", f"**이런 질문에 쓴다**: {line.removeprefix('이런 질문에 쓴다: ')}"]
        elif section == "컬럼:" and line.startswith("- ") and ": " in line:
            column, desc = line[2:].split(": ", 1)
            out.append(f"- `{column}`: {desc}")
        else:
            out.append(line)
    return out


@lru_cache
def render_tables_index() -> str:
    lines = [
        "# KlickLab 허용 테이블",
        "",
        "run_sql 은 아래 테이블만 조회한다. 컬럼은 `klicklab://catalog/tables/{name}` resource "
        "또는 describe_table tool 로 확인한다. 일 단위 이상 질문은 agg_* 집계 테이블을 먼저 쓴다.",
        "",
    ]
    for doc in _docs("table"):
        grain = next((ln for ln in doc.content.splitlines() if ln.startswith("grain: ")), "")
        grain = grain.removeprefix("grain: ")
        lines.append(f"- `{doc.name}` — {doc.title} (한 행 = {grain})")
    return "\n".join(lines) + "\n"


@lru_cache
def render_table_detail(name: str) -> str:
    doc = next((d for d in _docs("table") if d.name == name), None)
    if doc is None:
        raise KeyError(name)
    return "\n".join([f"# 테이블 `{doc.name}`", "", doc.title, "", *_table_body(doc)]) + "\n"


def table_names() -> list[str]:
    return [d.name for d in _docs("table")]


@lru_cache
def render_metrics() -> str:
    lines = ["# KlickLab 지표 정의와 계산식", ""]
    for doc in _docs("metric"):
        meta = doc.metadata
        lines += [f"## {doc.title}", "", f"- **이름**: `{doc.name}`"]
        if meta["aliases"]:
            lines.append(f"- **다른 이름**: {', '.join(meta['aliases'])}")
        lines += [f"- **정의**: {meta['definition']}", f"- **테이블**: {meta['source_table']}"]
        if meta["notes"]:
            lines.append("- **참고**:")
            lines += [f"  - {n}" for n in meta["notes"]]
        lines += ["", "```sql", meta["sql"], "```", ""]
    return "\n".join(lines)


@lru_cache
def render_glossary_doc() -> str:
    lines = ["# KlickLab 용어 사전", ""]
    for doc in _docs("glossary"):
        lines += [f"## {doc.title}", ""]
        lines += doc.content.splitlines()[1:]  # 첫 줄은 "용어 제목 (관련 표현)"
        aliases = doc.metadata.get("aliases") or []
        if aliases:
            lines += ["", f"관련 표현: {', '.join(aliases)}"]
        lines.append("")
    return "\n".join(lines)


@lru_cache
def render_examples() -> str:
    lines = ["# KlickLab 질문과 SQL 예시", ""]
    for doc in _docs("example"):
        lines += [f"## {doc.title}", "", *doc.content.splitlines()[1:], ""]
    return "\n".join(lines)


def read_table(name: str) -> str:
    try:
        return render_table_detail(name)
    except KeyError:
        available = ", ".join(table_names())
        raise ResourceNotFoundError(
            f"테이블 {name!r} 은(는) 카탈로그에 없다. 사용 가능한 테이블: {available}"
        ) from None


def register_resources(mcp: MCPServer[Any]) -> None:
    @mcp.resource(
        TABLES_URI,
        name="catalog_tables",
        title="허용 테이블 목록",
        description="run_sql 로 조회할 수 있는 테이블과 한 줄 설명",
        mime_type=MIME,
    )
    def catalog_tables() -> str:
        return render_tables_index()

    @mcp.resource(
        TABLE_URI_TEMPLATE,
        name="catalog_table",
        title="테이블 컬럼 정의",
        description="테이블 하나의 grain, 컬럼, 사용 시 주의점. name 은 허용 테이블 이름",
        mime_type=MIME,
    )
    def catalog_table(name: str) -> str:
        return read_table(name)

    @mcp.resource(
        METRICS_URI,
        name="catalog_metrics",
        title="지표 정의와 계산식",
        description="방문자·세션·이탈률·전환율 등 지표의 정의, 계산식, 사용 테이블",
        mime_type=MIME,
    )
    def catalog_metrics() -> str:
        return render_metrics()

    @mcp.resource(
        GLOSSARY_URI,
        name="catalog_glossary",
        title="용어 사전",
        description="기간 표현, 값 도메인, 데이터 규칙 등 질문 해석에 필요한 용어",
        mime_type=MIME,
    )
    def catalog_glossary() -> str:
        return render_glossary_doc()

    @mcp.resource(
        EXAMPLES_URI,
        name="catalog_examples",
        title="질문·SQL 예시",
        description="자주 묻는 질문과 검증된 SQL 예시",
        mime_type=MIME,
    )
    def catalog_examples() -> str:
        return render_examples()
