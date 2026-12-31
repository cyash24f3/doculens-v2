"""Build the public browser fallback solely from versioned sample inputs."""

import json
import re
import shutil
from pathlib import Path

from doculens.ingestion.chunking import chunk
from doculens.ingestion.parsing import extract, sha

WEB = Path("src/doculens/web")
OUT = Path("outputs/pages")


class Words:
    """Lexical preview windows are independent of the hosted embedding model."""

    max_tokens = 512

    @staticmethod
    def offsets(text):
        return [m.span() for m in re.finditer(r"\S+", text)]


def library():
    docs, passages = [], []
    for item in json.loads(Path("data/source_manifest.json").read_text()):
        if not item["active"]:
            continue
        path = Path(item["path"])
        if path.resolve().parent not in (
            Path("data/sample").resolve(),
            Path("data/public").resolve(),
        ):
            raise ValueError("Only public sample sources are allowed")
        raw = path.read_bytes()
        if sha(raw) != item["sha256"]:
            raise ValueError(f"Source hash mismatch for {path}")
        kind = {".pdf": "pdf", ".txt": "text", ".md": "markdown"}[path.suffix]
        source = extract(raw, kind, 2_000_000)
        pieces = chunk(source, Words(), 140, 25, 2000)
        version = {
            "label": item["version"],
            "state": "ready",
            "raw_sha256": item["sha256"],
            "effective_date": item["effective_date"],
            "source_kind": kind,
            "chunk_count": len(pieces),
            "pipeline_fingerprint": "browser-word-windows-v1",
        }
        docs.append({"id": item["key"], "title": item["title"], "active": version})
        for piece in pieces:
            passages.append(
                dict(
                    id=f"{item['key']}-{piece.ordinal}",
                    document_id=item["key"],
                    title=item["title"],
                    version=item["version"],
                    section=piece.section,
                    source_kind=kind,
                    source_locator=item["source_locator"],
                    page_start=piece.page_start,
                    page_end=piece.page_end,
                    effective_date=item["effective_date"],
                    text=piece.text,
                    start=piece.start,
                    end=piece.end,
                    surrounding_context=source.text[max(0, piece.start - 320) : piece.end + 320],
                )
            )
    examples = json.loads(Path("docs/evidence/gemini/examples.json").read_text())
    for answer in examples.values():
        for citation in answer["citations"]:
            if not any(
                p["title"] == citation["title"]
                and p["version"] == citation["version"]
                and p["text"] == citation["text"]
                for p in passages
            ):
                raise ValueError("A saved example no longer matches its source")
    return {"documents": docs, "passages": passages, "examples": examples}


if __name__ == "__main__":
    (OUT / "static").mkdir(parents=True, exist_ok=True)
    for file in (
        "app.css",
        "app.js",
        "library.svg",
        "folio.svg",
        "sample.json",
        "scifact.json",
        "multipage.json",
        "pgvector.json",
        "citation_audit.json",
    ):
        shutil.copyfile(WEB / "static" / file, OUT / "static" / file)
    client = Path("scripts/pages-client.js")
    name = f"pages-client-{sha(client.read_bytes())[:12]}.js"
    shutil.copyfile(client, OUT / "static" / name)
    shutil.copyfile("data/public/PYTHON-LICENSE.txt", OUT / "PYTHON-LICENSE.txt")
    (OUT / "static/library.json").write_text(json.dumps(library(), ensure_ascii=False))
    html = (
        (WEB / "templates/index.html")
        .read_text()
        .replace('"/static/', '"./static/')
        .replace('href="/"', 'href="./"')
        .replace('href="/docs"', 'href="https://yash-doculens-v2.onrender.com/docs"')
    )
    html = html.replace(
        '<script src="./static/app.js"',
        f'<script src="./static/{name}" defer></script>\n    <script src="./static/app.js"',
    )
    (OUT / "index.html").write_text(html)
