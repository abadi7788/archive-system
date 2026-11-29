"""Deterministic local lexical retrieval, not embeddings or semantic search."""
import re
from app.services.search_text import normalize_text

CHUNK_CHARS = 1400
OVERLAP = 200
CONTEXT_CHARS = 8000
FULL_CHARS = 60000
STOP = set('ما ماذا هو هي هل في من عن على الى لي كم the a an is are of to for in and this that what how please'.split())
BROAD = ('لخص', 'تلخيص', 'ملخص', 'summar', 'overview', 'résum', 'resum', 'zusammenfass', 'özet', 'резюм', 'кратк', '总结', '概要', '要約', 'सारांश', 'خلاصہ')


class ContextNotFound(ValueError):
    pass


def select_context(text: str, question: str, *, full_document=False):
    if full_document or any(word in normalize_text(question) for word in BROAD):
        return text[:FULL_CHARS], {'mode': 'full', 'source_characters': len(text), 'sent_characters': min(len(text), FULL_CHARS), 'truncated': len(text) > FULL_CHARS}
    if len(text) <= CONTEXT_CHARS:
        return text, {'mode': 'full', 'source_characters': len(text), 'sent_characters': len(text), 'truncated': False}
    terms = set(re.findall(r'\w+', normalize_text(question))) - STOP
    terms = {term for term in terms if len(term) > 1 or term.isdigit()}
    # Fixed windows with overlap keep memory/time linear in the bounded source.
    candidates = []
    for start in range(0, len(text), CHUNK_CHARS - OVERLAP):
        part = text[start:start + CHUNK_CHARS]
        normalized = normalize_text(part)
        matched = {term for term in terms if term in normalized}
        if matched:
            candidates.append((len(matched), sum(min(normalized.count(term), 3) for term in matched), start))
    if not candidates:
        raise ContextNotFound('ai_context_not_found')
    selected = []
    size = 0
    for _, _, start in sorted(candidates, reverse=True):
        if any(abs(start - prior) < CHUNK_CHARS - OVERLAP for prior in selected):
            continue
        piece = text[start:start + CHUNK_CHARS]
        if size + len(piece) + 60 > CONTEXT_CHARS:
            continue
        selected.append(start)
        size += len(piece) + 60
        if len(selected) >= 5:
            break
    context = '\n\n'.join(f'[Source characters {start + 1}–{min(start + CHUNK_CHARS, len(text))}]\n{text[start:start + CHUNK_CHARS]}' for start in sorted(selected))
    return context, {'mode': 'excerpts', 'source_characters': len(text), 'sent_characters': len(context), 'truncated': True}
