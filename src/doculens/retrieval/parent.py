"""Parent-document / parent-section expansion for retrieved child chunks.

Small child chunks (96-180 tokens) sharpen dense and lexical matching on long
multi-page documents, but surrounding qualifiers, table rows, or sibling
sentences often sit in adjacent chunks of the same section. Merging contiguous
siblings via exact character offsets avoids duplicating overlapping tokens.
"""

from dataclasses import replace

from doculens.storage.repository import Evidence, Snapshot


def merge_contiguous(chunks: list[Evidence]) -> str:
    """Reconstruct exact contiguous text across overlapping sibling chunks."""
    ordered = sorted(chunks, key=lambda c: (c.start, c.end, c.ordinal))
    if not ordered:
        return ""
    parts = [ordered[0].text]
    cursor = ordered[0].end
    for item in ordered[1:]:
        if item.end <= cursor:
            continue
        if item.start >= cursor:
            gap = "\n\n" if item.start > cursor else ""
            parts.append(gap + item.text)
        else:
            overlap_chars = cursor - item.start
            parts.append(item.text[overlap_chars:])
        cursor = item.end
    return "".join(parts)


def expand_evidence(
    evidence: Evidence,
    snapshot: Snapshot,
    *,
    max_tokens: int = 420,
    window: int = 2,
    same_section_only: bool = True,
) -> Evidence:
    """Expand a retrieved child chunk to neighboring chunks in the same document version."""
    siblings = sorted(
        (e for e in snapshot.evidence if e.version_id == evidence.version_id),
        key=lambda e: e.ordinal,
    )
    if len(siblings) <= 1:
        return evidence
    index = next((i for i, e in enumerate(siblings) if e.id == evidence.id), None)
    if index is None:
        return evidence

    def compatible(other: Evidence) -> bool:
        if not same_section_only or evidence.section is None:
            return True
        return other.section == evidence.section

    selected_indices = {index}
    used_tokens = evidence.token_count
    for step in range(1, window + 1):
        for candidate in (index - step, index + step):
            if 0 <= candidate < len(siblings) and candidate not in selected_indices:
                chunk = siblings[candidate]
                if not compatible(chunk):
                    continue
                if used_tokens + chunk.token_count > max_tokens:
                    continue
                selected_indices.add(candidate)
                used_tokens += chunk.token_count

    if len(selected_indices) == 1:
        return evidence

    chosen = [siblings[i] for i in sorted(selected_indices)]
    merged_text = merge_contiguous(chosen)
    pages_start = [c.page_start for c in chosen if c.page_start is not None]
    pages_end = [c.page_end for c in chosen if c.page_end is not None]
    return replace(
        evidence,
        text=merged_text,
        start=min(c.start for c in chosen),
        end=max(c.end for c in chosen),
        page_start=min(pages_start) if pages_start else evidence.page_start,
        page_end=max(pages_end) if pages_end else evidence.page_end,
        token_count=used_tokens,
    )


def expand_hits(
    hits,
    snapshot: Snapshot,
    *,
    max_tokens: int = 420,
    window: int = 2,
    same_section_only: bool = True,
):
    """Expand each hit to its parent section window, deduplicating identical spans."""
    expanded: list = []
    seen_spans: set[tuple[str, int, int]] = set()
    for hit in hits:
        parent = expand_evidence(
            hit.evidence,
            snapshot,
            max_tokens=max_tokens,
            window=window,
            same_section_only=same_section_only,
        )
        span_key = (parent.version_id, parent.start, parent.end)
        if span_key in seen_spans:
            continue
        seen_spans.add(span_key)
        expanded.append(replace(hit, evidence=parent, rank=len(expanded) + 1))
    return tuple(expanded)
