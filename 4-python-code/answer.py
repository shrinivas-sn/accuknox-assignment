"""Citation checking from my RAG engine (excerpt of core/answer.py).

The rule: the model must quote a passage for every statement, and the server drops
any statement whose quote is not really in that passage.

Left out on purpose, because this is a public copy of a private product:
- the model prompts and reply schemas (the product's tuning, and a map for prompt injection);
- question splitting, follow-ups and prompt building (core product logic);
- tenant database access, caching and cost limits (security and billing internals).
I can walk through the omitted parts in an interview.
"""

from __future__ import annotations

import re
import unicodedata

# API keys must never appear in an answer.
KEY_RE = re.compile(r"rag_[at]_[A-Za-z0-9]{8,}")


def normalise(text: str) -> str:
    return " ".join(text.split()).casefold()


def quote_pages(text: str, quote: str, offsets: list | None, first: int | None, last: int | None):
    """The page a quote is cited on: from the passage's `page_offsets` and the quote's position in the stored text, so a
    quote on page 44 of a passage that spans 44-45 is cited as 44. A quote that crosses a page break has `page` its first
    page and `page_end` its last. Without offsets the passage's own pages."""
    if not offsets:
        return first, last
    words = quote.split()
    m = re.search(r"\s+".join(re.escape(w) for w in words), text, re.IGNORECASE) if words else None
    if not m:
        return first, last

    def page_at(pos: int):
        page = first
        for pg, off in offsets:
            if off <= pos:
                page = pg
        return page

    return page_at(m.start()), page_at(max(m.start(), m.end() - 1))


def check_citations(reply: dict, labelled: dict[str, dict], min_chars: int = 1) -> list[dict]:
    """Return the segments whose every citation is real; drop the rest. A quote is real when it lies word for word
    (whitespace and case aside) inside the stored text of the one passage it names and has at least `min_chars`
    characters. No model is called."""
    kept = []
    segments = reply.get("segments")
    for seg in segments if isinstance(segments, list) else []:
        if not isinstance(seg, dict) or not isinstance(seg.get("citations"), list) or not isinstance(seg.get("text"), str):
            continue   # a segment of the wrong shape is dropped as unreal
        cites = seg["citations"]
        text = seg["text"].strip()
        if not cites or not text:
            continue
        if KEY_RE.search(text):
            continue
        ok = all(isinstance(c, dict) and isinstance(c.get("label"), str) and c["label"] in labelled and len(normalise(str(c.get("quote") or ""))) >= min_chars
                 and normalise(str(c["quote"])) and normalise(str(c["quote"])) in normalise(labelled[c["label"]]["text"])
                 for c in cites)
        if ok:
            kept.append(seg)
    return kept


def _words(text: str) -> list[tuple[str, int, int]]:
    """The words of a text as `(word, start, end)`: letters with their vowel signs, and digits; case, quote marks,
    other marks and spaces are left out."""
    out: list[tuple[str, int, int]] = []
    word, start = "", 0
    for i, ch in enumerate(text + " "):
        kind = unicodedata.category(ch) if i < len(text) else "Zs"
        if kind[0] in "LMN":
            start = start if word else i
            word += unicodedata.normalize("NFKC", ch).casefold()
        elif kind != "Cf" and word:  # Cf: invisible joiners inside a word
            out.append((word, start, i))
            word = ""
    return out


def _own_words(quote: str, text: str) -> str | None:
    """The stretch of `text` that holds the words of `quote`, all of them and in the same order, or None. It is cut at
    spaces, so a sign, a decimal or a bracket next to a word stays with it."""
    want = [w for w, _, _ in _words(quote)]
    have = _words(text)
    for i in range(len(have) - len(want) + 1) if want else ():
        if have[i][0] == want[0] and [w for w, _, _ in have[i:i + len(want)]] == want:
            start, end = have[i][1], have[i + len(want) - 1][2]
            while start and not text[start - 1].isspace():
                start -= 1
            while end < len(text) and not text[end].isspace():
                end += 1
            return text[start:end]
    return None


def repair_quotes(reply, labelled: dict[str, dict]) -> None:
    """RAG_QUOTE_REPAIR=on, for models that change the typing of a quote (straight for curly quote marks, `**` around
    words) or write the label of a neighbour. A quote whose words all stand in a passage in the same order is replaced by
    that passage's own text; any other quote is left as it is, and the check that follows drops it."""
    if not isinstance(reply, dict):
        return
    owners = [reply, *(reply.get("items") if isinstance(reply.get("items"), list) else [])]
    segments = [seg for o in owners if isinstance(o, dict) and isinstance(o.get("segments"), list) for seg in o["segments"]]
    for c in [c for seg in segments if isinstance(seg, dict) and isinstance(seg.get("citations"), list) for c in seg["citations"]]:
        if not isinstance(c, dict) or not isinstance(c.get("quote"), str) or not isinstance(c.get("label"), str):
            continue
        named = c["label"].strip().strip("<>[]").upper()
        for label in ([named] if named in labelled else []) + [x for x in labelled if x != named]:
            own = _own_words(c["quote"], labelled[label]["text"])
            if own is not None:
                c["label"], c["quote"] = label, own
                break
