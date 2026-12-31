"""Deterministic Natural Language Inference (NLI) citation entailment verifier.

Uses the pinned quantized ONNX cross-encoder (`cross-encoder/nli-deberta-v3-xsmall`)
without importing PyTorch or Transformers, producing reproducible entailment,
neutral, and contradiction probabilities for every (cited passage, claim) pair.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Literal

import numpy as np
from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer

from doculens.config import Settings
from doculens.retrieval.models import tokenize

NliLabel = Literal["contradiction", "entailment", "neutral"]
ID2LABEL: tuple[NliLabel, NliLabel, NliLabel] = ("contradiction", "entailment", "neutral")


@dataclass(frozen=True)
class EntailmentScore:
    label: NliLabel
    entailment: float
    neutral: float
    contradiction: float
    passed: bool

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "entailment": round(self.entailment, 6),
            "neutral": round(self.neutral, 6),
            "contradiction": round(self.contradiction, 6),
            "passed": self.passed,
        }


def _softmax(logits: np.ndarray) -> np.ndarray:
    shifted = logits - np.max(logits, axis=-1, keepdims=True)
    exp = np.exp(np.clip(shifted, -80.0, 80.0))
    return exp / np.sum(exp, axis=-1, keepdims=True)


class NliVerifier:
    """Lazy-loaded deterministic ONNX NLI verifier with an offline fixture mode."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.model_id = settings.nli_model
        self.revision = settings.nli_revision
        self.filename = settings.onnx_filename
        self.threshold = settings.nli_entailment_threshold
        self.max_length = 512
        self._session = None
        self._tokenizer: Tokenizer | None = None
        self._inputs: set[str] = set()
        self._lock = threading.Lock()

    @property
    def fingerprint(self) -> str:
        if self.settings.model_backend == "fixture":
            return "fixture:lexical-entailment:v1"
        return f"{self.model_id}@{self.revision}:{self.filename}"

    def initialize(self) -> None:
        if self.settings.model_backend == "fixture" or self._session is not None:
            return
        with self._lock:
            if self._session is not None:
                return
            import onnxruntime as ort

            tok_path = hf_hub_download(self.model_id, "tokenizer.json", revision=self.revision)
            model_path = hf_hub_download(self.model_id, self.filename, revision=self.revision)
            tokenizer = Tokenizer.from_file(tok_path)
            tokenizer.enable_truncation(max_length=self.max_length)
            tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
            options = ort.SessionOptions()
            options.intra_op_num_threads = self.settings.cpu_threads
            options.inter_op_num_threads = 1
            options.enable_cpu_mem_arena = False
            options.enable_mem_pattern = False
            session = ort.InferenceSession(
                model_path, sess_options=options, providers=["CPUExecutionProvider"]
            )
            self._tokenizer = tokenizer
            self._session = session
            self._inputs = {inp.name for inp in session.get_inputs()}

    def score_pairs(self, pairs: list[tuple[str, str]]) -> list[EntailmentScore]:
        """Score (premise, hypothesis) pairs deterministically."""
        if not pairs:
            return []
        if self.settings.model_backend == "fixture":
            return [self._fixture_score(p, h) for p, h in pairs]
        self.initialize()
        assert self._tokenizer is not None and self._session is not None
        results: list[EntailmentScore] = []
        for start in range(0, len(pairs), 8):
            batch = self._tokenizer.encode_batch(pairs[start : start + 8])
            feeds = {
                "input_ids": np.array([item.ids for item in batch], dtype=np.int64),
                "attention_mask": np.array([item.attention_mask for item in batch], dtype=np.int64),
                "token_type_ids": np.array([item.type_ids for item in batch], dtype=np.int64),
            }
            logits = self._session.run(None, {k: v for k, v in feeds.items() if k in self._inputs})[
                0
            ]
            probs = _softmax(np.asarray(logits, dtype=np.float32))
            for row in probs:
                contra, entail, neut = float(row[0]), float(row[1]), float(row[2])
                idx = int(np.argmax(row))
                label = ID2LABEL[idx]
                passed = entail >= self.threshold and label != "contradiction"
                results.append(EntailmentScore(label, entail, neut, contra, passed))
        return results

    def _fixture_score(self, premise: str, hypothesis: str) -> EntailmentScore:
        """Deterministic lexical-overlap test double for offline CI tests."""
        p_tokens = set(tokenize(premise))
        h_tokens = set(tokenize(hypothesis))
        neg_words = {"not", "no", "never", "cannot", "without", "excluded", "ineligible"}
        p_neg = bool(p_tokens & neg_words)
        h_neg = bool(h_tokens & neg_words)
        overlap = len(p_tokens & h_tokens) / max(1, len(h_tokens))
        if p_neg != h_neg and overlap >= 0.4:
            return EntailmentScore("contradiction", 0.05, 0.15, 0.80, False)
        if overlap >= 0.55:
            return EntailmentScore(
                "entailment",
                min(0.95, 0.5 + 0.45 * overlap),
                0.05,
                0.02,
                True,
            )
        return EntailmentScore("neutral", overlap * 0.4, 1.0 - overlap * 0.5, 0.1, False)

    def verify_claims(
        self, claims: list[dict], passages_by_id: dict[str, str]
    ) -> tuple[list[dict], float]:
        """Verify each generated claim against its cited passages and quotes."""
        started = time.perf_counter()
        if not claims:
            return [], 0.0
        pairs: list[tuple[str, str]] = []
        quote_pairs: list[tuple[str, str]] = []
        for claim in claims:
            passage_text = "\n\n".join(
                passages_by_id[cid]
                for cid in claim.get("evidence_ids", [])
                if cid in passages_by_id
            )
            quote_text = " ".join(q.get("span", "") for q in claim.get("quotes", []))
            pairs.append((passage_text, claim["text"]))
            quote_pairs.append((quote_text or passage_text, claim["text"]))
        passage_scores = self.score_pairs(pairs)
        quote_scores = self.score_pairs(quote_pairs)
        reports = []
        for idx, (claim, p_score, q_score) in enumerate(
            zip(claims, passage_scores, quote_scores, strict=True)
        ):
            # A claim is deterministically supported if either its cited passage or exact quote
            # entails it without contradiction on either surface.
            no_contradiction = p_score.label != "contradiction" and q_score.label != "contradiction"
            best_entail = max(p_score.entailment, q_score.entailment)
            supported = no_contradiction and best_entail >= self.threshold
            reports.append(
                {
                    "claim_index": idx,
                    "evidence_ids": claim.get("evidence_ids", []),
                    "passage_nli": p_score.as_dict(),
                    "quote_nli": q_score.as_dict(),
                    "supported": supported,
                }
            )
        elapsed_ms = (time.perf_counter() - started) * 1000
        return reports, elapsed_ms
