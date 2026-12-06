"""Conservative, deterministic matching of F05 drafts to reusable templates."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from agent.f05 import F05Extraction
from agent.ports import WorkItemTemplateCandidate

_STOPWORDS = {
    'a', 'an', 'and', 'can', 'cho', 'cua', 'create', 'duoc', 'giup', 'hay', 'item', 'la', 'lam',
    'moi', 'mot', 'nhap', 'please', 'tao', 'task', 'the', 'them', 'toi', 'to', 'trong', 'va', 've',
    'voi', 'work',
}
_MIN_SCORE = 0.63
_MIN_MARGIN = 0.10


@dataclass(frozen=True)
class TemplateMatch:
    template: WorkItemTemplateCandidate
    score: float


def _normalize(value: str) -> str:
    decomposed = unicodedata.normalize('NFD', value.casefold())
    unaccented = ''.join(char for char in decomposed if unicodedata.category(char) != 'Mn')
    unaccented = unaccented.replace('đ', 'd')
    return ' '.join(re.findall(r'[a-z0-9]+', unaccented))


def _terms(value: str) -> set[str]:
    return {term for term in _normalize(value).split() if len(term) > 1 and term not in _STOPWORDS}


def _has_phrase(text: str, phrase: str) -> bool:
    return bool(phrase) and f' {phrase} ' in f' {text} '


def find_template_match(
    extraction: F05Extraction,
    candidates: list[WorkItemTemplateCandidate],
) -> TemplateMatch | None:
    """Return one clear match; abstain for weak or near-tied candidates."""
    query = ' '.join(filter(None, [
        extraction.title,
        extraction.description,
        *(extraction.acceptance_criteria or []),
    ]))
    normalized_query = _normalize(query)
    query_terms = _terms(query)
    if not query_terms:
        return None

    missing_description = not (extraction.description or '').strip()
    missing_criteria = not any(item.strip() for item in extraction.acceptance_criteria or [])
    scored: list[TemplateMatch] = []
    for candidate in candidates:
        can_fill_description = missing_description and bool(candidate.description.strip())
        can_fill_criteria = missing_criteria and bool(candidate.acceptance_criteria)
        if not (can_fill_description or can_fill_criteria):
            continue

        name = _normalize(candidate.name)
        keywords = [_normalize(keyword) for keyword in candidate.keywords]
        template_terms = _terms(' '.join([candidate.name, *candidate.keywords]))
        if not template_terms:
            continue

        exact_name = _has_phrase(normalized_query, name)
        exact_keywords = [keyword for keyword in keywords if _has_phrase(normalized_query, keyword)]
        overlap = query_terms & template_terms
        if exact_name:
            score = 0.98 if len(name.split()) > 1 else 0.90
        elif exact_keywords:
            score = min(0.90, 0.80 + 0.02 * (len(exact_keywords) - 1))
        elif len(overlap) >= 2:
            template_coverage = len(overlap) / len(template_terms)
            query_coverage = len(overlap) / len(query_terms)
            score = 0.85 * template_coverage + 0.15 * query_coverage
        else:
            continue
        if score >= _MIN_SCORE:
            scored.append(TemplateMatch(candidate, score))

    if not scored:
        return None
    scored.sort(key=lambda result: (-result.score, result.template.template_id))
    if len(scored) > 1 and scored[0].score - scored[1].score < _MIN_MARGIN:
        return None
    return scored[0]
