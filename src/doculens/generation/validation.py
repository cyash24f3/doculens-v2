import re

from doculens.errors import DomainError
from doculens.generation.contracts import Proposal


def normalized_quote(text: str) -> str:
    # Collapse whitespace only; preserve case, punctuation, Unicode, and numbers.
    return re.sub(r"\s+", " ", text).strip()


def validate_qualifications(proposal: Proposal, context):
    """Conservatively retain explicit source qualifications in answered claims.

    This enforces a narrow wording contract, not semantic entailment. The
    prompt requests verbatim qualifications so paraphrase ambiguity is repaired
    instead of allowing a known omission to pass citation validation.
    """
    if proposal.status != "answered":
        return
    marker = re.compile(
        r"\b(provided(?:\s+that)?|only\s+if|unless|except\s+when|subject\s+to)\s+", re.I
    )
    by_id = {e.id: e for e in context.evidence}
    for cid in {cid for claim in proposal.claims for cid in claim.evidence_ids}:
        answer = normalized_quote(
            " ".join(claim.text for claim in proposal.claims if cid in claim.evidence_ids)
        ).casefold()
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", by_id[cid].text):
            match = marker.search(sentence)
            if not match:
                continue
            prefix = sentence[: match.start()].rstrip()
            if (
                match.group(1).casefold() == "provided"
                and prefix
                and not prefix.endswith((",", ";"))
            ):
                # 'The supplier provided a receipt' is a statement, not a
                # qualification on a preceding rule.
                continue
            # 'provided' may be restated as 'if'; exception markers must remain
            # intact so retaining their words cannot silently invert the rule.
            start = (
                match.end() if match.group(1).casefold().startswith("provided") else match.start()
            )
            qualification = normalized_quote(sentence[start:]).casefold().rstrip(".!?; ")
            if qualification and qualification not in answer:
                raise DomainError(
                    "invalid_generated_output",
                    "A cited source qualification was omitted. Include every provided/only-if/unless/except-when/subject-to clause verbatim in claim.text, not only in quotes",
                    502,
                )


def validate_citations(proposal: Proposal, context) -> list[dict]:
    allowed = {e.id: e for e in context.evidence}
    citations: dict[str, dict] = {}
    if proposal.status == "insufficient_evidence" and proposal.claims:
        raise DomainError(
            "invalid_generated_output", "Abstention must not include factual claims", 502
        )
    if proposal.status == "answered" and not proposal.claims:
        raise DomainError(
            "invalid_generated_output", "Answered output requires at least one cited claim", 502
        )
    for index, claim in enumerate(proposal.claims):
        if not claim.text.strip() or len(set(claim.evidence_ids)) != len(claim.evidence_ids):
            raise DomainError(
                "invalid_generated_output", "Use a nonempty claim with distinct evidence IDs", 502
            )
        if not claim.evidence_ids:
            raise DomainError(
                "invalid_generated_output", "Every factual claim must cite supplied evidence", 502
            )
        for cid in claim.evidence_ids:
            if cid not in allowed:
                raise DomainError(
                    "invalid_generated_output",
                    "Generated citation was not supplied in context",
                    502,
                )
            citation = citations.setdefault(
                cid, {**allowed[cid].public(), "claim_indices": [], "quotes": []}
            )
            citation["claim_indices"].append(index)
        for quote in claim.quotes:
            if quote.evidence_id not in claim.evidence_ids:
                raise DomainError(
                    "invalid_generated_output",
                    "Quoted evidence must be cited by the same claim",
                    502,
                )
            if not quote.span.strip() or normalized_quote(quote.span) not in normalized_quote(
                allowed[quote.evidence_id].text
            ):
                raise DomainError(
                    "invalid_generated_output",
                    "Quoted text does not match the supplied passage",
                    502,
                )
            citations[quote.evidence_id]["quotes"].append(quote.span)
    if proposal.status == "conflicting_evidence" and len(citations) < 2:
        raise DomainError(
            "invalid_generated_output", "Conflict output must cite at least two passages", 502
        )
    if sum(len(v) for v in proposal.missing_information) > 3000:
        raise DomainError("invalid_generated_output", "Missing-information output is too long", 502)
    return list(citations.values())


_AMOUNT = re.compile(r"(?<![A-Za-z0-9])\d+(?:[.,]\d+)*(?:%)?")
_DURATION = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*[- ]?\s*((?:(?:business|calendar)\s+)?(?:second|minute|hour|day|week|month|year))s?\b",
    re.I,
)
_GUARANTEE = re.compile(r"\b(?:guarantee(?:d|s)?|promis(?:e|ed|es)|sla)\b", re.I)
_TIME_WINDOW = re.compile(
    r"\b(?:[0-9]+(?:\.[0-9]+)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
    r"[- ]+(?:(?:business|calendar) )?(?:second|minute|hour|day|week|month|year)s?\b",
    re.I,
)


def quantities(text):
    return set(_DURATION.findall(normalized_quote(text).casefold()))


_NAME_REQUEST = re.compile(
    r"\b(?:who (?:is|was) (?:the )?named|what(?:'s| is| was) (?:the )?(?:full )?name of)\b", re.I
)


def validate_support(proposal: Proposal, question: str):
    """Require quoted evidence for each link. Fail closed on unsupported quantities."""
    if proposal.status == "insufficient_evidence":
        return
    if proposal.status == "conflicting_evidence" and len(proposal.claims) < 2:
        raise DomainError(
            "invalid_generated_output",
            "A conflict needs separate cited claims for opposing rules. If the sources agree, use answered.",
            502,
        )
    if _GUARANTEE.search(question) and _TIME_WINDOW.search(question):
        # A generic disclaimer cannot decide a specific time commitment.
        if not any(_TIME_WINDOW.search(q.span) for c in proposal.claims for q in c.quotes):
            raise DomainError(
                "invalid_generated_output",
                "The question requests a timed guarantee. Cite the specific time commitment or use insufficient_evidence. A general disclaimer does not resolve a specific time window.",
                502,
            )
    if _NAME_REQUEST.search(question):
        # A policy about availability is not a person's name. Look for a
        # quoted identifier, excluding ordinary sentence-initial words.
        def names(text):
            return set(re.findall(r"\b[A-Z][\w'-]*\b", text)) - {
                "The",
                "This",
                "That",
                "No",
                "There",
                "It",
                "A",
                "An",
                "For",
                "On",
                "In",
                "If",
                "We",
                "Our",
            }

        if not any(names(c.text) & names(q.span) for c in proposal.claims for q in c.quotes):
            raise DomainError(
                "invalid_generated_output",
                "The requested name must appear in both the answer and a supporting quote. If no name is supplied, use insufficient_evidence.",
                502,
            )
    for claim in proposal.claims:
        if set(claim.evidence_ids) != {q.evidence_id for q in claim.quotes}:
            raise DomainError(
                "invalid_generated_output",
                "Every cited passage requires a verbatim supporting quote in the same claim",
                502,
            )

        quoted = " ".join(q.span for q in claim.quotes)
        if set(_AMOUNT.findall(claim.text)) - set(_AMOUNT.findall(quoted)) or quantities(
            claim.text
        ) - set().union(*(quantities(q.span) for q in claim.quotes)):
            raise DomainError(
                "invalid_generated_output",
                "Preserve numeric values and time units exactly as stated in supporting quotes",
                502,
            )
