from dataclasses import dataclass

from doculens.errors import DomainError
from doculens.ingestion.parsing import Extracted, section_paths, sections, sha, table_spans


@dataclass(frozen=True)
class Piece:
    ordinal: int
    text: str
    start: int
    end: int
    token_count: int
    section: str | None
    page_start: int | None
    page_end: int | None
    content_sha256: str


def _emit(
    result: list[Piece],
    source: Extracted,
    encoder,
    a: int,
    b: int,
    label: str | None,
    max_chunks: int,
) -> None:
    text = source.text[a:b]
    if not text.strip():
        return
    page_nums = [p for p, x, y in source.pages if x < b and y > a]
    result.append(
        Piece(
            len(result),
            text,
            a,
            b,
            len(encoder.offsets(text)),
            label,
            min(page_nums) if page_nums else None,
            max(page_nums) if page_nums else None,
            sha(text),
        )
    )
    if len(result) > max_chunks:
        raise DomainError("too_many_chunks", "Document exceeds the configured chunk limit")


def _chunk_span(
    result: list[Piece],
    source: Extracted,
    encoder,
    left: int,
    right: int,
    label: str | None,
    size: int,
    overlap: int,
    max_chunks: int,
    *,
    row_boundary_only: bool = False,
) -> None:
    offsets = encoder.offsets(source.text[left:right])
    cursor = 0
    while cursor < len(offsets):
        stop = min(cursor + size, len(offsets))
        a = left + offsets[cursor][0]
        b = left + offsets[stop - 1][1]
        if stop < len(offsets):
            delimiter = "\n" if row_boundary_only else "\n\n"
            boundary = source.text.rfind(delimiter, a, b)
            if boundary > a:
                count = sum(1 for _, end in offsets[cursor:stop] if left + end <= boundary)
                min_keep = 1 if row_boundary_only else size // 2
                if count >= min_keep:
                    stop = cursor + count
                    b = left + offsets[stop - 1][1]
        _emit(result, source, encoder, a, b, label, max_chunks)
        if stop == len(offsets):
            break
        if row_boundary_only:
            cursor = stop
        else:
            cursor = max(cursor + 1, stop - overlap)


def chunk(
    source: Extracted,
    encoder,
    size: int,
    overlap: int,
    max_chunks: int,
    *,
    preserve_tables: bool = False,
    respect_sections: bool = True,
    hierarchical_sections: bool = False,
) -> list[Piece]:
    if size > encoder.max_tokens - 2:
        raise DomainError(
            "chunk_model_limit", "Chunk size exceeds the loaded embedding model input limit"
        )
    result: list[Piece] = []
    if not respect_sections:
        regions: list[tuple[int, int, str | None]] = [(0, len(source.text), None)]
    elif hierarchical_sections:
        regions = section_paths(source.text)
    else:
        regions = sections(source.text)

    tables = table_spans(source.text) if preserve_tables else []

    for left, right, label in regions:
        if not preserve_tables:
            _chunk_span(result, source, encoder, left, right, label, size, overlap, max_chunks)
            continue
        # Partition this section into alternating prose and atomic table sub-spans so
        # tables are never sliced mid-row unless a single table exceeds the token window.
        local_tables = [(ta, tb) for ta, tb in tables if ta >= left and tb <= right]
        if not local_tables:
            _chunk_span(result, source, encoder, left, right, label, size, overlap, max_chunks)
            continue
        # If the entire section (including table) fits in one chunk, keep it unified.
        if len(encoder.offsets(source.text[left:right])) <= size:
            _chunk_span(result, source, encoder, left, right, label, size, overlap, max_chunks)
            continue
        pos = left
        for ta, tb in local_tables:
            if ta > pos:
                _chunk_span(result, source, encoder, pos, ta, label, size, overlap, max_chunks)
            table_tokens = len(encoder.offsets(source.text[ta:tb]))
            if table_tokens <= size:
                _emit(result, source, encoder, ta, tb, label, max_chunks)
            else:
                _chunk_span(
                    result,
                    source,
                    encoder,
                    ta,
                    tb,
                    label,
                    size,
                    0,
                    max_chunks,
                    row_boundary_only=True,
                )
            pos = tb
        if pos < right:
            _chunk_span(result, source, encoder, pos, right, label, size, overlap, max_chunks)

    if not result:
        raise DomainError("empty_extraction", "No chunks could be created")
    return result
