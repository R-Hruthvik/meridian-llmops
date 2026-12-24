"""Query reformulator helpers for iterative retrieval."""

import re

_TOKEN_RE = re.compile(r"\w+(?:[-.]\w+)*")
_SUBQUESTION_SPLIT_RE = re.compile(r"\?|\s+and\s+", re.IGNORECASE)
_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "been", "being", "between", "by",
        "can", "could", "did", "do", "does", "for", "from", "had", "has", "have",
        "how", "in", "into", "is", "it", "its", "of", "on", "or", "shall", "should",
        "that", "the", "these", "this", "those", "to", "was", "were", "what", "when",
        "where", "which", "who", "whom", "whose", "why", "will", "with", "would",
    }
)


def deterministic_reformulate(query: str) -> str:
    """Relax a question into keywords without any model call.

    Splits sub-questions on ``?`` / `` and ``, drops stopwords and question
    words, preserves order and the original spelling of remaining tokens
    (proper nouns, numbers, codes), and dedupes case-insensitively.
    Returns ``""`` when nothing content-bearing remains; callers fall back
    to the original query in that case.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for part in _SUBQUESTION_SPLIT_RE.split(query or ""):
        for token in _TOKEN_RE.findall(part):
            key = token.casefold()
            if key in _STOPWORDS or key in seen:
                continue
            seen.add(key)
            tokens.append(token)
    return " ".join(tokens)


class QueryReformulator:
    """Expands or rewrites query to explore alternative retrieval angles."""

    def reformulate(self, query: str, cycle: int) -> str:
        words = re.findall(r"\w+", query)
        if cycle == 1:
            # Step-back prompting: broaden the query
            return f"overview concepts: {' '.join(words[:6])}"
        elif cycle == 2:
            # Extract key entity terms
            return " ".join([w for w in words if len(w) > 3])
        else:
            return f"detailed documentation for: {query}"
