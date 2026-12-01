"""Shared plumbing for the rag_eval and rag_check commands.

Underscore-prefixed so Django's command discovery skips it (find_commands
filters names beginning with an underscore).

Both commands need a real embedding model, so both only run where
requirements-llm.txt is installed. Neither is importable-heavy: the import of
rag stays inside the functions, matching the rest of the codebase.
"""

import contextlib
import json
import os
import shutil
import statistics
import tempfile

# Where the checked-in evaluation set lives.
EVAL_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "tests",
    "fixtures",
    "eval",
)
EVAL_CORPUS = os.path.join(EVAL_DIR, "corpus")
EVAL_QUERIES = os.path.join(EVAL_DIR, "queries.json")

# The cosine floor for THIS fixture only. Not a second opinion about
# rag.MIN_SCORE — a different corpus with a different score distribution.
#
# Measured with all-MiniLM-L6-v2 over the labelled set's standalone questions
# (follow-ups carry their meaning in the earlier turn, so they say nothing
# about the floor):
#
#     corpus                     in-corpus min   off-topic max
#     OpenStax, 5,125 chunks            0.4564          0.4058
#     this fixture, 6 documents         0.3019          0.1243
#
# Both floors sit in their own corpus's gap, and neither works on the other.
# rag.MIN_SCORE = 0.45 is correct for a real curriculum and must stay: at 0.25 a
# five-thousand-chunk corpus always has something clearing the floor, which is
# how "what is the capital of France" once came back with algebra. Applied here
# it rejects 6 of 20 in-corpus queries, because six short documents contain
# nothing that resembles an unrelated question — the very property that makes a
# small corpus useless for calibrating the real floor.
#
# So the fixture keeps its own number, and neither one is evidence about the
# other. Its purpose is a fast regression check on ranking and rejection, not a
# claim about retrieval quality on real curricula.
FIXTURE_MIN_SCORE = 0.25


class MissingStackError(RuntimeError):
    """The RAG stack is not installed in this environment."""


def require_stack():
    """Fail with an actionable message rather than a bare ImportError."""
    try:
        import faiss  # noqa: F401
        import sentence_transformers  # noqa: F401
    except ImportError as exc:
        raise MissingStackError(
            f"{exc}\n\n"
            "This command embeds text, so it needs the RAG stack:\n"
            "    pip install -r requirements-llm.txt\n\n"
            "The test suite deliberately runs without it. To exercise this path in "
            "CI, dispatch the 'rag-verify' workflow."
        ) from exc


# The embedder is expensive to construct and stateless across corpora, so one
# is built per process and shared by every throwaway index. Without this, a
# chunk-size sweep would reload the model on every iteration.
_SHARED_EMBEDDER = None


def _shared_embedder(rag):
    global _SHARED_EMBEDDER
    if _SHARED_EMBEDDER is None:
        _SHARED_EMBEDDER = rag.RagIndex().get_embedder()
    return _SHARED_EMBEDDER


@contextlib.contextmanager
def isolated_index(corpus_dir, chunk_size=None, chunk_overlap=None):
    """Build a throwaway index over *corpus_dir*, leaving the real one untouched.

    Yields a RagIndex of its own, so the index the application serves is never
    touched — running this inside a live process cannot corrupt it. Only the
    chunking constants are module-level, and those are saved and restored.

    Tunables (CHUNK_SIZE, TOP_K, MIN_SCORE) stay on the rag module; corpus
    state (documents, index, embedder, paths) lives on the yielded instance.
    """
    import rag

    saved = {name: getattr(rag, name) for name in ("CHUNK_SIZE", "CHUNK_OVERLAP")}
    tmp = tempfile.mkdtemp(prefix="rag-eval-")
    try:
        if chunk_size:
            rag.CHUNK_SIZE = chunk_size
        if chunk_overlap is not None:
            rag.CHUNK_OVERLAP = chunk_overlap

        index = rag.RagIndex(
            curriculum_path=corpus_dir,
            index_path=os.path.join(tmp, "eval.faiss"),
            docs_path=os.path.join(tmp, "eval_docs.json"),
        )
        index.embedder = _shared_embedder(rag)
        index.load_curriculum_folder(corpus_dir)
        yield index
    finally:
        for name, value in saved.items():
            setattr(rag, name, value)
        shutil.rmtree(tmp, ignore_errors=True)


def load_query_set(path=EVAL_QUERIES):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)["queries"]


def _sources_of(hits):
    """Retrieved source labels, deduplicated, in rank order.

    The JSON loader appends '/<title>' to a source, so the document is the part
    before it. Everything else returns the relative path unchanged.
    """
    seen, ordered = set(), []
    for hit in hits:
        doc = hit.get("source", "").split("/")[0]
        if doc not in seen:
            seen.add(doc)
            ordered.append(doc)
    return ordered


def evaluate(rag_module, queries, top_k, min_score=None):
    """Run every query and return per-query rows plus aggregate metrics.

    *min_score* is the cosine floor for the dense leg. None means whatever
    rag.MIN_SCORE is set to, which is calibrated for a real curriculum — pass
    FIXTURE_MIN_SCORE when evaluating the checked-in fixture, or every metric
    reports on a floor the corpus cannot clear.

    A spec may carry "previous", the student's earlier messages oldest first.
    The search text is then composed exactly as the application composes it, so
    a follow-up is measured the way it is served.
    """
    import rag

    kwargs = {} if min_score is None else {"min_score": min_score}
    rows = []
    for spec in queries:
        previous = list(spec.get("previous") or [])
        query_text = rag.build_retrieval_query(spec["query"], previous)
        hits = rag_module.retrieve(query_text, top_k=top_k, **kwargs)
        ranked = _sources_of(hits)
        relevant = set(spec.get("relevant") or [])

        rank = next((i for i, doc in enumerate(ranked) if doc in relevant), None)

        # Of what came back, how much was on topic. Hit rate cannot see padding:
        # one right passage among four wrong ones scores the same as five right
        # ones. Undefined for an unanswerable query, where rejection is the test.
        if not relevant:
            precision = None
        elif not hits:
            precision = 0.0
        else:
            on_topic = sum(
                1 for h in hits if h.get("source", "").split("/")[0] in relevant
            )
            precision = on_topic / len(hits)

        rows.append({
            "query": spec["query"],
            "previous": previous,
            "kind": spec.get("kind", "unspecified"),
            "relevant": sorted(relevant),
            "retrieved": ranked,
            "hit": rank is not None,
            "reciprocal_rank": 1.0 / (rank + 1) if rank is not None else 0.0,
            "precision": precision,
            # Off-topic queries succeed by returning nothing at all.
            "rejected": not hits,
            "scores": [h["score"] for h in hits if "score" in h],
            "relevant_scores": [
                h["score"] for h in hits
                if "score" in h and h.get("source", "").split("/")[0] in relevant
            ],
            "irrelevant_scores": [
                h["score"] for h in hits
                if "score" in h and h.get("source", "").split("/")[0] not in relevant
            ],
        })

    return rows, _aggregate(rows, top_k)


def _mean(values):
    return statistics.fmean(values) if values else None


def _aggregate(rows, top_k):
    answerable = [r for r in rows if r["relevant"]]
    unanswerable = [r for r in rows if not r["relevant"]]

    summary = {
        "top_k": top_k,
        "queries": len(rows),
        "answerable": len(answerable),
        f"hit_rate@{top_k}": _mean([float(r["hit"]) for r in answerable]),
        f"precision@{top_k}": _mean([r["precision"] for r in answerable]),
        "mrr": _mean([r["reciprocal_rank"] for r in answerable]),
        "rejection_accuracy": _mean([float(r["rejected"]) for r in unanswerable]),
        "by_kind": {},
    }

    for kind in sorted({r["kind"] for r in rows}):
        group = [r for r in rows if r["kind"] == kind]
        scored = [r for r in group if r["relevant"]]
        summary["by_kind"][kind] = {
            "queries": len(group),
            "hit_rate": _mean([float(r["hit"]) for r in scored]),
            "precision": _mean([r["precision"] for r in scored]),
            "mrr": _mean([r["reciprocal_rank"] for r in scored]),
            "rejection_accuracy": _mean(
                [float(r["rejected"]) for r in group if not r["relevant"]]
            ),
        }

    # Separation is only meaningful once retrieve() returns scores. Until then
    # every list is empty and this stays None rather than reporting a fake 0.0.
    relevant_scores = [s for r in answerable for s in r["relevant_scores"]]
    irrelevant_scores = [s for r in answerable for s in r["irrelevant_scores"]]
    if relevant_scores and irrelevant_scores:
        summary["score_separation"] = _mean(relevant_scores) - _mean(irrelevant_scores)
        summary["mean_relevant_score"] = _mean(relevant_scores)
        summary["mean_irrelevant_score"] = _mean(irrelevant_scores)
    else:
        summary["score_separation"] = None

    return summary


def format_metric(value):
    return "n/a" if value is None else f"{value:.3f}"
