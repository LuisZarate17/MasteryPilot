"""Curriculum retrieval: chunking, embedding, FAISS index, search.

sentence-transformers, faiss, numpy and pypdf are imported *inside* the
methods that need them, mirroring languagemodel.py. They live in
requirements-llm.txt, which is optional and is not installed for the test
suite, so importing this module must not drag them in — the embedder alone
would download and load a model at import time.

Everything that does not embed or search — chunking, staleness checks, source
labelling, message formatting, the loader dispatch — is therefore importable
and testable on the core install.

Structure
---------
``RagIndex`` owns everything stateful: the loaded documents, the FAISS index,
the embedder, and where those are persisted. ``default_index`` is the single
instance the application uses, and the module-level functions are thin wrappers
around it so the eval commands and tests need no changes. The application
itself searches per-course indexes, handed out by ``course_index``.

Pure functions stay at module level, because they hold no state and belong to
no particular index: ``chunk_text``, ``_rel_source``, ``build_rag_system_message``.
"""

import json
import logging
import math
import os
import re
import threading

logger = logging.getLogger(__name__)

# Bumped when the sidecar's shape changes. An unrecognised version is treated
# as unusable, which means "rebuild", not "crash".
SIDECAR_VERSION = 3

# ── Tuneable constants ────────────────────────────────────────────────────────
# all-MiniLM-L6-v2 truncates at 256 word-pieces, roughly 1000 characters of
# English prose. 400 used under half of that, so a concept that took a
# paragraph to explain was routinely cut across two chunks and neither half
# retrieved well. 900 leaves headroom for the heading prefix and for the
# variance in how text maps to word-pieces; overlap follows at 20%.
CHUNK_SIZE    = 900   # target characters per chunk
CHUNK_OVERLAP = 180   # characters carried forward into the next chunk
MIN_CHUNK_BUDGET = 120  # floor, so a deep heading path cannot starve the text
TOP_K         = 5     # chunks handed to the model
# Each leg proposes more candidates than we finally keep, so a passage
# ranked seventh by one ranker and second by the other can still win.
CANDIDATE_MULTIPLIER = 4
MIN_CANDIDATES       = 20
# Two different jobs, which is why there are two numbers rather than one.
#
# MIN_SCORE answers "does this corpus contain an answer at all". It has to be
# absolute, because rejecting an off-topic question means comparing against
# nothing.
#
# Calibrated 2026-08-14 against two OpenStax algebra textbooks — 5,125 chunks
# of prose nobody on this project wrote — with 25 in-corpus and 25 off-corpus
# questions embedded by the real all-MiniLM-L6-v2:
#
#     in-corpus   min 0.4564   median 0.5546   max 0.7057
#     off-corpus  max 0.4058   median 0.2368   min 0.1460
#
# The bands separate cleanly, and 0.45 sits in the gap: it keeps 25/25 real
# answers and rejects 25/25 off-topic questions.
#
# It was 0.25, which kept every real answer and rejected only 14 of 25 —
# "what is the capital of France?" came back with five chunks of algebra
# textbook. An earlier measurement had found 0.25 comfortable, but that was
# against 26 chunks of documents written for the test by the same person who
# wrote the questions. A corpus of five thousand chunks always has something
# that clears a low floor; a corpus of twenty-six does not. The old value was
# calibrated on a corpus too small to be wrong.
#
# Being too high is the safer error. A rejected real answer leaves the tutor to
# answer from its own knowledge, which is what it does whenever the curriculum
# is silent. An accepted off-topic passage feeds a student algebra text in
# reply to a question about football.
#
# RELATIVE_CUTOFF answers "given the best hit, which others are worth
# including". It is a ratio, so it adapts to whatever distribution the model
# produces instead of trusting a constant nobody measured — and it prunes hard
# when there is a clear winner while staying lenient when everything is
# marginal, which is the behaviour you want in both cases.
MIN_SCORE       = 0.45  # cosine floor (0.0–1.0); below this, nothing is relevant
RELATIVE_CUTOFF = 0.6   # keep dense hits scoring at least this fraction of the best
# How much of the conversation joins the query, so follow-ups like "why?" are
# retrieved against what is being discussed rather than against three words.
CONTEXT_TURNS = 2
CONTEXT_CHARS = 200
# Earlier messages join the query only when the new one leans on them: it is
# this short, or it contains a word that points back at something already said.
# Anything longer and self-contained is searched alone (see
# build_retrieval_query for why).
FOLLOW_UP_MAX_TOKENS = 3
FOLLOW_UP_WORDS = frozenset({
    "it", "its", "that", "this", "these", "those", "they", "them", "their",
    "one", "ones", "again", "another", "else", "example", "examples", "same",
    "more", "next", "previous",
    # Not following what was just said: "I don't understand" is 4 tokens with
    # no other referring word, and it is what a lost student types most.
    "understand", "confused",
})
# Above this many chunks, swap exact search for approximate IVF. Raised from
# 1000: at that size nlist = min(100, n // 10) gave 100 centroids over 1000
# vectors, about 10 training points each, far below what FAISS wants — it warns
# and clusters badly. 20k vectors flat is ~30 MB and searches in milliseconds,
# so staying exact for longer costs little and can only improve recall.
IVF_THRESHOLD = 20_000

# ── Embedding model ───────────────────────────────────────────────────────────
# Swappable, but a swap invalidates every persisted index — see is_index_stale.
EMBED_MODEL = os.getenv("RAG_EMBED_MODEL", "all-MiniLM-L6-v2")

# all-MiniLM-L6-v2's width. Only a fallback for reporting before a model has
# been loaded: the real dimension is asked of the model, never assumed.
DEFAULT_DIMENSION = 384

# One model per name, shared by every index in the process. Embedders are
# stateless and large, so thirty corpora should not mean thirty copies in RAM.
_EMBEDDERS = {}


def get_shared_embedder(model_name=None):
    name = model_name or EMBED_MODEL
    if name not in _EMBEDDERS:
        from sentence_transformers import SentenceTransformer

        # Hub kernels are off: transformers 5.25+ would otherwise download
        # extra code from the Hub for the embedder's layers on a GPU.
        _EMBEDDERS[name] = SentenceTransformer(name, model_kwargs={"use_kernels": False})
    return _EMBEDDERS[name]

# ── Default persistence paths ─────────────────────────────────────────────────
# These configure the default instance. A non-default RagIndex derives its own
# paths from its curriculum directory.
_BASE      = os.path.dirname(os.path.abspath(__file__))


def sidecar_path_for(index_path):
    """Metadata path for *index_path*.

    splitext, not str.replace: replace substitutes every occurrence, so
    RAG_INDEX_PATH=/srv/.faiss-data/c.faiss used to resolve into a directory
    named _docs.json-data that does not exist, and any path without a .faiss
    extension produced a sidecar path equal to the index path, so the two
    writes silently destroyed each other.
    """
    return os.path.splitext(index_path)[0] + "_docs.json"


INDEX_PATH = os.getenv("RAG_INDEX_PATH", os.path.join(_BASE, "curriculum.faiss"))
DOCS_PATH  = sidecar_path_for(INDEX_PATH)


class IndexUnusable(RuntimeError):
    """A persisted index cannot be trusted and must be rebuilt.

    Never fatal. Every raise site is paired with a rebuild — the cache is an
    optimisation, and a corrupt one costs time, not correctness.
    """


# ─────────────────────────────────────────────────────────────────────────────
# Chunking — pure, stateless, shared by every index
# ─────────────────────────────────────────────────────────────────────────────

def _split(text, size, overlap):
    """Sentence-boundary-aware split with overlap. Returns a list of strings."""
    sentences = re.split(r'(?<=[.!?])\s+|\n{2,}', text.strip())
    sentences = [s.strip() for s in sentences if s.strip()]

    pieces = []
    current = ""

    for sentence in sentences:
        # Sentence alone exceeds chunk size — flush buffer then hard-split it
        if len(sentence) > size:
            if current:
                pieces.append(current)
                # No overlap carried here on purpose: the hard-split below
                # iterates `sentence`, not `current`, and sets `current` itself
                # afterwards. An assignment here would be a dead store.
            for i in range(0, len(sentence), size - overlap):
                piece = sentence[i:i + size]
                if piece.strip():
                    pieces.append(piece)
            current = sentence[-overlap:]
            continue

        candidate = (current + " " + sentence).strip() if current else sentence
        if len(candidate) > size and current:
            pieces.append(current)
            overlap_tail = current[-overlap:] if len(current) > overlap else current
            current = (overlap_tail + " " + sentence).strip()
        else:
            current = candidate

    # A trailing buffer that the previous piece already ends with adds nothing.
    # The hard-split branch leaves `current` holding the tail of the sentence it
    # just emitted, so a long sentence used to produce a final chunk that was
    # pure duplicate — competing for a retrieval slot while carrying no text
    # the ranked chunk above it did not already have.
    if current and not (pieces and pieces[-1].endswith(current)):
        pieces.append(current)
    return pieces


def chunk_text(text, source, prefix="", start_idx=0):
    """
    Split text into sentence-boundary-aware chunks with overlap.
    Returns list of {"text": str, "source": str, "chunk_idx": int}.

    *prefix* is repeated at the head of every chunk — the enclosing heading
    path, for formats that have one. It is charged against the chunk budget so
    a prefixed chunk still respects CHUNK_SIZE, and with the default empty
    prefix the arithmetic is exactly what it was before prefixes existed.

    *start_idx* continues the numbering from an earlier call. A markdown file
    is chunked one section at a time, and (source, chunk_idx) has to stay
    unique within a document: build_rag_system_message deduplicates on that
    pair, so four sections each starting again at 0 would look like the same
    chunk four times and three of them would be dropped before reaching the
    model.
    """
    budget = max(CHUNK_SIZE - len(prefix), MIN_CHUNK_BUDGET)
    overlap = min(CHUNK_OVERLAP, budget // 2)

    return [
        {"text": prefix + piece, "source": source, "chunk_idx": start_idx + idx}
        for idx, piece in enumerate(_split(text, budget, overlap))
    ]


def _rel_source(file_path, curriculum_root):
    """Return file_path relative to curriculum_root as the source label."""
    try:
        return os.path.relpath(file_path, curriculum_root)
    except ValueError:
        return os.path.basename(file_path)


# ─────────────────────────────────────────────────────────────────────────────
# Extractors — file on disk to text, one per format
#
# Each returns a list of (text, source_suffix) pairs. Only JSON returns more
# than one: it holds several records per file and each earns its own label.
# ─────────────────────────────────────────────────────────────────────────────

def _read_text(filepath):
    """UTF-8, falling back to latin-1 rather than losing the file."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return f.read()
    except UnicodeDecodeError:
        with open(filepath, "r", encoding="latin-1") as f:
            return f.read()


_FENCED = re.compile(r'^[ \t]*```[^\n]*\n(.*?)^[ \t]*```[ \t]*$\n?', re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r'`([^`\n]+)`')
_HEADING = re.compile(r'^(#{1,6})\s+(.*?)\s*#*$')
_PLACEHOLDER = re.compile('\x00CODE(\\d+)\x00')

HEADING_SEPARATOR = " > "


def _stash_code(content):
    """Replace code with placeholders, returning (content, stash).

    Two reasons this happens before anything else touches the text.

    The emphasis rule rewrites paired asterisks, and code is full of them —
    `a * b * c` would come out as `a b c`, and `**kwargs` would lose its stars.

    Section splitting reads lines beginning with # as headings, and a Python
    comment inside a fenced block looks exactly like one. Collapsing each block
    to a single placeholder line keeps the two from being confused.
    """
    stash = []

    def keep(match):
        stash.append(match.group(1))
        return f"\x00CODE{len(stash) - 1}\x00"

    content = _FENCED.sub(keep, content)
    content = _INLINE_CODE.sub(keep, content)
    return content, stash


def _restore_code(content, stash):
    return _PLACEHOLDER.sub(lambda m: stash[int(m.group(1))], content)


def strip_markdown(content):
    """Reduce markdown to the prose underneath it, keeping the code.

    Code used to be deleted outright — every fenced block and every inline
    span. For a technical curriculum that removes the most retrieval-worthy
    content on the page: a lesson on loops reached the embedder with both its
    programs gone, and prose collapsed into "If , then the expression
    evaluates to 13". The fences are markup; what they wrap is the lesson.

    The old pattern also mispaired. `{1,3}[\\s\\S]*?`{1,3} let a single-backtick
    span close against a fence opener and swallow everything between them.
    """
    content, stash = _stash_code(content)
    content = _strip_inline_markup(content)
    content = re.sub(r'^#{1,6}\s+', '', content, flags=re.MULTILINE)
    return _restore_code(content, stash)


def _strip_inline_markup(content):
    """Images, links and emphasis. Headings are left for section splitting."""
    content = re.sub(r'!\[.*?\]\(.*?\)', '', content)
    content = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', content)
    content = re.sub(r'[*_]{1,2}([^*_\n]+)[*_]{1,2}', r'\1', content)
    return content


def split_markdown_sections(content):
    """Split markdown into (heading_path, body) pairs, in document order.

    The heading path is the trail of enclosing headings, so a chunk from the
    middle of a document carries "Loops in Python > While loops" rather than
    arriving with no indication of what it is about. Headings used to be
    stripped to bare text and left inline, which meant only the chunk that
    happened to contain the heading line knew anything about its section.

    Text before the first heading gets an empty path.
    """
    stack = []
    body = []
    sections = []

    def flush():
        text = "\n".join(body).strip()
        if text:
            sections.append((HEADING_SEPARATOR.join(title for _, title in stack), text))
        body.clear()

    for line in content.splitlines():
        heading = _HEADING.match(line)
        if heading:
            flush()
            level = len(heading.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading.group(2).strip()))
        else:
            body.append(line)

    flush()
    return sections


def _extract_txt(filepath):
    return [(_read_text(filepath), "", "")]


def _extract_md(filepath):
    """One piece per section, each prefixed with its heading path.

    Code is stashed before section splitting and restored afterwards, so a
    Python comment inside a fenced block is never mistaken for a heading.
    """
    content, stash = _stash_code(_read_text(filepath))
    content = _strip_inline_markup(content)

    return [
        (_restore_code(body, stash), "", f"{path}\n" if path else "")
        for path, body in split_markdown_sections(content)
    ]


def _extract_pdf(filepath):
    from pypdf import PdfReader

    reader = PdfReader(filepath)
    # Joined with a blank line, not with nothing. An empty separator fused the
    # last word of each page onto the first word of the next, inventing a token
    # that appears nowhere in the document, once per page boundary.
    text = "\n\n".join(page.extract_text() or "" for page in reader.pages)
    return [(text, "", "")]


def _extract_docx(filepath):
    try:
        import docx as _docx
    except ImportError:
        # python-docx is optional. Returning nothing keeps this a quiet no-op
        # rather than a per-file error for a format we simply cannot read here.
        return []
    document = _docx.Document(filepath)
    return [("\n".join(p.text for p in document.paragraphs if p.text.strip()), "", "")]


def _json_content(content):
    """A record's text as one string, or None when it is not text.

    A string is taken as is. A list of strings is a record written as
    paragraphs, so it is joined with a blank line. Anything else - a number,
    a nested object, a list holding either - is not curriculum text, and
    guessing at it would index the wrong thing or fail downstream.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(part, str) for part in content):
        return "\n\n".join(content)
    return None


def _extract_json(filepath):
    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)

    items = data if isinstance(data, list) else [data]
    pieces = []
    for item in items:
        if not (isinstance(item, dict) and item.get("content")):
            continue
        title = item.get("title", os.path.basename(filepath))
        text = _json_content(item["content"])
        if text is None:
            logger.warning(
                "Skipping record %r in %s: content is %s, not text",
                title, filepath, type(item["content"]).__name__,
            )
            continue
        if not text.strip():
            continue
        pieces.append((text, f"/{title}", ""))
    return pieces


EXTRACTORS = {
    ".txt": _extract_txt,
    ".md": _extract_md,
    ".pdf": _extract_pdf,
    ".docx": _extract_docx,
    ".json": _extract_json,
}


# Below this many characters, a file has not really been read. Calibrated on
# the case that prompted it: a two-page image-only PDF that yielded 174
# characters of page headers and nothing else. Prose of any substance clears
# this comfortably — a single paragraph is usually 300-600.
THIN_EXTRACTION_CHARS = 200


def extracted_length(pieces):
    """Total characters an extractor produced for one file."""
    return sum(len(text.strip()) for text, _suffix, _prefix in pieces if text)


def report_thin_extraction(filepath, pieces, floor=THIN_EXTRACTION_CHARS):
    """Warn when a file was accepted but yielded no usable text.

    There is no OCR here, so a scanned PDF extracts to its page headers and
    nothing else: it uploads cleanly, appears in the curriculum library, and is
    absent from retrieval, with nothing anywhere saying so. A district scanning
    textbook pages hits this on the first upload, and today it is
    indistinguishable from success.

    Two cases, deliberately distinguished. Nothing at all is usually an empty
    or wrong-format file. A little, but not enough, is the scanned-document
    case and the one worth naming, because the file looks fine to whoever
    uploaded it.

    Returns the character count so callers can act on it; the warning is a log
    line because the alternative — refusing the upload — would reject
    legitimately short files, and surfacing it in the dashboard is UI work that
    belongs with the dashboard.
    """
    total = extracted_length(pieces)
    name = os.path.basename(filepath)
    if total == 0:
        logger.warning("%s: no text extracted - nothing from this file is searchable", name)
    elif total < floor:
        logger.warning(
            "%s: only %s characters extracted, below %s. If this is a scanned "
            "or image-only document, its contents are not searchable - there "
            "is no OCR step.",
            name, total, floor,
        )
    return total


# ─────────────────────────────────────────────────────────────────────────────
# Sparse retrieval
#
# Dense embeddings compress rare terms badly. A student asking about "the
# discriminant" or "chloroplast" or "**kwargs" is asking a lexical question,
# and MiniLM's similarity space is at its weakest exactly there — the term that
# makes the question specific is the term the model is least sure about.
#
# BM25 is term-frequency arithmetic over documents already in memory. It needs
# no model and no new dependency, which is also why — unlike the dense leg —
# every line of it is testable on the core install.
# ─────────────────────────────────────────────────────────────────────────────

_TOKEN = re.compile(r"[a-z0-9]+")

BM25_K1 = 1.5   # term-frequency saturation: how fast repetition stops helping
BM25_B  = 0.75  # length normalisation: how much a long chunk is penalised
RRF_K   = 60    # rank-fusion damping, the value the original RRF paper used


def tokenize(text):
    """Lowercase alphanumeric runs. No stoplist — IDF handles common words."""
    return _TOKEN.findall(text.lower())


class BM25:
    """Okapi BM25 over a list of chunk dicts."""

    def __init__(self, documents):
        self.doc_count = len(documents)
        self.lengths = []
        self.postings = {}   # term -> [(document index, term frequency)]
        self.doc_freq = {}

        for index, document in enumerate(documents):
            counts = {}
            tokens = tokenize(document.get("text", ""))
            for token in tokens:
                counts[token] = counts.get(token, 0) + 1
            self.lengths.append(len(tokens))
            for term, frequency in counts.items():
                self.postings.setdefault(term, []).append((index, frequency))
                self.doc_freq[term] = self.doc_freq.get(term, 0) + 1

        self.avg_length = (sum(self.lengths) / self.doc_count) if self.doc_count else 0.0

    def idf(self, term):
        """Rarer terms weigh more. Absent terms weigh nothing."""
        df = self.doc_freq.get(term, 0)
        if not df:
            return 0.0
        return math.log(1 + (self.doc_count - df + 0.5) / (df + 0.5))

    def search(self, query, limit):
        """Return [(document index, score)], best first, score > 0 only.

        A query sharing no term with the corpus scores nothing at all, which is
        what lets an off-topic question come back empty rather than dragging up
        whatever happened to be nearest.
        """
        if not self.doc_count or not self.avg_length:
            return []

        scores = {}
        for term in set(tokenize(query)):
            postings = self.postings.get(term)
            if not postings:
                continue
            weight = self.idf(term)
            for index, frequency in postings:
                norm = 1 - BM25_B + BM25_B * self.lengths[index] / self.avg_length
                scores[index] = scores.get(index, 0.0) + (
                    weight * frequency * (BM25_K1 + 1) / (frequency + BM25_K1 * norm)
                )

        ranked = sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))
        return ranked[:limit]


def leans_on_earlier_turns(message):
    """True when *message* only makes sense alongside what came before.

    A deliberately simple test of form: at most FOLLOW_UP_MAX_TOKENS tokens, or
    any token that is one of FOLLOW_UP_WORDS. An empty message has no tokens and
    so counts, which keeps returning the context for it.
    """
    tokens = tokenize(message or "")
    return len(tokens) <= FOLLOW_UP_MAX_TOKENS or any(
        token in FOLLOW_UP_WORDS for token in tokens
    )


def build_retrieval_query(message, previous_turns=(), turns=CONTEXT_TURNS,
                          max_chars=CONTEXT_CHARS):
    """Compose the text to embed for retrieval, given what came before.

    A tutoring conversation is mostly turns that mean nothing on their own.
    "Why?", "can you explain that again", "what about the second one" — embedded
    verbatim these retrieve noise, and the tutor answers the follow-up with
    curriculum context drawn from whatever those three words happened to be
    near. In a multi-turn tutor that is the most-travelled path in the product,
    so it was also the largest single gap in retrieval quality.

    Recent turns are prepended and bounded rather than blended, and only when
    the message leans on them (see leans_on_earlier_turns). A self-contained
    message is searched alone: an earlier on-topic turn must not carry an
    off-topic question ("what is the capital of France") past the relevance
    floor, and a student who switches topic should not get the new question
    blended with the old one. The bound keeps the context from swamping a
    follow-up that does lean on it: a couple of hundred characters against a
    short message leaves the message in the mix, while "why?" gets almost all
    its meaning from the context, which is exactly the intended asymmetry.

    The rule is a deliberately simple test of form, with known misses: "what
    about at night" is 4 tokens with no referring word, so it is searched alone
    even though it is a follow-up.

    *previous_turns* is what the student actually typed, oldest first, without
    the current message. Deciding which turns those are belongs to the caller —
    this module has no opinion about personas or bootstrap scaffolding.
    """
    message = (message or "").strip()
    recent = [turn.strip() for turn in previous_turns if turn and turn.strip()][-turns:]
    if not recent or not leans_on_earlier_turns(message):
        return message

    context = " ".join(recent)
    if len(context) > max_chars:
        # Keep the tail: the most recent context is the most relevant.
        context = context[-max_chars:]
    return f"{context} {message}".strip()


def prune_to_best(scored, ratio=RELATIVE_CUTOFF):
    """Drop entries scoring far below the best one.

    A fixed similarity floor is a magic constant calibrated against nothing,
    and on MiniLM 0.25 sits low enough in the noise band that it filters almost
    nothing — the system effectively always returned its full top-k, off-topic
    passages included. A ratio needs no calibration: it asks whether a
    candidate is competitive with the winner rather than whether it clears a
    number somebody guessed.

    The behaviour it produces is the useful one in both directions. When there
    is a clear winner it prunes hard, so a strong match is not padded out with
    weak ones. When everything is marginal the threshold falls with it, so a
    genuinely difficult question still gets its several plausible passages.

    *scored* is [(key, score)], best first. Non-positive best scores are left
    alone: a ratio of a negative number does not mean anything.
    """
    if not scored:
        return []
    best = scored[0][1]
    if best <= 0:
        return scored
    threshold = best * ratio
    return [entry for entry in scored if entry[1] >= threshold]


def reciprocal_rank_fusion(rankings, k=RRF_K):
    """Combine ranked lists of document indices into one ordering.

    Fuses on rank, not score, deliberately. Cosine similarity and BM25 live on
    different scales with different distributions, and mapping them onto a
    common scale means knowing both — which changes with every corpus and every
    model. Ranks are comparable by construction, and a document both rankers
    like beats one that only a single ranker put first.

    Returns [(document index, fused score)], best first.
    """
    fused = {}
    for ranking in rankings:
        for rank, index in enumerate(ranking):
            fused[index] = fused.get(index, 0.0) + 1.0 / (k + rank + 1)
    return sorted(fused.items(), key=lambda pair: (-pair[1], pair[0]))


def display_source(chunk):
    """The label shown to the model: the file's name, not the folders around it.

    The folders (baseline/, sections/<id>/) mean nothing to a student. A chunk's
    ``file`` is its path relative to the index root with "/" separators; its
    ``source`` is that same path (platform separators) plus an optional
    "/<title>" suffix. The two agree in length up to the suffix, so the
    directory prefix is cut by length and works for "/" and "\\" alike. JSON
    titles survive. A chunk with no ``file`` shows its source as stored.
    """
    source = chunk["source"]
    file = chunk.get("file")
    if not file:
        return source
    return source[len(file) - len(file.rsplit("/", 1)[-1]):]


def build_rag_system_message(chunks):
    """Format retrieved chunks as a system-message string with source attribution."""
    if not chunks:
        return ""
    lines = ["[Curriculum Context]"]
    seen = set()
    for c in chunks:
        key = (c["source"], c["chunk_idx"])
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"\n[Source: {display_source(c)}, chunk {c['chunk_idx']}]")
        lines.append(c["text"])
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# The index
# ─────────────────────────────────────────────────────────────────────────────

class RagIndex:
    """One curriculum corpus: its chunks, its vectors, and where they persist."""

    def __init__(self, curriculum_path=None, index_path=None, docs_path=None,
                 embed_model=None):
        self.curriculum_path = curriculum_path
        self.embed_model = embed_model or EMBED_MODEL

        # Asked of the model on first use, or read back from the sidecar.
        # Never assumed: a wrong width is the one mistake FAISS cannot detect
        # for you if the numbers happen to agree.
        self.dimension = None

        if index_path is None:
            # A derived path must sit *beside* the corpus, never inside it:
            # is_index_stale walks the corpus tree, so an index stored within
            # it would be newer than itself and stale on every single check.
            index_path = (
                INDEX_PATH if curriculum_path is None
                else os.path.normpath(curriculum_path) + ".faiss"
            )
        self.index_path = index_path
        self.docs_path = docs_path or sidecar_path_for(index_path)

        # list of {"text": str, "source": str, "chunk_idx": int, "file": str}
        self.documents = []

        # Built on first use rather than at construction — see the module docstring.
        self.embedder = None
        self.index = None

        # Sparse index, rebuilt lazily whenever the corpus changes.
        self._bm25 = None

        # Manifest of the corpus this index currently holds, or None when
        # nothing is loaded. Comparing it against a fresh scan is what makes a
        # repeat load cheap and a changed corpus visible.
        self._loaded_manifest = None

        # Two locks, for two jobs. _build_lock serialises ensure_curriculum_loaded
        # (loading from disk and rebuilding), which can take most of a minute.
        # _swap_lock is held only while the served corpus is replaced and while
        # retrieve reads it, so a rebuild never makes a search wait for the build.
        # Plain Locks: nothing that runs under either takes the same one again.
        self._build_lock = threading.Lock()
        self._swap_lock = threading.Lock()

    # ── Lazily built singletons ──────────────────────────────────────────────

    def get_embedder(self):
        """The sentence-transformers model, shared across indexes by name."""
        if self.embedder is None:
            self.embedder = get_shared_embedder(self.embed_model)
        return self.embedder

    def get_dimension(self):
        """Vector width, asked of the model rather than hardcoded.

        384 was written into the module as a constant beside a model name.
        Changing the model then produced an index of the wrong width — and if
        the replacement happened to be 384-wide too, nothing raised at all: the
        cache loaded, queries embedded, and every answer was drawn from vectors
        that meant something else.
        """
        if self.dimension is None:
            self.dimension = self.get_embedder().get_sentence_embedding_dimension()
        return self.dimension

    def get_index(self):
        """The FAISS index, created once per index."""
        if self.index is None:
            import faiss

            # Inner product == cosine once vectors are L2-normalised.
            self.index = faiss.IndexFlatIP(self.get_dimension())
        return self.index

    # ── Index management ─────────────────────────────────────────────────────

    def add_documents(self, chunk_dicts):
        """Embed chunks, L2-normalise, and add to FAISS index."""
        import faiss

        if not chunk_dicts:
            return
        texts = [c["text"] for c in chunk_dicts]
        vecs = self.get_embedder().encode(texts, convert_to_numpy=True).astype("float32")
        faiss.normalize_L2(vecs)
        self.get_index().add(vecs)
        self.documents.extend(chunk_dicts)
        self._bm25 = None   # the corpus changed; term statistics with it

    @property
    def ntotal(self):
        """Vectors held, without forcing an index (hence a model) into being."""
        return 0 if self.index is None else self.index.ntotal

    def _sidecar_payload(self, manifest):
        """The metadata written beside the vectors."""
        return {
            "version": SIDECAR_VERSION,
            "ntotal": self.ntotal,
            "embed_model": self.embed_model,
            "dimension": self.dimension,
            "corpus": self._corpus_key(self.curriculum_path),
            "manifest": manifest,
            "documents": self.documents,
        }

    def _write_sidecar(self, payload):
        """Write the sidecar atomically.

        Written to a temporary file and renamed, because os.replace is atomic
        on both POSIX and Windows. Without it, two workers rebuilding at once —
        or a crash mid-write — leave a half-written file that parses to
        nothing useful.
        """
        tmp = self.docs_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, self.docs_path)

    def _read_sidecar(self):
        try:
            with open(self.docs_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except FileNotFoundError as exc:
            raise IndexUnusable("metadata sidecar is missing") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            # Also the path a pre-JSON pickle sidecar takes, if one is still
            # sitting on disk under the old name.
            raise IndexUnusable(f"metadata sidecar is unreadable: {exc}") from exc

        if not isinstance(payload, dict) or payload.get("version") != SIDECAR_VERSION:
            raise IndexUnusable(
                f"metadata sidecar version {payload.get('version') if isinstance(payload, dict) else '?'} "
                f"is not {SIDECAR_VERSION}"
            )
        return payload

    def save_index(self, manifest=None):
        """Persist FAISS index and document metadata to disk.

        Vectors first, metadata last. The sidecar is the commit record: if it
        is absent or disagrees with the vectors, load_index refuses and the
        corpus is rebuilt. That is what makes a crash between the two writes
        cost a rebuild rather than silently misattributing chunks.
        """
        import faiss

        payload = self._sidecar_payload(manifest if manifest is not None else {})
        # A per-course index lives in a directory nobody has had to create yet.
        folder = os.path.dirname(self.index_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        # An empty corpus has no vectors to write, and building an index for it
        # would mean downloading a model to describe nothing.
        if self.index is not None:
            faiss.write_index(self.index, self.index_path)
        self._write_sidecar(payload)
        logger.info("Index saved: %s vectors -> %s", payload["ntotal"], self.index_path)

    def load_index(self):
        """Load FAISS index and document metadata from disk.

        Raises IndexUnusable rather than loading a mismatched pair. retrieve()
        looks documents up by the position FAISS returns, so an index and a
        sidecar describing different corpora do not error — they answer with
        the wrong text under the wrong source, which is worse.
        """
        import faiss

        payload = self._read_sidecar()

        recorded_model = payload.get("embed_model")
        if recorded_model != self.embed_model:
            raise IndexUnusable(
                f"index was built with {recorded_model!r}, this process uses "
                f"{self.embed_model!r}"
            )

        documents = payload["documents"]
        if payload["ntotal"] == 0:
            # Nothing was indexed, so there is no vector file to read.
            with self._swap_lock:
                self.index = None
                self.documents = []
                self._bm25 = None
            logger.info("Index loaded from disk: empty corpus")
            return

        try:
            index = faiss.read_index(self.index_path)
        except Exception as exc:
            raise IndexUnusable(f"vector index is unreadable: {exc}") from exc

        if index.ntotal != payload["ntotal"]:
            raise IndexUnusable(
                f"vector count {index.ntotal} does not match the recorded {payload['ntotal']}"
            )
        if len(documents) != index.ntotal:
            raise IndexUnusable(
                f"{len(documents)} documents against {index.ntotal} vectors"
            )

        # Taken from the file, so reopening an index never has to load a model
        # just to learn how wide its vectors are.
        dimension = payload.get("dimension") or index.d
        with self._swap_lock:
            self.index = index
            self.documents = documents
            self._bm25 = None
            self.dimension = dimension
        logger.info("Index loaded from disk: %s vectors", index.ntotal)

    # ── Corpus fingerprinting ────────────────────────────────────────────────

    @staticmethod
    def _corpus_key(curriculum_path):
        """Stable identity for a corpus directory."""
        if not curriculum_path:
            return None
        return os.path.normcase(os.path.abspath(curriculum_path))

    @staticmethod
    def scan_manifest(curriculum_path):
        """Describe every file under *curriculum_path* as {relpath: [mtime, size]}.

        Separators are normalised to "/" so a manifest written on Windows
        compares equal to the same corpus read on Linux.
        """
        manifest = {}
        for root, _dirs, files in os.walk(curriculum_path):
            for fname in files:
                # Dotfiles are never indexed. The library writes uploads to a
                # ".upload-*.part" file first, and counting one would make the
                # corpus look changed to every other process while it exists.
                if fname.startswith("."):
                    continue
                full = os.path.join(root, fname)
                try:
                    stat = os.stat(full)
                except OSError:
                    # Vanished between listing and stat; the next scan settles it.
                    continue
                rel = os.path.relpath(full, curriculum_path).replace(os.sep, "/")
                manifest[rel] = [stat.st_mtime, stat.st_size]
        return manifest

    def _saved_fingerprint(self):
        """(corpus key, manifest) recorded in the sidecar, or (None, None).

        The sidecar alone is consulted: it is the commit record, and an empty
        corpus legitimately has no vector file beside it.
        """
        try:
            payload = self._read_sidecar()
        except IndexUnusable:
            return None, None
        if payload.get("embed_model") != self.embed_model:
            return None, None
        return payload.get("corpus"), payload.get("manifest")

    def is_index_stale(self, curriculum_path, manifest=None):
        """Return True unless the saved index describes exactly this corpus.

        Compares a manifest of every file, not mtimes against the index. The
        old check asked "is any file newer than the index", which cannot express
        a file that no longer exists — so deleting curriculum through the
        dashboard left its chunks being retrieved and quoted to students
        forever, across restarts, with no way to stop it short of deleting the
        index by hand.

        A set comparison catches all three cases: added, modified, and removed.
        """
        saved_corpus, saved_manifest = self._saved_fingerprint()
        if saved_manifest is None:
            return True
        if saved_corpus != self._corpus_key(curriculum_path):
            return True
        if manifest is None:
            manifest = self.scan_manifest(curriculum_path)
        return saved_manifest != manifest

    def _maybe_upgrade_to_ivf(self):
        """If corpus exceeds IVF_THRESHOLD, replace flat index with approximate IVF."""
        # Nothing indexed: no index to upgrade, and no reason to load a model —
        # or, since the guard precedes the import, to require faiss at all.
        if self.index is None:
            return

        import faiss

        index = self.index
        n = index.ntotal
        if n < IVF_THRESHOLD or isinstance(index, faiss.IndexIVFFlat):
            return
        logger.info("%s vectors - upgrading to approximate IVF index", n)
        all_vecs = index.reconstruct_n(0, n)
        nlist = min(100, n // 10)
        width = self.get_dimension()
        quantiser = faiss.IndexFlatIP(width)
        ivf = faiss.IndexIVFFlat(quantiser, width, nlist, faiss.METRIC_INNER_PRODUCT)
        ivf.train(all_vecs)
        ivf.add(all_vecs)
        ivf.nprobe = 10
        self.index = ivf
        logger.info("IVF index ready (nlist=%s, nprobe=10)", nlist)

    def ensure_curriculum_loaded(self, curriculum_path=None):
        """Make this index reflect the corpus on disk, right now.

        Re-checks on every call rather than latching after the first. The latch
        it replaces had two problems. It was set *before* indexing ran, on the
        reasoning that this prevented re-entry on error — so a single
        unreadable PDF left the process serving a half-built index for its
        entire lifetime, silently and with no log line. And because it never
        cleared, a curriculum change could not take effect without a restart,
        which is the other half of why deleted content kept being served.

        The cost of re-checking is one os.walk plus a stat per file. This runs
        when a chat session opens, not per message, so that is not a hot path.

        The whole body runs under _build_lock, so two callers never build at
        once: the second waits, then finds the manifest current and returns.
        The slow rebuild is normally done by the upload and delete views, so
        the staff member who changed the curriculum waits for it; opening a
        session is the fallback that catches a restart or a failed rebuild.
        """
        with self._build_lock:
            curriculum_path = curriculum_path or self.curriculum_path
            self.curriculum_path = curriculum_path

            if not curriculum_path or not os.path.exists(curriculum_path):
                logger.info("No curriculum folder found; skipping")
                return

            current = self.scan_manifest(curriculum_path)

            # Already serving exactly this corpus — nothing to do.
            if self._loaded_manifest == current and self.documents:
                return

            if not self.is_index_stale(curriculum_path, current):
                try:
                    self.load_index()
                    self._loaded_manifest = current
                    return
                except IndexUnusable as exc:
                    logger.warning("Cached index rejected (%s) - rebuilding", exc)

            logger.info("Curriculum changed or unindexed - rebuilding from %s", curriculum_path)
            self._rebuild(curriculum_path, current)

    def is_loaded(self):
        """True once this process holds a corpus for this index.

        A rebuild in progress still counts: the previous corpus keeps being
        served until the new one is swapped in. False at first use, and again
        after a rebuild failed and left nothing.
        """
        return self._loaded_manifest is not None or bool(self.documents)

    def invalidate(self):
        """Forget what is loaded, so the next load re-reads the corpus.

        Called when curriculum is uploaded or deleted. Strictly this is belt
        and braces — ensure_curriculum_loaded re-scans anyway — but it makes
        the coupling between the dashboard and the index explicit rather than
        incidental.

        Note the scope: this clears *this process*. Under multiple gunicorn
        workers, the others pick the change up at their next session start.
        """
        self._loaded_manifest = None

    def _rebuild(self, curriculum_path, manifest=None):
        """Index the corpus from scratch and persist the result.

        Resetting documents and index first is what evicts deleted content:
        chunks are not removed one by one, the corpus is simply re-read, and
        anything no longer on disk is no longer in it. That is deliberately
        the dumb approach. Incremental removal means FAISS remove_ids, which
        compacts and renumbers a flat index while `documents` is a parallel
        Python list — and a desync there does not raise, it answers with the
        wrong text under the wrong source. Rebuilding a pilot corpus takes
        seconds and cannot get that wrong.

        The new corpus is built in a scratch RagIndex and swapped in at the
        end, so a search running meanwhile keeps reading the old one whole
        instead of a half-filled list. Callers hold _build_lock.
        """
        if manifest is None:
            manifest = self.scan_manifest(curriculum_path)

        try:
            scratch = RagIndex(
                curriculum_path=curriculum_path,
                index_path=self.index_path,
                docs_path=self.docs_path,
                embed_model=self.embed_model,
            )
            # Shared only if already loaded; the scratch otherwise asks for the
            # shared embedder by name when it first needs one.
            scratch.embedder = self.embedder
            scratch.dimension = self.dimension

            scratch.load_curriculum_folder(curriculum_path)
            # load_files skips a file that fails, which is right for one bad
            # upload. When every supported file fails, though, the cause is
            # almost never the files (the embedder would not load, say), and
            # saving that empty index under the current manifest would make it
            # stick until someone edits a file. Treat it as a failed build so
            # the next session retries.
            if not scratch.documents and any(
                os.path.splitext(path)[1].lower() in EXTRACTORS for path in manifest
            ):
                raise RuntimeError(
                    "Curriculum files were found but none could be indexed; "
                    "not saving an empty index"
                )
            scratch._maybe_upgrade_to_ivf()

            with self._swap_lock:
                self.documents = scratch.documents
                self.index = scratch.index
                if scratch.dimension is not None:
                    self.dimension = scratch.dimension
                self._bm25 = None
            if self.embedder is None:
                self.embedder = scratch.embedder
            # save_index writes what is being served, so it follows the swap.
            self.save_index(manifest)
        except Exception:
            # Per-file failures are absorbed in load_files, so this is the
            # walk, the IVF upgrade or the write failing. Leave the process
            # empty rather than half-built, and unmarked, so the next session
            # retries instead of trusting a corpus that never finished.
            with self._swap_lock:
                self.documents = []
                self.index = None
                self._bm25 = None
            self._loaded_manifest = None
            raise
        self._loaded_manifest = manifest
        logger.info("Curriculum indexed: %s chunks", len(self.documents))

    # ── Retrieval ────────────────────────────────────────────────────────────

    def get_bm25(self):
        """The sparse index, rebuilt whenever the corpus changes."""
        if self._bm25 is None:
            self._bm25 = BM25(self.documents)
        return self._bm25

    def dense_candidates(self, query, limit, min_score=MIN_SCORE, allowed_files=None):
        """Every cosine neighbour that clears the floor, best first.

        Returns [(document index, similarity)]. This is the floored list
        before any relative pruning, because retrieve needs both views of it:
        the pruned list for ranking, and the full set of passages that cleared
        the floor, which is what the sparse leg is allowed to draw from.

        With *allowed_files*, every vector is searched and chunks from other
        files are dropped before the limit and the floor are applied. Filtering
        after a search of *limit* would let strong passages from files the
        caller may not use crowd the allowed ones out of the candidate pool.
        """
        import faiss

        query_vec = self.get_embedder().encode([query], convert_to_numpy=True).astype("float32")
        faiss.normalize_L2(query_vec)
        if allowed_files is None:
            k = min(limit, len(self.documents))
        else:
            k = len(self.documents)
        scores, indices = self.get_index().search(query_vec, k)

        ranked = []
        for score, index in zip(scores[0], indices[0]):
            if index < 0:          # FAISS pads short result sets with -1
                continue
            if allowed_files is not None and (
                self.documents[int(index)].get("file") not in allowed_files
            ):
                continue
            ranked.append((int(index), float(score)))
        if allowed_files is not None:
            ranked = ranked[:limit]

        return [(index, score) for index, score in ranked if score >= min_score]

    def dense_search(self, query, limit, min_score=MIN_SCORE):
        """Cosine nearest neighbours. Returns [(document index, similarity)]."""
        return prune_to_best(self.dense_candidates(query, limit, min_score), RELATIVE_CUTOFF)

    def retrieve(self, query, top_k=TOP_K, min_score=MIN_SCORE, allowed_files=None):
        """
        Return chunk dicts relevant to *query*, best first, each with a score.

        Hybrid: a dense leg for meaning and a sparse leg for words, fused on
        rank. Dense retrieval alone misses exact-term questions — "what is the
        discriminant" turns on one rare word, and that is the word a compressed
        embedding is least sure about. Sparse alone misses paraphrase, which is
        how students actually ask.

        Both legs contribute candidates from a pool wider than top_k, because a
        passage ranked seventh by one ranker and second by the other should be
        able to win, and it cannot if the pool is cut to five first.

        The cosine floor applies to every passage that comes back, not just to
        the dense leg. The sparse leg is restricted to passages that cleared
        the floor, so it can re-rank them, or re-admit one that the relative
        cutoff pruned (an exact-term question), but it can never introduce a
        passage the embedding judged off-topic. Returns an empty list when
        nothing clears the floor.

        The `score` on each chunk is the fused rank value (roughly 0.016 to
        0.033), not a similarity. It orders results and nothing else, so
        nothing downstream should compare it with MIN_SCORE.

        *allowed_files* limits the search to chunks from those files (paths
        relative to the index root, "/" separators); None searches everything.
        The restriction is applied before the candidate limit and the floor,
        so a passage from a file the caller may not use can neither be
        returned nor take a slot from one it may. An empty collection returns
        nothing without embedding the query.
        """
        if allowed_files is not None:
            allowed_files = frozenset(allowed_files)
            if not allowed_files:
                return []
        # Held for the whole search so documents, vectors and term statistics
        # all come from one corpus. A rebuild only takes this lock to swap.
        with self._swap_lock:
            return self._retrieve_locked(query, top_k, min_score, allowed_files)

    def _retrieve_locked(self, query, top_k, min_score, allowed_files=None):
        if not self.documents:
            return []

        pool = max(top_k * CANDIDATE_MULTIPLIER, MIN_CANDIDATES)

        if allowed_files is None:
            floored = self.dense_candidates(query, pool, min_score)
        else:
            floored = self.dense_candidates(query, pool, min_score, allowed_files)
        if not floored:
            # The dense leg decides *whether* the corpus has an answer; the two
            # legs together decide *which* passages. Sparse matching cannot make
            # that first call: "what is the capital of France" shares "of" with
            # the curriculum, and BM25 has no way to know that overlap means
            # nothing. Without this gate, every off-topic question would come
            # back with whatever stopwords it happened to collide with.
            return []

        # The gate alone was not enough. Once one passage cleared the floor,
        # the sparse list was fused in unfiltered, and the remaining slots
        # filled with chunks that only share filler words ("what", "is", "the",
        # "of") with the query. So the floor is carried through: the sparse
        # leg may only rank passages that cleared it. A passage that cleared
        # the floor but fell to the relative cutoff can still come back on a
        # strong keyword match, which is the point of having a sparse leg.
        cleared = {index for index, _ in floored}
        dense = prune_to_best(floored, RELATIVE_CUTOFF)
        # With a file restriction the sparse list is read in full before it is
        # cut to the pool: passages from other files rank in it too, and a
        # short list taken first could be entirely theirs.
        sparse_limit = pool if allowed_files is None else len(self.documents)
        sparse = [
            (index, score)
            for index, score in self.get_bm25().search(query, sparse_limit)
            if index in cleared
        ][:pool]

        fused = reciprocal_rank_fusion(
            [[index for index, _ in dense], [index for index, _ in sparse]]
        )

        results = []
        for index, score in fused[:top_k]:
            # A copy: the stored chunk must not gain a score from being found.
            chunk = dict(self.documents[index])
            chunk["score"] = score
            results.append(chunk)
        return results

    # ── File loaders ─────────────────────────────────────────────────────────
    #
    # Five near-identical functions used to live here, each doing listdir,
    # endswith, open, chunk, add. They are now one walk over a dispatch table:
    # an extractor turns a file into text, and everything after that is shared.
    #
    # An extractor returns a list of (text, source_suffix, chunk_prefix)
    # triples rather than a single string. JSON files hold several records and
    # each deserves its own source label; markdown yields one piece per section
    # and each carries its heading path as a prefix repeated on every chunk.
    #
    # The public load_*_files names are kept as thin wrappers. They are the
    # tested surface, and there was no reason to churn callers or tests to
    # collapse an implementation detail.

    def load_files(self, folder_path, curriculum_root=None, extensions=None):
        """Index every supported file directly inside *folder_path*.

        A file that cannot be read is skipped with a message rather than
        aborting the build. Teachers upload arbitrary PDFs through the
        dashboard, and one encrypted or truncated file used to take the whole
        corpus down with it — which, combined with the load-once latch, left
        the process serving a half-built index until someone restarted it.
        """
        root = curriculum_root or folder_path
        # Sorted for determinism: os.listdir order is not guaranteed, and the
        # order files are read decides the order chunks sit in the index.
        for filename in sorted(os.listdir(folder_path)):
            if filename.startswith("."):
                continue
            extension = os.path.splitext(filename)[1].lower()
            if extensions is not None and extension not in extensions:
                continue
            extract = EXTRACTORS.get(extension)
            if extract is None:
                continue

            filepath = os.path.join(folder_path, filename)
            # The whole per-file body sits inside the try, not only the
            # extractor. A malformed record that survived extraction used to
            # raise in report_thin_extraction, escape _rebuild after it had
            # emptied the index, and fail every new session.
            try:
                pieces = extract(filepath)
                label = _rel_source(filepath, root)
                # The file's path under the index root, "/" on every platform
                # (a file name cannot contain a backslash, so a backslash here is
                # always a Windows separator), so a caller can say which files a
                # search may draw from.
                file_key = label.replace("\\", "/")
                report_thin_extraction(filepath, pieces)
                # Numbering continues per source label, so a markdown file's
                # sections stay distinguishable while a JSON file's records —
                # which each get their own label — each start again at zero.
                next_idx = {}
                for text, suffix, prefix in pieces:
                    if not (text and text.strip()):
                        continue
                    source = label + suffix
                    chunks = chunk_text(text, source, prefix, next_idx.get(source, 0))
                    for chunk in chunks:
                        chunk["file"] = file_key
                    next_idx[source] = next_idx.get(source, 0) + len(chunks)
                    self.add_documents(chunks)
            except Exception as exc:
                logger.warning("Skipping %s: %s: %s", filepath, type(exc).__name__, exc)
                continue

    def load_txt_files(self, folder_path, curriculum_root=None):
        self.load_files(folder_path, curriculum_root, extensions={".txt"})

    def load_pdf_files(self, folder_path, curriculum_root=None):
        self.load_files(folder_path, curriculum_root, extensions={".pdf"})

    def load_md_files(self, folder_path, curriculum_root=None):
        self.load_files(folder_path, curriculum_root, extensions={".md"})

    def load_docx_files(self, folder_path, curriculum_root=None):
        self.load_files(folder_path, curriculum_root, extensions={".docx"})

    def load_json_files(self, folder_path, curriculum_root=None):
        self.load_files(folder_path, curriculum_root, extensions={".json"})

    def load_all_files(self, folder_path, curriculum_root=None):
        """Load every supported file type from a single folder."""
        self.load_files(folder_path, curriculum_root)

    def load_curriculum_folder(self, curriculum_path):
        """Load files from the curriculum root and every subdirectory below it.

        This walks the full tree to match is_index_stale, which uses os.walk. It
        used to descend only one level, so a file nested two deep made the index
        permanently stale — it was newer than the index, but indexing never picked
        it up — and every startup rebuilt the whole corpus.
        """
        for root, _dirs, _files in os.walk(curriculum_path):
            self.load_all_files(root, curriculum_path)


# ─────────────────────────────────────────────────────────────────────────────
# The default instance, and the module-level API that delegates to it
# ─────────────────────────────────────────────────────────────────────────────

default_index = RagIndex()


# ─────────────────────────────────────────────────────────────────────────────
# Per-course indexes
#
# One RagIndex per key (the application uses the course id), each over its own
# folder and persisted under *index_dir*, which must not sit inside any indexed
# folder. A process keeps them in memory until it restarts or the course is
# dropped.
# ─────────────────────────────────────────────────────────────────────────────

_COURSE_INDEXES = {}
_COURSE_INDEXES_LOCK = threading.Lock()


def _course_index_path(key, index_dir):
    return os.path.join(index_dir, f"course_{key}.faiss")


def course_index(key, curriculum_path, index_dir):
    """The shared RagIndex for *key*, created on first use."""
    with _COURSE_INDEXES_LOCK:
        index = _COURSE_INDEXES.get(key)
        if index is None:
            index = RagIndex(
                curriculum_path=curriculum_path,
                index_path=_course_index_path(key, index_dir),
            )
            _COURSE_INDEXES[key] = index
        return index


def drop_course_index(key, index_dir):
    """Forget the index for *key* and delete its files. Missing files are fine."""
    with _COURSE_INDEXES_LOCK:
        index = _COURSE_INDEXES.pop(key, None)
    index_path = _course_index_path(key, index_dir)
    for path in (index_path, sidecar_path_for(index_path)):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def get_embedder():
    return default_index.get_embedder()


def get_index():
    return default_index.get_index()


def add_documents(chunk_dicts):
    return default_index.add_documents(chunk_dicts)


def save_index(manifest=None):
    return default_index.save_index(manifest)


def scan_manifest(curriculum_path):
    return RagIndex.scan_manifest(curriculum_path)


def invalidate():
    return default_index.invalidate()


def load_index():
    return default_index.load_index()


def is_index_stale(curriculum_path):
    return default_index.is_index_stale(curriculum_path)


def _maybe_upgrade_to_ivf():
    return default_index._maybe_upgrade_to_ivf()


def ensure_curriculum_loaded(curriculum_path=None):
    return default_index.ensure_curriculum_loaded(curriculum_path)


def retrieve(query, top_k=TOP_K, min_score=MIN_SCORE, allowed_files=None):
    return default_index.retrieve(
        query, top_k=top_k, min_score=min_score, allowed_files=allowed_files
    )


def load_txt_files(folder_path, curriculum_root=None):
    return default_index.load_txt_files(folder_path, curriculum_root)


def load_pdf_files(folder_path, curriculum_root=None):
    return default_index.load_pdf_files(folder_path, curriculum_root)


def load_md_files(folder_path, curriculum_root=None):
    return default_index.load_md_files(folder_path, curriculum_root)


def load_docx_files(folder_path, curriculum_root=None):
    return default_index.load_docx_files(folder_path, curriculum_root)


def load_json_files(folder_path, curriculum_root=None):
    return default_index.load_json_files(folder_path, curriculum_root)


def load_all_files(folder_path, curriculum_root=None):
    return default_index.load_all_files(folder_path, curriculum_root)


def load_curriculum_folder(curriculum_path):
    return default_index.load_curriculum_folder(curriculum_path)
