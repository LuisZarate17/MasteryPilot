"""RAG: chunking, staleness, retrieval and curriculum loading.

None of this needs sentence-transformers, faiss, numpy or pypdf. That is the
point of the lazy-import refactor — rag.py used to build a real embedder and
FAISS index at import time, so `import rag` failed outright on the core
install and none of this logic could be reached at all.

The two functions that genuinely embed or search (add_documents, retrieve's
scoring path) are exercised with a fake index rather than a real one; the
arithmetic under test is the threshold and sentinel handling, not FAISS.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock as mock

from django.test import SimpleTestCase

import rag


def fake_pdf_module(reader):
    """A stand-in for the pypdf package whose PdfReader is *reader*."""
    module = types.ModuleType("pypdf")
    module.PdfReader = reader
    return module


class RagTestCase(SimpleTestCase):
    """rag state lives on a default RagIndex; every test gets a fresh one.

    Swapping the whole instance is why this is four lines rather than the
    six-name save/restore it replaced: paths, documents, embedder and index all
    travel together, so there is nothing left to forget.

    The module-level functions look ``default_index`` up at call time, so
    rebinding it here redirects them without touching any caller.
    """

    def setUp(self):
        self._saved_default = rag.default_index
        rag.default_index = rag.RagIndex()

    def tearDown(self):
        rag.default_index = self._saved_default


class ThinExtractionTests(RagTestCase):
    """A file that ingests as nothing must not look like a successful upload.

    The case this exists for: a two-page image-only PDF extracted to 174
    characters of page headers, produced one chunk, and was silently absent
    from retrieval. There is no OCR, so a district scanning textbook pages
    would hit it immediately, and nothing anywhere said so.
    """

    def pieces(self, text):
        return [(text, "", "")]

    def test_length_sums_every_piece(self):
        pieces = [("aaa", "", ""), ("bbbb", "/title", "heading\n")]

        self.assertEqual(rag.extracted_length(pieces), 7)

    def test_length_ignores_surrounding_whitespace(self):
        self.assertEqual(rag.extracted_length([("  ab  \n", "", "")]), 2)

    def test_an_empty_file_is_reported_as_nothing_extracted(self):
        with self.assertLogs("rag", level="WARNING") as logged:
            total = rag.report_thin_extraction("scan.pdf", self.pieces(""))

        self.assertEqual(total, 0)
        message = " ".join(logged.output)
        self.assertIn("scan.pdf", message)
        self.assertIn("no text extracted", message)

    def test_a_scanned_pdf_is_reported_with_its_character_count(self):
        """174 characters over two pages is the calibration case."""
        with self.assertLogs("rag", level="WARNING") as logged:
            total = rag.report_thin_extraction("scan.pdf", self.pieces("x" * 174))

        self.assertEqual(total, 174)
        message = " ".join(logged.output)
        self.assertIn("174", message)
        self.assertIn("OCR", message)

    def test_a_real_document_is_not_reported(self):
        with self.assertNoLogs("rag", level="WARNING"):
            total = rag.report_thin_extraction("lesson.txt", self.pieces("x" * 900))

        self.assertEqual(total, 900)

    def test_the_floor_is_exclusive(self):
        """Exactly at the floor counts as enough, so the boundary is pinned."""
        with self.assertNoLogs("rag", level="WARNING"):
            rag.report_thin_extraction(
                "edge.txt", self.pieces("x" * rag.THIN_EXTRACTION_CHARS)
            )

    def test_loading_a_thin_file_warns_and_still_indexes_what_it_found(self):
        """The warning is a warning, not a refusal — 174 characters still index."""
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "scan.txt"), "w", encoding="utf-8") as handle:
                handle.write("Page 1 header")

            with self.assertLogs("rag", level="WARNING") as logged:
                rag.default_index.add_documents = lambda chunks: None
                rag.default_index.load_files(tmp)

            self.assertIn("scan.txt", " ".join(logged.output))


class ChunkTextTests(RagTestCase):
    def test_short_text_is_one_chunk(self):
        chunks = rag.chunk_text("A short sentence.", "s.txt")

        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["text"], "A short sentence.")
        self.assertEqual(chunks[0]["source"], "s.txt")
        self.assertEqual(chunks[0]["chunk_idx"], 0)

    def test_empty_and_whitespace_input_yields_nothing(self):
        for text in ("", "   ", "\n\n\t"):
            with self.subTest(text=repr(text)):
                self.assertEqual(rag.chunk_text(text, "s.txt"), [])

    def test_chunk_indices_are_contiguous_from_zero(self):
        text = " ".join(f"Sentence number {i} with some padding to add length." for i in range(60))

        chunks = rag.chunk_text(text, "s.txt")

        self.assertGreater(len(chunks), 1)
        self.assertEqual([c["chunk_idx"] for c in chunks], list(range(len(chunks))))

    def test_no_chunk_exceeds_the_configured_size(self):
        text = " ".join(f"Sentence {i} padded out a little further." for i in range(120))

        for chunk in rag.chunk_text(text, "s.txt"):
            self.assertLessEqual(len(chunk["text"]), rag.CHUNK_SIZE)

    def test_an_over_long_sentence_is_hard_split(self):
        """A single sentence longer than CHUNK_SIZE still has to fit."""
        text = "x" * (rag.CHUNK_SIZE * 3) + "."

        chunks = rag.chunk_text(text, "s.txt")

        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk["text"]), rag.CHUNK_SIZE)
        self.assertEqual([c["chunk_idx"] for c in chunks], list(range(len(chunks))))

    def test_flushing_before_a_hard_split_keeps_indices_contiguous(self):
        """Exercises the branch that used to carry a dead store.

        A normal sentence buffered, then an over-long one forcing a flush. The
        removed assignment was overwritten before it was ever read, so this
        pins that removing it changed nothing observable.
        """
        text = "Short lead sentence. " + "y" * (rag.CHUNK_SIZE * 2) + "."

        chunks = rag.chunk_text(text, "s.txt")

        self.assertEqual(chunks[0]["text"], "Short lead sentence.")
        self.assertEqual([c["chunk_idx"] for c in chunks], list(range(len(chunks))))

    def test_no_trailing_chunk_merely_repeats_the_one_before_it(self):
        """The hard-split branch emitted its overlap tail as a standalone chunk.

        A long sentence produced a final chunk that was a pure suffix of the
        chunk above it — no text of its own, but competing for one of the five
        retrieval slots and pushing a genuinely different passage out.
        """
        text = "Lead sentence. " + "z" * (rag.CHUNK_SIZE * 2) + "."

        chunks = [c["text"] for c in rag.chunk_text(text, "s.txt")]

        self.assertGreater(len(chunks), 1)
        self.assertFalse(
            chunks[-2].endswith(chunks[-1]),
            f"last chunk is contained in the one before it: {chunks[-1][:40]!r}",
        )

    def test_a_genuine_final_fragment_is_still_kept(self):
        """Dropping the duplicate must not drop real trailing text."""
        text = "First sentence here. " + "z" * (rag.CHUNK_SIZE + 50) + ". A real tail sentence."

        chunks = [c["text"] for c in rag.chunk_text(text, "s.txt")]

        self.assertIn("A real tail sentence.", chunks[-1])

    def test_chunk_size_leaves_headroom_under_the_models_window(self):
        """all-MiniLM-L6-v2 truncates at 256 word-pieces, roughly 1000 chars.

        Chunks longer than the window are silently cut by the embedder, so the
        tail of every chunk would contribute nothing to its vector while still
        being shown to the model as if it had matched.
        """
        self.assertLessEqual(rag.CHUNK_SIZE, 1000)
        self.assertGreater(rag.CHUNK_SIZE, 500, "well under the window wastes half of it")

    def test_source_is_carried_onto_every_chunk(self):
        text = " ".join(f"Sentence {i} with padding." for i in range(80))

        for chunk in rag.chunk_text(text, "algebra/ch1.txt"):
            self.assertEqual(chunk["source"], "algebra/ch1.txt")


class IndexStalenessTests(RagTestCase):
    """Staleness is a manifest comparison, not an mtime race.

    These tests changed with the mechanism, because they encoded the mechanism
    — and the mechanism was the defect. The old check asked "is any curriculum
    file newer than the index", which cannot express a file that no longer
    exists, so a deleted document went on being retrieved forever.

    Every original test's *intent* survives below: a missing index is stale, a
    missing sidecar is stale, an unchanged corpus is fresh, a modified file is
    stale, nested files count. What is gone is the timestamp stamping those
    tests needed — the suite runs in single-digit milliseconds and filesystem
    timestamp resolution is coarser, so index and document landed on the same
    mtime and a strict `>` went the wrong way. A manifest has no such race.

    What is new is the case that could not be written before: deletion.
    """

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.curriculum = os.path.join(self.tmp.name, "curriculum")
        os.makedirs(self.curriculum)

        index = rag.default_index
        index.index_path = os.path.join(self.tmp.name, "i.faiss")
        index.docs_path = rag.sidecar_path_for(index.index_path)
        index.curriculum_path = self.curriculum

    def write_doc(self, name, content="content", folder=None):
        folder = folder or self.curriculum
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def record_index(self):
        """Persist an index describing the corpus exactly as it stands now."""
        index = rag.default_index
        with open(index.index_path, "w") as handle:
            handle.write("vectors")
        index._write_sidecar({
            "version": rag.SIDECAR_VERSION,
            "ntotal": 0,
            "embed_model": index.embed_model,
            "dimension": None,
            "corpus": index._corpus_key(self.curriculum),
            "manifest": rag.scan_manifest(self.curriculum),
            "documents": [],
        })

    # ── Intent carried over from the mtime era ───────────────────────────────

    def test_missing_index_is_stale(self):
        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_docs_sidecar_missing_is_stale(self):
        """Both halves must exist — an index without its metadata is useless."""
        with open(rag.default_index.index_path, "w") as handle:
            handle.write("vectors")

        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_an_unchanged_corpus_is_fresh(self):
        self.write_doc("a.txt")
        self.record_index()

        self.assertFalse(rag.is_index_stale(self.curriculum))

    def test_a_modified_file_is_stale(self):
        self.write_doc("a.txt")
        self.record_index()
        self.write_doc("a.txt", content="content, revised and longer")

        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_a_file_edited_without_changing_its_size_is_stale(self):
        """Size alone is not enough; the manifest records mtime too."""
        path = self.write_doc("a.txt", content="aaaa")
        self.record_index()
        self.write_doc("a.txt", content="bbbb")
        os.utime(path, (2_000_000_000, 2_000_000_000))

        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_staleness_looks_all_the_way_down_the_tree(self):
        """Nested files count — this is what load_curriculum_folder must match."""
        deep = os.path.join(self.curriculum, "unit1", "week2")
        self.write_doc("deep.txt", folder=deep)
        self.record_index()
        self.write_doc("another.txt", folder=deep)

        self.assertTrue(rag.is_index_stale(self.curriculum))

    # ── The case the old mechanism could not express ─────────────────────────

    def test_a_deleted_file_makes_the_index_stale(self):
        """The defect. A district pulling a document could not make it stop.

        mtime comparison only ever looks forward: nothing on disk is newer than
        the index once a file is gone, so the index looked fresh and its chunks
        kept being retrieved and quoted to students — across restarts, with no
        way to stop it short of deleting the index by hand.
        """
        self.write_doc("keep.txt")
        removed = self.write_doc("remove_me.txt")
        self.record_index()

        os.remove(removed)

        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_a_deleted_nested_file_makes_the_index_stale(self):
        deep = os.path.join(self.curriculum, "unit1", "week2")
        removed = self.write_doc("deep.txt", folder=deep)
        self.record_index()

        os.remove(removed)

        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_emptying_the_corpus_entirely_is_stale(self):
        removed = self.write_doc("only.txt")
        self.record_index()

        os.remove(removed)

        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_an_added_file_is_stale(self):
        self.write_doc("a.txt")
        self.record_index()
        self.write_doc("b.txt")

        self.assertTrue(rag.is_index_stale(self.curriculum))

    def test_an_index_built_from_a_different_directory_is_stale(self):
        """Relative manifest keys could otherwise collide across corpora."""
        self.write_doc("a.txt")
        self.record_index()

        other = os.path.join(self.tmp.name, "other")
        os.makedirs(other)
        with open(os.path.join(other, "a.txt"), "w", encoding="utf-8") as handle:
            handle.write("content")

        self.assertTrue(rag.is_index_stale(other))


class ManifestTests(RagTestCase):
    """The manifest itself: what it records and how it compares."""

    def test_it_records_every_file_in_the_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "unit1"))
            for rel in ("a.txt", os.path.join("unit1", "b.txt")):
                with open(os.path.join(tmp, rel), "w", encoding="utf-8") as handle:
                    handle.write("x")

            manifest = rag.scan_manifest(tmp)

            self.assertEqual(set(manifest), {"a.txt", "unit1/b.txt"})

    def test_separators_are_normalised_so_platforms_agree(self):
        """A manifest written on Windows must compare equal on Linux."""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "unit1"))
            with open(os.path.join(tmp, "unit1", "b.txt"), "w", encoding="utf-8") as handle:
                handle.write("x")

            self.assertIn("unit1/b.txt", rag.scan_manifest(tmp))
            self.assertNotIn("\\", "".join(rag.scan_manifest(tmp)))

    def test_an_empty_directory_yields_an_empty_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(rag.scan_manifest(tmp), {})

    def test_it_survives_a_json_round_trip_unchanged(self):
        """It is compared after being read back out of the sidecar."""
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("content")
            manifest = rag.scan_manifest(tmp)

            self.assertEqual(json.loads(json.dumps(manifest)), manifest)


class SidecarPathTests(RagTestCase):
    """str.replace substitutes every occurrence; splitext does not."""

    def test_a_dot_faiss_directory_does_not_get_rewritten(self):
        """RAG_INDEX_PATH pointing into a .faiss-named directory used to break.

        The old derivation rewrote the directory too, aiming the sidecar at
        /srv/_docs.json-data/, which does not exist.
        """
        derived = rag.sidecar_path_for(os.path.join(os.sep, "srv", ".faiss-data", "c.faiss"))

        self.assertEqual(
            derived, os.path.join(os.sep, "srv", ".faiss-data", "c_docs.json")
        )

    def test_an_extensionless_path_still_gets_a_distinct_sidecar(self):
        """Equal paths meant the two writes destroyed each other."""
        index_path = os.path.join(os.sep, "data", "index")

        self.assertNotEqual(rag.sidecar_path_for(index_path), index_path)

    def test_the_sidecar_is_json_not_pickle(self):
        self.assertTrue(rag.sidecar_path_for("a.faiss").endswith("_docs.json"))

    def test_an_instance_derives_its_sidecar_from_its_index_path(self):
        index = rag.RagIndex(index_path=os.path.join("tmp", "corpus.faiss"))

        self.assertEqual(index.docs_path, os.path.join("tmp", "corpus_docs.json"))


class FakeFaiss:
    """Enough of faiss to exercise save/load without the real library."""

    def __init__(self):
        self.written = {}

    def install(self, test):
        import sys
        import types

        module = types.ModuleType("faiss")
        module.write_index = lambda index, path: self.written.__setitem__(path, index)
        module.read_index = self._read
        module.normalize_L2 = lambda _v: None
        sys.modules["faiss"] = module
        test.addCleanup(sys.modules.pop, "faiss", None)
        return self

    def _read(self, path):
        if path not in self.written:
            raise RuntimeError(f"no such index: {path}")
        return self.written[path]


class CountingIndex:
    """A FAISS index reduced to the two numbers persistence cares about."""

    def __init__(self, ntotal, d=rag.DEFAULT_DIMENSION):
        self.ntotal = ntotal
        self.d = d


class SidecarPersistenceTests(RagTestCase):
    """The index and its metadata must not be able to drift apart.

    retrieve() looks documents up by the position FAISS returns. An index and a
    sidecar describing different corpora do not raise — they answer with the
    wrong text attributed to the wrong source, which is the failure worth
    engineering against.
    """

    def setUp(self):
        super().setUp()
        self.faiss = FakeFaiss().install(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        rag.default_index.index_path = os.path.join(self.tmp.name, "i.faiss")
        rag.default_index.docs_path = rag.sidecar_path_for(rag.default_index.index_path)

    def save(self, documents):
        rag.default_index.documents = list(documents)
        rag.default_index.index = CountingIndex(len(documents))
        rag.save_index()

    def test_documents_survive_a_save_and_load_round_trip(self):
        documents = [
            {"text": "Fractions divide a whole.", "source": "ch1.txt", "chunk_idx": 0},
            {"text": "A ratio compares.", "source": "ch2.txt", "chunk_idx": 0},
        ]
        self.save(documents)
        rag.default_index.documents = []

        rag.load_index()

        self.assertEqual(rag.default_index.documents, documents)

    def test_the_sidecar_is_readable_json(self):
        """A person debugging a bad index should be able to open the file."""
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])

        with open(rag.default_index.docs_path, encoding="utf-8") as handle:
            payload = json.load(handle)

        self.assertEqual(payload["version"], rag.SIDECAR_VERSION)
        self.assertEqual(payload["ntotal"], 1)
        self.assertEqual(payload["documents"][0]["source"], "a.txt")

    def test_unicode_survives_the_round_trip(self):
        documents = [{"text": "A = πr² and c = √(a² + b²)", "source": "m.txt", "chunk_idx": 0}]
        self.save(documents)
        rag.default_index.documents = []

        rag.load_index()

        self.assertEqual(rag.default_index.documents, documents)

    def test_no_temporary_file_is_left_behind(self):
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])

        self.assertFalse(os.path.exists(rag.default_index.docs_path + ".tmp"))

    def test_a_vector_count_disagreeing_with_the_sidecar_is_rejected(self):
        """The shape a crash between the two writes leaves behind."""
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])
        # The index moved on; the sidecar still describes one vector.
        self.faiss.written[rag.default_index.index_path] = CountingIndex(9)

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def test_a_document_count_disagreeing_with_the_vectors_is_rejected(self):
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])
        self._corrupt(lambda p: p.update(documents=[]))

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def test_a_missing_sidecar_is_rejected(self):
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])
        os.remove(rag.default_index.docs_path)

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def test_an_unparseable_sidecar_is_rejected_rather_than_raising_json_errors(self):
        """Covers a leftover pickle sitting where JSON is expected."""
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])
        with open(rag.default_index.docs_path, "wb") as handle:
            handle.write(b"\x80\x04\x95not json at all")

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def test_an_unrecognised_sidecar_version_is_rejected(self):
        """A format change must cost a rebuild, never a misread."""
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])
        self._corrupt(lambda p: p.update(version=rag.SIDECAR_VERSION + 1))

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def test_an_unreadable_vector_file_is_rejected(self):
        self.save([{"text": "body", "source": "a.txt", "chunk_idx": 0}])
        self.faiss.written.clear()

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def _corrupt(self, mutate):
        with open(rag.default_index.docs_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        mutate(payload)
        with open(rag.default_index.docs_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)


class EmbedderLoadTests(SimpleTestCase):
    """The embedder is loaded with Hub kernels off.

    transformers 5.25 turns them on by default, which on a GPU downloads extra
    code from the Hub. No model loads here: a stand-in records the arguments.
    """

    def test_the_embedder_is_loaded_without_hub_kernels(self):
        loaded = []
        module = types.ModuleType("sentence_transformers")
        module.SentenceTransformer = lambda name, **kwargs: loaded.append((name, kwargs))

        with mock.patch.dict(sys.modules, {"sentence_transformers": module}), \
                mock.patch.dict(rag._EMBEDDERS, clear=True):
            rag.get_shared_embedder("some-model")

        self.assertEqual(
            loaded, [("some-model", {"model_kwargs": {"use_kernels": False}})]
        )


class EmbeddingModelIdentityTests(RagTestCase):
    """An index is only meaningful against the model that built it.

    The dangerous case is not a width mismatch — FAISS catches that. It is
    swapping one 384-wide model for another: the cached index loads, queries
    embed, dimensions agree, nothing raises, and every answer is drawn from
    vectors that meant something else.
    """

    def setUp(self):
        super().setUp()
        self.faiss = FakeFaiss().install(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # The index lives beside the corpus, never inside it: is_index_stale
        # walks the corpus, so a sidecar written within it would show up as a
        # change to the very thing it describes.
        self.corpus = os.path.join(self.tmp.name, "curriculum")
        os.makedirs(self.corpus)
        index = rag.default_index
        index.index_path = os.path.join(self.tmp.name, "i.faiss")
        index.docs_path = rag.sidecar_path_for(index.index_path)
        index.curriculum_path = self.corpus
        index.documents = [{"text": "body", "source": "a.txt", "chunk_idx": 0}]
        index.index = CountingIndex(1)
        index.dimension = rag.DEFAULT_DIMENSION
        rag.save_index()

    def test_the_model_that_built_the_index_is_recorded(self):
        with open(rag.default_index.docs_path, encoding="utf-8") as handle:
            payload = json.load(handle)

        self.assertEqual(payload["embed_model"], rag.EMBED_MODEL)
        self.assertEqual(payload["dimension"], rag.DEFAULT_DIMENSION)

    def test_a_different_model_of_the_same_width_is_refused(self):
        """Same dimension, different meaning. Nothing else would catch this."""
        rag.default_index.embed_model = "some-other-384-wide-model"

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def test_a_different_model_makes_the_index_stale(self):
        """Refused at the staleness check too, so it rebuilds rather than retries."""
        rag.default_index.embed_model = "some-other-384-wide-model"

        self.assertTrue(rag.is_index_stale(self.corpus))

    def test_the_same_model_round_trips(self):
        rag.default_index.documents = []

        rag.load_index()

        self.assertEqual(len(rag.default_index.documents), 1)

    def test_the_width_is_restored_without_loading_a_model(self):
        """Reopening an index must not need the embedder just to learn its width."""
        rag.default_index.documents = []
        rag.default_index.dimension = None
        rag.default_index.embedder = None

        rag.load_index()

        self.assertEqual(rag.default_index.dimension, rag.DEFAULT_DIMENSION)


class ReconstructRecorder:
    """A flat index that records how its vectors were read back."""

    def __init__(self, ntotal, d=rag.DEFAULT_DIMENSION):
        self.ntotal = ntotal
        self.d = d
        self.calls = []

    def reconstruct_n(self, start, count):
        self.calls.append(("reconstruct_n", start, count))
        return [[0.0] * self.d for _ in range(count)]

    def reconstruct(self, i):
        self.calls.append(("reconstruct", i))
        return [0.0] * self.d


class IvfUpgradeTests(RagTestCase):
    """Contract tests, deliberately, and the docstring says so.

    These pin that FAISS is *called* correctly — reconstruct_n(0, n) in one go
    rather than n separate round trips through Python. They say nothing about
    what FAISS does with that call. Only the rag-verify workflow can speak to
    that, and it does.
    """

    def install_faiss(self):
        import sys
        import types

        class FlatIndex:
            def __init__(self, d):
                self.d = d
                self.ntotal = 0

        class IvfIndex:
            def __init__(self, quantiser, d, nlist, metric):
                self.quantiser, self.d, self.nlist, self.metric = quantiser, d, nlist, metric
                self.trained = self.added = None
                self.nprobe = None

            def train(self, vectors):
                self.trained = vectors

            def add(self, vectors):
                self.added = vectors

        module = types.ModuleType("faiss")
        module.IndexFlatIP = FlatIndex
        module.IndexIVFFlat = IvfIndex
        module.METRIC_INNER_PRODUCT = 0
        sys.modules["faiss"] = module
        self.addCleanup(sys.modules.pop, "faiss", None)
        return module

    def upgrade_with(self, ntotal):
        self.install_faiss()
        source = ReconstructRecorder(ntotal)
        rag.default_index.index = source
        rag.default_index.dimension = source.d
        rag._maybe_upgrade_to_ivf()
        return source

    def test_vectors_are_read_back_in_one_call(self):
        """The loop it replaces crossed the Python/C boundary once per vector."""
        source = self.upgrade_with(rag.IVF_THRESHOLD)

        self.assertEqual(source.calls, [("reconstruct_n", 0, rag.IVF_THRESHOLD)])

    def test_no_per_vector_reconstruct_survives(self):
        source = self.upgrade_with(rag.IVF_THRESHOLD)

        self.assertNotIn("reconstruct", [call[0] for call in source.calls])

    def test_a_corpus_below_the_threshold_stays_exact(self):
        """Approximate search is a cost, not a feature, until the corpus earns it."""
        source = self.upgrade_with(rag.IVF_THRESHOLD - 1)

        self.assertEqual(source.calls, [])
        self.assertIs(rag.default_index.index, source)

    def test_the_threshold_is_high_enough_to_train_properly(self):
        """nlist = min(100, n // 10) needs enough vectors per centroid.

        At the old threshold of 1000 this gave 100 centroids over 1000 vectors —
        about 10 training points each, far below what FAISS wants. It warns and
        clusters badly, which costs recall exactly when the corpus is still
        small enough not to need approximation at all.
        """
        nlist = min(100, rag.IVF_THRESHOLD // 10)

        self.assertGreaterEqual(rag.IVF_THRESHOLD / nlist, 39)

    def test_an_index_that_is_already_approximate_is_left_alone(self):
        module = self.install_faiss()
        already = module.IndexIVFFlat(None, rag.DEFAULT_DIMENSION, 10, 0)
        already.ntotal = rag.IVF_THRESHOLD * 2
        rag.default_index.index = already

        rag._maybe_upgrade_to_ivf()

        self.assertIs(rag.default_index.index, already)

    def test_an_unbuilt_index_needs_neither_faiss_nor_a_model(self):
        """An empty corpus must not download a model to upgrade nothing."""
        rag.default_index.index = None

        rag._maybe_upgrade_to_ivf()

        self.assertIsNone(rag.default_index.index)


class EmptyCorpusTests(RagTestCase):
    """A curriculum directory with no files must not require a model.

    get_index() asks the embedder how wide its vectors are, so an empty corpus
    that still constructed an index would download a model in order to describe
    nothing.
    """

    def setUp(self):
        super().setUp()
        self.faiss = FakeFaiss().install(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Beside the corpus, not inside it — see EmbeddingModelIdentityTests.
        self.corpus = os.path.join(self.tmp.name, "curriculum")
        os.makedirs(self.corpus)
        index = rag.default_index
        index.index_path = os.path.join(self.tmp.name, "i.faiss")
        index.docs_path = rag.sidecar_path_for(index.index_path)
        index.curriculum_path = self.corpus

    def test_ntotal_is_zero_without_building_an_index(self):
        self.assertEqual(rag.default_index.ntotal, 0)
        self.assertIsNone(rag.default_index.index)

    def test_saving_an_empty_corpus_writes_no_vector_file(self):
        rag.save_index({})

        self.assertTrue(os.path.exists(rag.default_index.docs_path))
        self.assertFalse(os.path.exists(rag.default_index.index_path))

    def test_an_empty_corpus_round_trips(self):
        rag.save_index({})

        rag.load_index()

        self.assertEqual(rag.default_index.documents, [])
        self.assertIsNone(rag.default_index.index)

    def test_an_empty_corpus_is_fresh_once_recorded(self):
        """Otherwise every session start rebuilds a corpus with nothing in it."""
        rag.save_index(rag.scan_manifest(self.corpus))

        self.assertFalse(rag.is_index_stale(self.corpus))


class RejectedIndexRebuildTests(RagTestCase):
    """A cache that cannot be trusted costs time, never correctness."""

    def setUp(self):
        super().setUp()
        self.calls = []
        rag.default_index.is_index_stale = lambda *_a, **_k: False
        rag.default_index._rebuild = lambda *_a, **_k: self.calls.append("rebuild")

    def test_a_rejected_cache_falls_back_to_a_rebuild(self):
        rag.default_index.load_index = self._raise

        with tempfile.TemporaryDirectory() as tmp:
            rag.ensure_curriculum_loaded(tmp)

        self.assertEqual(self.calls, ["rebuild"])

    def test_a_healthy_cache_is_not_rebuilt(self):
        rag.default_index.load_index = lambda: self.calls.append("load")

        with tempfile.TemporaryDirectory() as tmp:
            rag.ensure_curriculum_loaded(tmp)

        self.assertEqual(self.calls, ["load"])

    @staticmethod
    def _raise():
        raise rag.IndexUnusable("deliberately corrupt")


class BuildSystemMessageTests(RagTestCase):
    def test_no_chunks_yields_empty_string(self):
        """send_message branches on this being falsy."""
        self.assertEqual(rag.build_rag_system_message([]), "")

    def test_chunks_are_attributed_to_their_source(self):
        message = rag.build_rag_system_message(
            [{"text": "Fractions divide a whole.", "source": "ch1.txt", "chunk_idx": 0}]
        )

        self.assertIn("[Curriculum Context]", message)
        self.assertIn("[Source: ch1.txt, chunk 0]", message)
        self.assertIn("Fractions divide a whole.", message)

    def test_repeated_source_and_index_is_emitted_once(self):
        chunk = {"text": "Body", "source": "ch1.txt", "chunk_idx": 2}

        message = rag.build_rag_system_message([chunk, dict(chunk), dict(chunk)])

        self.assertEqual(message.count("[Source: ch1.txt, chunk 2]"), 1)

    def test_same_source_different_chunks_are_both_kept(self):
        message = rag.build_rag_system_message(
            [
                {"text": "One", "source": "ch1.txt", "chunk_idx": 0},
                {"text": "Two", "source": "ch1.txt", "chunk_idx": 1},
            ]
        )

        self.assertIn("chunk 0", message)
        self.assertIn("chunk 1", message)


class RelSourceTests(RagTestCase):
    def test_path_is_made_relative_to_the_curriculum_root(self):
        root = os.path.join("C:", os.sep, "curriculum")
        path = os.path.join(root, "unit1", "a.txt")

        self.assertEqual(rag._rel_source(path, root), os.path.join("unit1", "a.txt"))

    def test_same_directory_is_just_the_filename(self):
        root = os.path.join("C:", os.sep, "curriculum")

        self.assertEqual(rag._rel_source(os.path.join(root, "a.txt"), root), "a.txt")


class FakeIndex:
    """Minimal stand-in for a FAISS index — plain lists, no numpy."""

    def __init__(self, scores, indices):
        self._scores = scores
        self._indices = indices
        self.ntotal = len(indices[0])

    def search(self, _vec, _k):
        return self._scores, self._indices


class FakeEmbedder:
    def encode(self, _texts, convert_to_numpy=True):
        class _Vec:
            def astype(self, _dtype):
                return self

        return _Vec()


def doc(text, source="a.txt", idx=0):
    return {"text": text, "source": source, "chunk_idx": idx}


class TokenizeTests(RagTestCase):
    def test_case_is_folded(self):
        self.assertEqual(rag.tokenize("Discriminant DISCRIMINANT"), ["discriminant", "discriminant"])

    def test_punctuation_separates_terms(self):
        self.assertEqual(rag.tokenize("range(1, 11);"), ["range", "1", "11"])

    def test_numbers_are_kept(self):
        """Curriculum is full of them, and "1998" is exactly the kind of term
        a dense embedding smears away."""
        self.assertIn("1998", rag.tokenize("the 1998 world cup"))

    def test_empty_text_yields_no_terms(self):
        self.assertEqual(rag.tokenize("   "), [])


class BM25Tests(RagTestCase):
    """Term-frequency arithmetic — no model involved, so fully checkable here."""

    CORPUS = [
        doc("The discriminant tells you how many real roots a quadratic has."),
        doc("A fraction has a numerator above the line and a denominator below."),
        doc("Photosynthesis happens in the chloroplast, which contains chlorophyll."),
        doc("The quadratic formula gives the roots of a quadratic equation."),
    ]

    def setUp(self):
        super().setUp()
        self.bm25 = rag.BM25(self.CORPUS)

    def top(self, query):
        ranked = self.bm25.search(query, limit=5)
        return ranked[0][0] if ranked else None

    def test_a_rare_term_finds_its_document(self):
        self.assertEqual(self.top("discriminant"), 0)
        self.assertEqual(self.top("chlorophyll"), 2)

    def test_a_query_sharing_no_terms_at_all_scores_nothing(self):
        self.assertEqual(self.bm25.search("zebra xylophone", limit=5), [])

    def test_stopword_overlap_alone_still_produces_a_match(self):
        """Which is why sparse retrieval cannot be trusted to reject.

        "what is the capital of France" shares "of" and "the" with the
        curriculum, and BM25 has no way to know that overlap means nothing.
        Rejecting off-topic questions is the dense leg's job — see
        RetrieveTests.test_an_off_topic_query_is_rejected_before_the_sparse_leg.
        """
        self.assertTrue(self.bm25.search("what is the capital of France", limit=5))

    def test_a_term_in_every_document_carries_little_weight(self):
        """IDF, not a stoplist. 'the' appears everywhere and should decide nothing."""
        self.assertLess(self.bm25.idf("the"), self.bm25.idf("discriminant"))

    def test_an_absent_term_has_no_weight_at_all(self):
        self.assertEqual(self.bm25.idf("chloroplasts_of_mars"), 0.0)

    def test_repetition_saturates(self):
        """Twice the mentions must not mean twice the score, or keyword
        stuffing beats a genuinely better passage."""
        bm25 = rag.BM25([doc("roots"), doc("roots roots roots roots roots roots")])

        scores = dict(bm25.search("roots", limit=2))

        self.assertLess(scores[1], scores[0] * 6)
        self.assertGreater(scores[1], scores[0])

    def test_a_shorter_document_wins_on_equal_term_counts(self):
        """Length normalisation: one mention in a sentence beats one in an essay."""
        bm25 = rag.BM25([doc("discriminant"), doc("discriminant " + "filler " * 60)])

        self.assertEqual(bm25.search("discriminant", limit=2)[0][0], 0)

    def test_results_come_back_best_first(self):
        ranked = self.bm25.search("quadratic roots", limit=5)

        self.assertEqual([score for _, score in ranked], sorted((s for _, s in ranked), reverse=True))

    def test_the_limit_is_respected(self):
        self.assertLessEqual(len(self.bm25.search("the", limit=2)), 2)

    def test_ties_break_deterministically(self):
        bm25 = rag.BM25([doc("same words here"), doc("same words here")])

        self.assertEqual([i for i, _ in bm25.search("same words", limit=2)], [0, 1])

    def test_an_empty_corpus_searches_safely(self):
        self.assertEqual(rag.BM25([]).search("anything", limit=5), [])


class ReciprocalRankFusionTests(RagTestCase):
    def test_agreement_between_rankers_beats_a_single_first_place(self):
        """The whole point: a passage both legs like outranks one only one found."""
        fused = rag.reciprocal_rank_fusion([[9, 1], [1, 9]])

        self.assertEqual(fused[0][0], 1)

    def test_a_document_only_one_ranker_found_still_appears(self):
        """Otherwise the sparse leg could never rescue what dense missed."""
        fused = dict(rag.reciprocal_rank_fusion([[1, 2], [7]]))

        self.assertIn(7, fused)

    def test_rank_decides_rather_than_score_scale(self):
        """Cosine and BM25 have no common scale; only positions are comparable."""
        fused = rag.reciprocal_rank_fusion([[5, 6, 7]])

        self.assertEqual([index for index, _ in fused], [5, 6, 7])

    def test_later_ranks_contribute_less(self):
        first, second = rag.reciprocal_rank_fusion([[1, 2]])

        self.assertGreater(first[1], second[1])

    def test_an_empty_ranking_contributes_nothing(self):
        self.assertEqual(rag.reciprocal_rank_fusion([[], [3]]), [(3, 1 / (rag.RRF_K + 1))])

    def test_no_rankings_at_all_is_empty(self):
        self.assertEqual(rag.reciprocal_rank_fusion([]), [])

    def test_ties_break_deterministically(self):
        fused = rag.reciprocal_rank_fusion([[2], [1]])

        self.assertEqual([index for index, _ in fused], [1, 2])


class RetrieveTests(RagTestCase):
    def install_fakes(self, scores, indices):
        rag.default_index.embedder = FakeEmbedder()
        rag.default_index.index = FakeIndex([scores], [indices])
        import sys
        import types

        fake_faiss = types.ModuleType("faiss")
        fake_faiss.normalize_L2 = lambda _v: None
        sys.modules["faiss"] = fake_faiss
        self.addCleanup(sys.modules.pop, "faiss", None)

    def texts(self, query="q"):
        return [chunk["text"] for chunk in rag.retrieve(query)]

    def test_empty_corpus_returns_nothing_without_touching_the_model(self):
        """The early return runs before any heavy call — no fakes needed."""
        self.assertEqual(rag.retrieve("anything"), [])

    def test_chunks_below_the_score_floor_are_dropped(self):
        rag.default_index.documents = [doc("keep"), doc("drop")]
        self.install_fakes([rag.MIN_SCORE + 0.1, rag.MIN_SCORE - 0.1], [0, 1])

        self.assertEqual(self.texts(), ["keep"])

    def test_a_score_exactly_at_the_floor_is_kept(self):
        rag.default_index.documents = [doc("edge")]
        self.install_fakes([rag.MIN_SCORE], [0])

        self.assertEqual(self.texts(), ["edge"])

    def test_the_negative_one_sentinel_is_skipped(self):
        """FAISS pads short result sets with -1."""
        rag.default_index.documents = [doc("real")]
        self.install_fakes([0.9, 0.9], [0, -1])

        self.assertEqual(self.texts(), ["real"])

    def test_an_off_topic_query_is_rejected_before_the_sparse_leg(self):
        """The dense leg judges whether the corpus has an answer at all.

        BM25 will happily match "of" and "the", so without this gate every
        off-topic question would come back carrying whatever stopwords it
        collided with. Here the corpus shares a word with the query and the
        dense leg still says no.
        """
        rag.default_index.documents = [doc("the numerator sits above the line")]
        self.install_fakes([rag.MIN_SCORE - 0.2], [0])

        self.assertEqual(rag.retrieve("what is the capital of France"), [])

    def test_results_carry_a_score(self):
        """rag_eval measures separation with it, and rag_check prints it."""
        rag.default_index.documents = [doc("keep")]
        self.install_fakes([0.9], [0])

        self.assertIn("score", rag.retrieve("q")[0])

    def test_the_stored_chunk_is_not_mutated_by_being_found(self):
        """Retrieval must not write a score back into the corpus."""
        rag.default_index.documents = [doc("keep")]
        self.install_fakes([0.9], [0])

        rag.retrieve("q")

        self.assertNotIn("score", rag.default_index.documents[0])

    def test_a_lexical_match_the_dense_leg_ranked_second_can_win(self):
        """The point of the sparse leg: dense ordering is not the final word.

        Both candidates are competitive on cosine — a genuinely weak one would
        be pruned before fusion ever saw it — and the rare term decides.
        """
        rag.default_index.documents = [
            doc("a passage about fractions and denominators"),
            doc("a passage about the discriminant of a quadratic"),
        ]
        # Dense prefers document 0; the query's rare term is only in document 1.
        self.install_fakes([0.9, 0.75], [0, 1])

        self.assertEqual(self.texts("discriminant")[0], rag.default_index.documents[1]["text"])

    def test_a_dense_hit_far_below_the_best_is_pruned_before_fusion(self):
        """Otherwise a weak passage rides into the results on rank alone."""
        rag.default_index.documents = [doc("strong match"), doc("unrelated filler")]
        self.install_fakes([0.9, 0.2], [0, 1])

        self.assertEqual(self.texts("strong"), ["strong match"])

    def test_no_more_than_top_k_come_back(self):
        rag.default_index.documents = [doc(f"passage {i}") for i in range(20)]
        self.install_fakes([0.9] * 20, list(range(20)))

        self.assertLessEqual(len(rag.retrieve("passage", top_k=3)), 3)


class EnsureCurriculumLoadedTests(RagTestCase):
    """Pure branching over five monkeypatchable callees."""

    def setUp(self):
        super().setUp()
        self.calls = []
        for name in ("load_curriculum_folder", "_maybe_upgrade_to_ivf", "save_index", "load_index"):
            self._patch(name)

    def _patch(self, name):
        """Patch on the class: these are methods, so ensure_curriculum_loaded
        reaches them through self, not through the module namespace.

        On the class rather than the instance because _rebuild builds the new
        corpus in a scratch RagIndex, which an instance patch would not reach.

        The fake loader also indexes one chunk, as a real load of a corpus with
        a file in it would; _rebuild refuses to save when files exist but
        nothing was indexed.
        """
        def fake(index, *a, _n=name, **k):
            self.calls.append(_n)
            if _n == "load_curriculum_folder":
                index.documents.append(
                    {"text": "indexed", "source": "new.txt", "chunk_idx": 0}
                )

        patcher = mock.patch.object(rag.RagIndex, name, fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_repeat_call_on_an_unchanged_corpus_does_no_work(self):
        """Replaces a test that asserted a latch which never cleared.

        The latch made a repeat call free, but it also meant no curriculum
        change could take effect without restarting the process. The cheapness
        is worth keeping; the permanence is not. The guard is now "the corpus
        still matches what I loaded" rather than "I have loaded once".
        """
        with tempfile.TemporaryDirectory() as tmp:
            rag.default_index._loaded_manifest = rag.scan_manifest(tmp)
            rag.default_index.documents = [{"text": "x", "source": "a.txt", "chunk_idx": 0}]

            rag.ensure_curriculum_loaded(tmp)

            self.assertEqual(self.calls, [])

    def test_a_corpus_that_changed_is_reloaded_without_a_restart(self):
        """The process-level half of the eviction fix."""
        with tempfile.TemporaryDirectory() as tmp:
            rag.default_index._loaded_manifest = rag.scan_manifest(tmp)
            rag.default_index.documents = [{"text": "x", "source": "a.txt", "chunk_idx": 0}]

            with open(os.path.join(tmp, "new.txt"), "w", encoding="utf-8") as handle:
                handle.write("added after loading")

            rag.ensure_curriculum_loaded(tmp)

            self.assertEqual(
                self.calls, ["load_curriculum_folder", "_maybe_upgrade_to_ivf", "save_index"]
            )

    def test_a_missing_folder_is_skipped(self):
        """No longer asserts that a latch was set — there is no latch."""
        rag.ensure_curriculum_loaded(os.path.join("does", "not", "exist"))

        self.assertEqual(self.calls, [])

    def test_a_failed_build_does_not_freeze_the_process(self):
        """The latch was set *before* indexing ran, so one bad PDF was fatal.

        A raising loader used to leave the process serving a half-built index
        for its whole lifetime, silently and with no log line. Now the failure
        propagates and the next call tries again.
        """
        def explode(*_args, **_kwargs):
            raise RuntimeError("corrupt PDF")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(rag.RagIndex, "load_curriculum_folder", explode):
                with self.assertRaises(RuntimeError):
                    rag.ensure_curriculum_loaded(tmp)

            rag.ensure_curriculum_loaded(tmp)

        self.assertIn("load_curriculum_folder", self.calls)

    def force_staleness(self, stale):
        rag.default_index.is_index_stale = lambda *_a, **_k: stale

    def test_a_stale_index_is_rebuilt_and_saved(self):
        self.force_staleness(True)
        with tempfile.TemporaryDirectory() as tmp:
            rag.ensure_curriculum_loaded(tmp)

        self.assertEqual(
            self.calls, ["load_curriculum_folder", "_maybe_upgrade_to_ivf", "save_index"]
        )

    def test_a_fresh_index_is_loaded_from_disk(self):
        self.force_staleness(False)
        with tempfile.TemporaryDirectory() as tmp:
            rag.ensure_curriculum_loaded(tmp)

        self.assertEqual(self.calls, ["load_index"])


class CurriculumWalkTests(RagTestCase):
    """load_curriculum_folder must cover the same tree is_index_stale checks."""

    def setUp(self):
        super().setUp()
        self.loaded = []
        rag.default_index.load_all_files = (
            lambda folder, root=None: self.loaded.append(folder)
        )

    def test_nested_directories_are_indexed(self):
        """Regression: the walk used to stop after immediate subdirectories.

        A file two levels down made is_index_stale (which uses os.walk) return
        True forever while never being indexed, so every startup rebuilt the
        entire corpus.
        """
        with tempfile.TemporaryDirectory() as tmp:
            deep = os.path.join(tmp, "unit1", "week2")
            os.makedirs(deep)
            with open(os.path.join(deep, "deep.txt"), "w") as f:
                f.write("content")

            rag.load_curriculum_folder(tmp)

            self.assertIn(deep, self.loaded)

    def test_the_root_itself_is_indexed(self):
        with tempfile.TemporaryDirectory() as tmp:
            rag.load_curriculum_folder(tmp)

            self.assertIn(tmp, self.loaded)


class FileLoaderTests(RagTestCase):
    def setUp(self):
        super().setUp()
        self.added = []
        rag.default_index.add_documents = self.added.extend

    def test_txt_files_are_chunked_with_a_relative_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "unit1")
            os.makedirs(sub)
            with open(os.path.join(sub, "a.txt"), "w", encoding="utf-8") as f:
                f.write("Fractions divide a whole.")

            rag.load_txt_files(sub, tmp)

        self.assertEqual(len(self.added), 1)
        self.assertEqual(self.added[0]["source"], os.path.join("unit1", "a.txt"))

    def test_non_matching_extensions_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "notes.rtf"), "w") as f:
                f.write("ignored")

            rag.load_txt_files(tmp, tmp)

        self.assertEqual(self.added, [])

    def test_markdown_syntax_is_stripped_before_chunking(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.md"), "w", encoding="utf-8") as f:
                f.write("# Heading\n\nSee [the docs](http://x) and **bold** text.")

            rag.load_md_files(tmp, tmp)

        text = " ".join(c["text"] for c in self.added)
        self.assertNotIn("#", text)
        self.assertNotIn("http://x", text)
        self.assertIn("the docs", text)
        self.assertIn("bold", text)

    def test_json_records_become_chunks_titled_by_their_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.json"), "w", encoding="utf-8") as f:
                f.write('[{"title": "Ratios", "content": "A ratio compares two values."}]')

            rag.load_json_files(tmp, tmp)

        self.assertEqual(len(self.added), 1)
        self.assertTrue(self.added[0]["source"].endswith("Ratios"))

    def test_unparseable_json_is_skipped_rather_than_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "bad.json"), "w", encoding="utf-8") as f:
                f.write("{not json")

            rag.load_json_files(tmp, tmp)

        self.assertEqual(self.added, [])

    def test_docx_loading_is_a_no_op_without_python_docx(self):
        """Safe when the optional dependency is absent, as it is here."""
        with tempfile.TemporaryDirectory() as tmp:
            rag.load_docx_files(tmp, tmp)

        self.assertEqual(self.added, [])


class MarkdownCodeTests(RagTestCase):
    """Code is the lesson, not the markup around it.

    Every fenced block and inline span used to be deleted outright, so a page
    teaching loops reached the embedder with both its programs gone and its
    prose reduced to "If , then the expression  evaluates to 13".
    """

    def test_a_fenced_block_keeps_its_contents(self):
        text = rag.strip_markdown("Example:\n\n```python\ntotal = 0\nprint(total)\n```\n")

        self.assertIn("total = 0", text)
        self.assertIn("print(total)", text)

    def test_the_fence_markers_themselves_are_dropped(self):
        text = rag.strip_markdown("```python\nx = 1\n```\n")

        self.assertNotIn("```", text)
        self.assertNotIn("python\n", text)

    def test_inline_code_keeps_its_contents(self):
        text = rag.strip_markdown("If `x = 4`, then `3x + 1` evaluates to 13.")

        self.assertEqual(text, "If x = 4, then 3x + 1 evaluates to 13.")

    def test_asterisks_inside_code_survive_the_emphasis_rule(self):
        """`8 / 2 * 4` and `**kwargs` were casualties of the emphasis regex."""
        text = rag.strip_markdown("Note that `8 / 2 * 4` is 16, and `**kwargs` collects them.")

        self.assertIn("8 / 2 * 4", text)
        self.assertIn("**kwargs", text)

    def test_emphasis_outside_code_is_still_stripped(self):
        text = rag.strip_markdown("An **expression** combines _numbers_ and operations.")

        self.assertEqual(text, "An expression combines numbers and operations.")

    def test_an_inline_span_cannot_swallow_a_following_fence(self):
        """The old 1-to-3-backtick pattern mispaired and ate everything between."""
        text = rag.strip_markdown("Use `x` here.\n\n```\nkeep me\n```\n\nAnd after.")

        self.assertIn("x", text)
        self.assertIn("keep me", text)
        self.assertIn("And after.", text)

    def test_links_and_images_are_still_handled(self):
        text = rag.strip_markdown("![alt](img.png)\nSee [the docs](http://x) for more.")

        self.assertNotIn("img.png", text)
        self.assertNotIn("http://x", text)
        self.assertIn("the docs", text)


class MarkdownSectionTests(RagTestCase):
    """Chunks carry the heading trail that explains what they are about."""

    DOC = (
        "# Loops\n\nIntro prose.\n\n"
        "## While loops\n\nBody of while.\n\n"
        "### Pitfalls\n\nInfinite loops.\n\n"
        "## For loops\n\nBody of for.\n"
    )

    def paths(self, content=None):
        return [path for path, _ in rag.split_markdown_sections(content or self.DOC)]

    def test_nesting_builds_a_trail(self):
        self.assertIn("Loops > While loops > Pitfalls", self.paths())

    def test_a_sibling_heading_pops_the_deeper_one(self):
        self.assertIn("Loops > For loops", self.paths())
        self.assertNotIn("Loops > While loops > For loops", self.paths())

    def test_text_before_any_heading_has_no_path(self):
        sections = rag.split_markdown_sections("Preamble text.\n\n# Later\n\nBody.\n")

        self.assertEqual(sections[0][0], "")

    def test_headings_do_not_appear_twice(self):
        """The heading becomes the path; repeating it in the body is noise."""
        sections = dict((p, b) for p, b in rag.split_markdown_sections(self.DOC))

        self.assertNotIn("While loops", sections["Loops > While loops"])

    def test_a_hash_inside_a_code_block_is_not_a_heading(self):
        """Python comments look exactly like markdown headings."""
        content, stash = rag._stash_code("# Real\n\n```python\n# not a heading\nx = 1\n```\n")

        self.assertEqual(self.paths(content), ["Real"])

    def test_every_chunk_of_a_section_carries_the_path(self):
        chunks = rag.chunk_text("word " * 400, "a.md", prefix="Unit > Topic\n")

        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertTrue(chunk["text"].startswith("Unit > Topic\n"))

    def test_a_prefix_is_charged_against_the_chunk_budget(self):
        """Otherwise a prefixed chunk quietly exceeds CHUNK_SIZE."""
        for chunk in rag.chunk_text("word " * 400, "a.md", prefix="A rather long heading path\n"):
            self.assertLessEqual(len(chunk["text"]), rag.CHUNK_SIZE)

    def test_a_pathological_prefix_still_leaves_room_for_text(self):
        chunks = rag.chunk_text("word " * 200, "a.md", prefix="x" * (rag.CHUNK_SIZE * 2))

        self.assertTrue(chunks)
        self.assertTrue(all(len(c["text"]) > rag.CHUNK_SIZE for c in chunks))

    def test_numbering_continues_across_sections(self):
        """(source, chunk_idx) has to stay unique — the system message dedupes on it."""
        first = rag.chunk_text("Section one body.", "a.md")
        second = rag.chunk_text("Section two body.", "a.md", start_idx=len(first))

        self.assertEqual(second[0]["chunk_idx"], 1)

    def test_an_empty_prefix_changes_nothing(self):
        """The default path has to be byte-identical to life before prefixes."""
        text = "A sentence. " * 60

        self.assertEqual(rag.chunk_text(text, "a.txt"), rag.chunk_text(text, "a.txt", prefix=""))


class PdfPageJoinTests(RagTestCase):
    """Pages need a separator, or the last word of one fuses to the first of the next."""

    class FakePage:
        def __init__(self, text):
            self._text = text

        def extract_text(self):
            return self._text

    def extract(self, pages):
        module = fake_pdf_module(lambda _path: type("Reader", (), {"pages": pages})())
        with mock.patch.dict(sys.modules, {"pypdf": module}):
            return rag._extract_pdf("ignored.pdf")[0][0]

    def test_pages_are_separated(self):
        text = self.extract([self.FakePage("ends with cell"), self.FakePage("membrane begins")])

        self.assertNotIn("cellmembrane", text)
        self.assertIn("cell", text)
        self.assertIn("membrane", text)

    def test_the_separator_is_a_paragraph_break(self):
        """A blank line is also a chunk boundary the splitter understands."""
        text = self.extract([self.FakePage("one"), self.FakePage("two")])

        self.assertEqual(text, "one\n\ntwo")

    def test_a_page_that_extracts_nothing_is_tolerated(self):
        text = self.extract([self.FakePage("one"), self.FakePage(None), self.FakePage("three")])

        self.assertIn("one", text)
        self.assertIn("three", text)

    def test_the_pdf_library_is_pypdf_not_pypdf2(self):
        """PyPDF2 is abandoned and has an unfixed parser hang (CVE-2023-36464).

        With a PyPDF2 module that fails on use and a working pypdf, the text
        must come from pypdf. Setting PyPDF2 to None in sys.modules makes any
        import of it raise ImportError, so a regression cannot be hidden by a
        stray installed copy.
        """
        def legacy_reader(_path):
            raise AssertionError("PyPDF2 was used")

        legacy = fake_pdf_module(legacy_reader)
        current = fake_pdf_module(lambda _path: type("Reader", (), {"pages": [self.FakePage("from pypdf")]})())

        with mock.patch.dict(sys.modules, {"PyPDF2": legacy, "pypdf": current}):
            self.assertEqual(rag._extract_pdf("ignored.pdf")[0][0], "from pypdf")
        with mock.patch.dict(sys.modules, {"PyPDF2": None, "pypdf": current}):
            self.assertEqual(rag._extract_pdf("ignored.pdf")[0][0], "from pypdf")


def minimal_pdf(content):
    """The bytes of a valid one-page PDF whose content stream is *content*."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


HELLO = b"BT /F1 12 Tf 72 700 Td (The quadratic formula solves ax2 + bx + c = 0.) Tj ET"


@unittest.skipUnless(importlib.util.find_spec("pypdf"), "pypdf (requirements-llm.txt) is not installed")
class RealPdfTests(RagTestCase):
    """The real library on real PDF bytes. Skipped where pypdf is not installed.

    Everything above fakes the library, so none of it can tell whether the pin
    in requirements-llm.txt reads a PDF, or survives the one that hung PyPDF2.
    """

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def pdf(self, content):
        path = os.path.join(self.tmp.name, "case.pdf")
        with open(path, "wb") as handle:
            handle.write(minimal_pdf(content))
        return path

    def test_a_real_pdf_yields_its_text(self):
        pieces = rag._extract_pdf(self.pdf(HELLO))

        self.assertEqual(pieces[0][0].strip(), "The quadratic formula solves ax2 + bx + c = 0.")

    def test_a_page_with_no_content_yields_no_text(self):
        self.assertEqual(rag._extract_pdf(self.pdf(b""))[0][0].strip(), "")

    def test_a_file_that_is_not_a_pdf_raises(self):
        """load_files catches Exception, so this is what lets it skip the file."""
        path = os.path.join(self.tmp.name, "fake.pdf")
        with open(path, "wb") as handle:
            handle.write(b"not really a pdf")

        from pypdf.errors import PyPdfError

        with self.assertRaises(PyPdfError):
            rag._extract_pdf(path)

    def test_a_content_stream_ending_in_a_comment_does_not_hang(self):
        """CVE-2023-36464 (GHSA-4vvm-4w3v-6mr8): PyPDF2 looped forever on this.

        Run in a child process with a hard limit, so a regression fails this
        test after 30 seconds instead of hanging the whole suite.
        """
        path = self.pdf(HELLO + b"\n%")
        code = "import sys, rag; print(rag._extract_pdf(sys.argv[1])[0][0])"
        try:
            result = subprocess.run(
                [sys.executable, "-c", code, path],
                cwd=os.path.dirname(os.path.abspath(rag.__file__)),
                capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            self.fail("extracting a PDF whose content ends in a comment did not finish in 30 s")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("quadratic formula", result.stdout)


class LoaderDispatchTests(RagTestCase):
    """One walk over a table, where five near-identical functions used to be."""

    def setUp(self):
        super().setUp()
        self.added = []
        rag.default_index.add_documents = self.added.extend
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, content="A sentence of curriculum."):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def sources(self):
        return [chunk["source"] for chunk in self.added]

    def test_every_supported_format_has_an_extractor(self):
        self.assertEqual(set(rag.EXTRACTORS), {".txt", ".md", ".pdf", ".docx", ".json"})

    def test_one_call_picks_up_every_supported_format(self):
        self.write("a.txt")
        self.write("b.md", "# Heading\n\nSome prose about fractions.")
        self.write("c.json", '[{"title": "Ratios", "content": "A ratio compares two values."}]')

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.sources(), ["a.txt", "b.md", "c.json/Ratios"])

    def test_unsupported_extensions_are_ignored(self):
        self.write("notes.rtf")
        self.write("sheet.xlsx")

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.added, [])

    def test_extensions_are_matched_case_insensitively(self):
        """A teacher's file from Windows may well be README.TXT."""
        self.write("SHOUTING.TXT")

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.sources(), ["SHOUTING.TXT"])

    def test_files_are_read_in_a_deterministic_order(self):
        """os.listdir order is not guaranteed, and it decides chunk positions."""
        for name in ("c.txt", "a.txt", "b.txt"):
            self.write(name)

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.sources(), ["a.txt", "b.txt", "c.txt"])

    def test_an_unreadable_file_is_skipped_and_the_rest_still_index(self):
        """Bug E, exercised for real: this "PDF" cannot be read, so extraction raises.

        Without pypdf installed that is an ImportError; with it, a parse error.
        Either way the file must be skipped, not fatal.

        One bad file used to abort the entire corpus build. Combined with the
        load-once latch, that left the process serving a half-built index until
        somebody restarted it.
        """
        self.write("good.txt")
        self.write("broken.pdf", "not really a pdf")
        self.write("also_good.md", "More prose.")

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.sources(), ["also_good.md", "good.txt"])

    def test_a_pdf_the_reader_rejects_is_skipped_and_the_rest_still_index(self):
        """An error raised by pypdf itself is handled like any other bad file."""
        opened = []

        def reader(path):
            opened.append(os.path.basename(path))
            raise ValueError("the reader rejected this file")

        self.write("good.txt")
        self.write("rejected.pdf", "bytes")
        self.write("also_good.md", "More prose.")

        with mock.patch.dict(sys.modules, {"pypdf": fake_pdf_module(reader)}):
            rag.load_all_files(self.tmp.name, self.tmp.name)

        # The reader really ran and refused it, rather than the file failing to
        # import a library, which would also be skipped.
        self.assertEqual(opened, ["rejected.pdf"])
        self.assertEqual(self.sources(), ["also_good.md", "good.txt"])

    def test_an_empty_file_produces_no_chunks(self):
        self.write("blank.txt", "   \n\n  ")

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.added, [])

    def test_one_json_file_can_yield_several_labelled_sources(self):
        self.write(
            "lessons.json",
            '[{"title": "Ratios", "content": "A ratio compares."},'
            ' {"title": "Percents", "content": "A percent is per hundred."}]',
        )

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.sources(), ["lessons.json/Ratios", "lessons.json/Percents"])

    def test_malformed_json_is_skipped_rather_than_fatal(self):
        self.write("bad.json", "{not json")
        self.write("fine.txt")

        rag.load_all_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.sources(), ["fine.txt"])

    def test_the_single_format_wrappers_still_filter(self):
        """The public load_*_files names are the tested surface; keep them honest."""
        self.write("a.txt")
        self.write("b.md", "Prose.")

        rag.load_txt_files(self.tmp.name, self.tmp.name)

        self.assertEqual(self.sources(), ["a.txt"])


class RetrievalQueryTests(RagTestCase):
    """What actually gets embedded, given what came before.

    Pure string assembly, so all of it runs here. This is the fix for the
    most-travelled path in a tutoring chat: a follow-up that means nothing on
    its own used to be embedded verbatim, and the tutor answered it with
    curriculum context drawn from whatever three words happened to be near.
    """

    def test_a_first_message_is_used_as_is(self):
        self.assertEqual(rag.build_retrieval_query("how do I solve for x"), "how do I solve for x")

    def test_a_bare_follow_up_gains_its_topic(self):
        query = rag.build_retrieval_query("why?", ["how do I find the discriminant"])

        self.assertIn("discriminant", query)
        self.assertIn("why?", query)

    def test_the_current_message_comes_last(self):
        query = rag.build_retrieval_query("and the second one?", ["tell me about fractions"])

        self.assertTrue(query.endswith("and the second one?"))

    def test_only_the_most_recent_turns_are_used(self):
        query = rag.build_retrieval_query(
            "why?", ["about photosynthesis", "about fractions", "about the discriminant"]
        )

        self.assertNotIn("photosynthesis", query)
        self.assertIn("discriminant", query)

    def test_context_is_bounded_so_a_real_question_still_dominates(self):
        """Context joined to a follow-up stays within the character bound."""
        query = rag.build_retrieval_query("explain that again", ["x" * 5000])

        self.assertLessEqual(len(query) - len("explain that again"), rag.CONTEXT_CHARS + 1)

    def test_the_tail_of_long_context_is_kept(self):
        """The most recent context is the most relevant."""
        query = rag.build_retrieval_query("why?", ["irrelevant " * 100 + "discriminant"])

        self.assertIn("discriminant", query)

    def test_blank_turns_are_ignored(self):
        self.assertEqual(rag.build_retrieval_query("why?", ["", "   ", None]), "why?")

    def test_an_empty_message_with_context_still_yields_a_query(self):
        self.assertEqual(rag.build_retrieval_query("", ["about fractions"]), "about fractions")

    def test_no_history_and_no_message_is_empty(self):
        self.assertEqual(rag.build_retrieval_query("", []), "")

    def test_short_messages_gain_the_context(self):
        for message in ("why?", "explain that again", "and then"):
            with self.subTest(message=message):
                query = rag.build_retrieval_query(message, ["about the discriminant"])

                self.assertEqual(query, f"about the discriminant {message}")

    def test_three_tokens_get_the_context_and_four_are_searched_alone(self):
        previous = ["about the discriminant"]

        three = rag.build_retrieval_query("what about night", previous)
        four = rag.build_retrieval_query("what about at night", previous)

        self.assertEqual(three, "about the discriminant what about night")
        self.assertEqual(four, "what about at night")

    def test_a_referring_word_anywhere_gets_the_context(self):
        for message in ("Can you show me an EXAMPLE?", "I don't get it",
                        "What is the next step in solving this problem"):
            with self.subTest(message=message):
                query = rag.build_retrieval_query(message, ["about the discriminant"])

                self.assertEqual(query, f"about the discriminant {message}")

    def test_saying_you_are_lost_gets_the_context(self):
        for message in ("I don't understand", "I still do not understand",
                        "I am so confused"):
            with self.subTest(message=message):
                query = rag.build_retrieval_query(message, ["about the discriminant"])

                self.assertEqual(query, f"about the discriminant {message}")

    def test_a_standalone_question_is_searched_alone(self):
        previous = ["how do I find the discriminant"]

        for message in ("what is the capital of France", "what do stomata do"):
            with self.subTest(message=message):
                self.assertEqual(rag.build_retrieval_query(message, previous), message)

    def test_a_standalone_message_is_stripped(self):
        self.assertEqual(
            rag.build_retrieval_query("  what is the capital of France \n", ["about fractions"]),
            "what is the capital of France",
        )

    def test_a_follow_up_keeps_only_the_last_turns_and_characters(self):
        previous = ["about photosynthesis", "y" * 150, "z" * 150]

        query = rag.build_retrieval_query("why?", previous)

        self.assertNotIn("photosynthesis", query)
        self.assertEqual(query, (("y" * 150) + " " + ("z" * 150))[-rag.CONTEXT_CHARS:] + " why?")

    def test_leans_on_earlier_turns(self):
        for message in ("", "   ", "why?", "and the second one?", "what is that",
                        "Explain THESE"):
            with self.subTest(message=message):
                self.assertTrue(rag.leans_on_earlier_turns(message))
        self.assertFalse(rag.leans_on_earlier_turns("what is the capital of France and why"))

    def test_leans_on_earlier_turns_counts_tokens_not_words(self):
        # "don't" is two tokens ("don", "t"), so the first is three tokens and
        # the second is five, with no referring word.
        self.assertTrue(rag.leans_on_earlier_turns("I don't"))
        self.assertFalse(rag.leans_on_earlier_turns("why don't plants sleep"))
        self.assertFalse(rag.leans_on_earlier_turns("what is a fraction"))
        self.assertTrue(rag.leans_on_earlier_turns(None))


class PruneToBestTests(RagTestCase):
    """Relevance judged against the best hit, not against a guessed constant."""

    def test_a_weak_hit_beside_a_strong_one_is_dropped(self):
        pruned = rag.prune_to_best([("a", 0.90), ("b", 0.20)], ratio=0.6)

        self.assertEqual([key for key, _ in pruned], ["a"])

    def test_a_competitive_hit_is_kept(self):
        pruned = rag.prune_to_best([("a", 0.90), ("b", 0.80)], ratio=0.6)

        self.assertEqual([key for key, _ in pruned], ["a", "b"])

    def test_a_hit_exactly_at_the_ratio_is_kept(self):
        pruned = rag.prune_to_best([("a", 1.0), ("b", 0.6)], ratio=0.6)

        self.assertEqual(len(pruned), 2)

    def test_the_threshold_falls_with_the_best_score(self):
        """A hard question keeps its several plausible passages.

        The same 0.30 candidate is dropped beside a confident winner and kept
        when everything is marginal — which is the behaviour a fixed floor
        cannot express.
        """
        self.assertEqual(len(rag.prune_to_best([("a", 0.90), ("b", 0.30)], ratio=0.6)), 1)
        self.assertEqual(len(rag.prune_to_best([("a", 0.40), ("b", 0.30)], ratio=0.6)), 2)

    def test_the_best_hit_always_survives(self):
        self.assertEqual(len(rag.prune_to_best([("a", 0.01)], ratio=0.6)), 1)

    def test_an_empty_list_is_returned_unchanged(self):
        self.assertEqual(rag.prune_to_best([]), [])

    def test_non_positive_scores_are_left_alone(self):
        """A ratio of a negative number does not mean anything."""
        scored = [("a", -0.1), ("b", -0.5)]

        self.assertEqual(rag.prune_to_best(scored, ratio=0.6), scored)


class JsonContentTests(RagTestCase):
    """A JSON record's content must be text, or the record is skipped.

    A list or number used to pass extraction and then raise in
    report_thin_extraction, which escaped the rebuild and failed every new
    session.
    """

    def extract(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "unit.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            return rag._extract_json(path)

    def test_string_content_is_unchanged(self):
        pieces = self.extract({"title": "Unit 1", "content": "para one"})

        self.assertEqual(pieces, [("para one", "/Unit 1", "")])

    def test_a_list_of_strings_is_joined_into_one_piece(self):
        pieces = self.extract({"title": "Unit 1", "content": ["para one", "para two"]})

        self.assertEqual(pieces, [("para one\n\npara two", "/Unit 1", "")])

    def test_a_number_is_skipped_and_logged(self):
        with self.assertLogs("rag", level="WARNING") as logged:
            pieces = self.extract({"title": "Unit 1", "content": 42})

        self.assertEqual(pieces, [])
        self.assertIn("Unit 1", " ".join(logged.output))

    def test_a_list_holding_a_non_string_is_skipped(self):
        with self.assertLogs("rag", level="WARNING"):
            pieces = self.extract({"title": "Unit 1", "content": ["ok", 3]})

        self.assertEqual(pieces, [])

    def test_a_bad_record_does_not_hide_a_good_one(self):
        with self.assertLogs("rag", level="WARNING"):
            pieces = self.extract([
                {"title": "Bad", "content": 42},
                {"title": "Good", "content": "text"},
            ])

        self.assertEqual(pieces, [("text", "/Good", "")])

    def test_whitespace_only_content_is_skipped(self):
        self.assertEqual(self.extract({"title": "T", "content": ["  ", "\n"]}), [])
        self.assertEqual(self.extract({"title": "T", "content": "   "}), [])


class OneBadFileTests(RagTestCase):
    """One file's failure is logged and skipped; the rest of the folder indexes."""

    def setUp(self):
        super().setUp()
        self.added = []
        rag.default_index.add_documents = self.added.extend

    def write(self, folder, name, text):
        with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_a_json_file_with_numeric_content_does_not_stop_the_good_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "a_bad.json", '{"title": "Bad", "content": 42}')
            self.write(tmp, "b_good.txt", "Fractions divide a whole.")

            with self.assertLogs("rag", level="WARNING"):
                rag.default_index.load_files(tmp)

        self.assertEqual(len(self.added), 1)
        self.assertTrue(self.added[0]["source"].endswith("b_good.txt"))

    def test_a_failure_after_extraction_is_logged_and_skipped(self):
        real = rag.report_thin_extraction

        def explode_for_bad(filepath, pieces, *args, **kwargs):
            if os.path.basename(filepath) == "a_bad.txt":
                raise AttributeError("boom")
            return real(filepath, pieces, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "a_bad.txt", "This one raises.")
            self.write(tmp, "b_good.txt", "Fractions divide a whole.")

            with mock.patch.object(rag, "report_thin_extraction",
                                   side_effect=explode_for_bad), \
                    self.assertLogs("rag", level="WARNING") as logged:
                rag.default_index.load_files(tmp)

        message = " ".join(logged.output)
        self.assertIn("a_bad.txt", message)
        self.assertIn("AttributeError", message)
        self.assertIn("boom", message)
        self.assertEqual(len(self.added), 1)
        self.assertTrue(self.added[0]["source"].endswith("b_good.txt"))

    def test_a_failure_while_adding_one_file_leaves_the_others_indexed(self):
        def add(chunks):
            if chunks[0]["source"].endswith("a_bad.txt"):
                raise RuntimeError("embedder failed")
            self.added.extend(chunks)

        rag.default_index.add_documents = add

        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "a_bad.txt", "This one raises.")
            self.write(tmp, "b_good.txt", "Fractions divide a whole.")

            with self.assertLogs("rag", level="WARNING"):
                rag.default_index.load_files(tmp)

        self.assertEqual(len(self.added), 1)

    def test_when_every_file_fails_the_empty_index_is_not_saved(self):
        """A total failure (the embedder will not load) must be retried, not persisted."""
        index = rag.default_index

        def add(_index, chunks):
            raise RuntimeError("embedder failed")

        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "a.txt", "Fractions divide a whole.")
            self.write(tmp, "b.txt", "A numerator sits on top.")
            with mock.patch.object(rag.RagIndex, "add_documents", add), \
                    mock.patch.object(index, "save_index") as save, \
                    self.assertLogs("rag", level="WARNING"):
                with self.assertRaises(RuntimeError):
                    index._rebuild(tmp)

        save.assert_not_called()
        self.assertIsNone(index._loaded_manifest)
        self.assertEqual(index.documents, [])

    def test_a_folder_with_no_supported_files_still_saves_an_empty_index(self):
        index = rag.default_index

        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "notes.unsupported", "Not a curriculum file.")
            with mock.patch.object(index, "save_index") as save:
                index._rebuild(tmp)

        save.assert_called_once()
        self.assertEqual(index.documents, [])

    def test_a_failed_rebuild_leaves_the_index_empty_and_unmarked(self):
        index = rag.default_index
        index.documents = [{"text": "stale", "source": "old.txt"}]
        index.index = object()
        # Index for real, so the failure under test is the save, not an empty load.
        # On the class: the corpus is built in a scratch RagIndex.
        def add(target, chunks):
            target.documents.extend(chunks)

        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "a.txt", "Fractions divide a whole.")
            with mock.patch.object(rag.RagIndex, "add_documents", add), \
                    mock.patch.object(index, "save_index", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    index._rebuild(tmp)

        self.assertEqual(index.documents, [])
        self.assertIsNone(index.index)
        self.assertIsNone(index._loaded_manifest)
        self.assertEqual(index.retrieve("fractions"), [])


class FlooredHybridRetrievalTests(RagTestCase):
    """The cosine floor applies to every passage that comes back.

    The dense leg is stubbed at dense_candidates, the floored list, so these
    run without faiss or an embedder. What is under test is how retrieve
    combines that list with BM25, which is plain Python.
    """

    QUERY = "What is the discriminant"
    FILLER = "What is the history of the Roman Empire and the fall of Rome"

    def setUp(self):
        super().setUp()
        self.index = rag.default_index

    def stub_dense(self, floored):
        patcher = mock.patch.object(rag.RagIndex, "dense_candidates", return_value=floored)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def retrieve(self, query=None, **kwargs):
        return self.index.retrieve(query or self.QUERY, **kwargs)

    def indices(self, results):
        texts = [d["text"] for d in self.index.documents]
        return [texts.index(chunk["text"]) for chunk in results]

    def test_one_relevant_chunk_is_not_padded_out_with_stopword_matches(self):
        self.index.documents = [doc("The discriminant tells you how many roots a quadratic has")] + [
            doc(f"{self.FILLER} {n}", idx=n) for n in range(1, 8)
        ]
        self.stub_dense([(0, 0.8)])

        self.assertEqual(self.indices(self.retrieve()), [0])

    def test_a_sparse_only_hit_never_appears(self):
        """BM25 loves document 1; the embedding never cleared it, so it is out."""
        self.index.documents = [
            doc("Roots of a quadratic come from a formula"),
            doc("The discriminant discriminant discriminant"),
            doc(self.FILLER),
        ]
        self.stub_dense([(0, 0.8)])

        self.assertEqual(self.indices(self.retrieve("discriminant")), [0])

    def test_the_sparse_leg_still_reranks_what_cleared_the_floor(self):
        """Fifth by cosine, first by keyword: the rare term decides."""
        self.index.documents = [doc(f"A passage about topic {n}", idx=n) for n in range(4)] + [
            doc("A passage that mentions the discriminant", idx=4)
        ] + [doc(f"{self.FILLER} {n}", idx=n) for n in range(5, 9)]
        self.stub_dense([(0, 0.90), (1, 0.88), (2, 0.86), (3, 0.84), (4, 0.82)])

        results = self.retrieve("discriminant")

        self.assertEqual(self.indices(results)[0], 4)
        self.assertEqual(sorted(self.indices(results)), [0, 1, 2, 3, 4])

    def test_a_passage_pruned_by_the_relative_cutoff_can_return_on_a_strong_keyword_match(self):
        """It cleared the floor, so an exact-term question may re-admit it."""
        self.index.documents = [
            doc("A passage about fractions"),
            doc("The discriminant of a quadratic", idx=1),
            doc(self.FILLER, idx=2),
        ]
        # 0.5 is under 0.6 * 0.9, so the dense ranking alone would drop it.
        self.assertLess(0.5, 0.9 * rag.RELATIVE_CUTOFF)
        self.stub_dense([(0, 0.9), (1, 0.5)])

        self.assertEqual(sorted(self.indices(self.retrieve("discriminant"))), [0, 1])

    def test_a_pruned_passage_without_a_keyword_match_stays_out(self):
        self.index.documents = [doc("A passage about fractions"), doc("Another about ratios", idx=1)]
        self.stub_dense([(0, 0.9), (1, 0.5)])

        self.assertEqual(self.indices(self.retrieve("discriminant")), [0])

    def test_nothing_clearing_the_floor_returns_nothing(self):
        self.index.documents = [doc("The discriminant tells you how many roots a quadratic has")]
        self.stub_dense([])

        with mock.patch.object(self.index, "get_bm25") as bm25:
            self.assertEqual(self.retrieve("discriminant"), [])

        bm25.assert_not_called()

    def test_the_floor_is_handed_to_the_dense_leg_over_a_wide_pool(self):
        self.index.documents = [doc("The discriminant")]
        stub = self.stub_dense([(0, 0.8)])

        self.retrieve("discriminant", top_k=3, min_score=0.3)

        stub.assert_called_once_with("discriminant", max(3 * rag.CANDIDATE_MULTIPLIER, rag.MIN_CANDIDATES), 0.3)

    def test_the_score_is_the_fused_rank_value_not_a_similarity(self):
        self.index.documents = [doc("The discriminant")]
        self.stub_dense([(0, 0.8)])

        score = self.retrieve("discriminant")[0]["score"]

        self.assertAlmostEqual(score, 2 / (rag.RRF_K + 1))
        self.assertLess(score, rag.MIN_SCORE)

    def test_dense_search_is_the_floored_list_pruned_to_the_best(self):
        stub = self.stub_dense([(0, 0.9), (1, 0.8), (2, 0.5)])

        found = self.index.dense_search("q", 10, 0.4)

        self.assertEqual(found, rag.prune_to_best([(0, 0.9), (1, 0.8), (2, 0.5)], rag.RELATIVE_CUTOFF))
        self.assertEqual(found, [(0, 0.9), (1, 0.8)])
        stub.assert_called_once_with("q", 10, 0.4)


class RebuildThreadingTests(RagTestCase):
    """A rebuild builds aside and swaps; nothing reads or doubles a half-built corpus.

    The build itself is stubbed at the class, because _rebuild fills a scratch
    RagIndex: load_curriculum_folder stands in for the slow embedding, and
    dense_candidates for the vector search. What is under test is the locking.
    """

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.corpus = os.path.join(self.tmp.name, "curriculum")
        os.makedirs(self.corpus)
        # A supported file, so an empty build counts as a failed one.
        with open(os.path.join(self.corpus, "a.txt"), "w", encoding="utf-8") as handle:
            handle.write("Fractions divide a whole.")

        self.index = rag.default_index
        self.index.index_path = os.path.join(self.tmp.name, "i.faiss")
        self.index.docs_path = rag.sidecar_path_for(self.index.index_path)

        self.loads = 0
        self.saved_counts = []
        self.build = self.default_build
        self.stub("is_index_stale", lambda index, *a, **k: True)
        self.stub("_maybe_upgrade_to_ivf", lambda index: None)
        self.stub("save_index", lambda index, manifest=None: self.saved_counts.append(len(index.documents)))
        self.stub("load_curriculum_folder", lambda scratch, path: self.load(scratch))
        self.stub("dense_candidates", self.every_document)

    def stub(self, name, replacement):
        patcher = mock.patch.object(rag.RagIndex, name, replacement)
        patcher.start()
        self.addCleanup(patcher.stop)

    def load(self, scratch):
        self.loads += 1
        self.build(scratch)

    @staticmethod
    def default_build(scratch):
        scratch.documents.extend(doc(f"new topic {n}", idx=n) for n in range(10))

    @staticmethod
    def every_document(index, query, limit, min_score=rag.MIN_SCORE):
        return [(n, 0.9 - 0.001 * n) for n in range(min(limit, len(index.documents)))]

    def in_thread(self, target):
        errors = []

        def run():
            try:
                target()
            except Exception as exc:  # reported by the test, not lost in the thread
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 5)
        return thread, errors

    def test_two_concurrent_loads_build_the_corpus_once(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_build(scratch):
            entered.set()
            release.wait(timeout=5)
            self.default_build(scratch)

        self.build = slow_build
        first, first_errors = self.in_thread(lambda: self.index.ensure_curriculum_loaded(self.corpus))
        self.assertTrue(entered.wait(timeout=5))
        second, second_errors = self.in_thread(lambda: self.index.ensure_curriculum_loaded(self.corpus))
        # Long enough for the second caller to start a second build if it could.
        second.join(timeout=0.3)
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)

        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(first_errors + second_errors, [])
        self.assertEqual(self.loads, 1)
        self.assertEqual(len(self.index.documents), 10)
        self.assertEqual(self.saved_counts, [10])
        self.assertIsNotNone(self.index._loaded_manifest)

    def test_a_search_during_a_rebuild_sees_the_old_corpus_whole_then_the_new_one(self):
        self.index.documents = [doc(f"old topic {n}", idx=n) for n in range(3)]
        halfway = threading.Event()
        release = threading.Event()

        def slow_build(scratch):
            scratch.documents.append(doc("new topic 0"))
            halfway.set()
            release.wait(timeout=5)
            scratch.documents.extend(doc(f"new topic {n}", idx=n) for n in range(1, 4))

        self.build = slow_build
        builder, build_errors = self.in_thread(
            lambda: self.index.ensure_curriculum_loaded(self.corpus)
        )
        self.assertTrue(halfway.wait(timeout=5))

        during = []
        searcher, search_errors = self.in_thread(
            lambda: during.extend(self.index.retrieve("topic", top_k=10))
        )
        searcher.join(timeout=5)
        self.assertFalse(searcher.is_alive(), "a search waited for the rebuild")
        release.set()
        builder.join(timeout=5)

        self.assertEqual(build_errors + search_errors, [])
        self.assertEqual(sorted(chunk["text"] for chunk in during),
                         ["old topic 0", "old topic 1", "old topic 2"])
        after = self.index.retrieve("topic", top_k=10)
        self.assertEqual(sorted(chunk["text"] for chunk in after),
                         [f"new topic {n}" for n in range(4)])

    def test_a_swap_waits_for_a_search_already_in_flight(self):
        """The other half of the swap: a search reads one corpus from start to end.

        The search is paused after it has started; a rebuild finishing in the
        meantime must not replace the corpus under it.
        """
        self.index.documents = [doc(f"old topic {n}", idx=n) for n in range(3)]
        in_search = threading.Event()
        release = threading.Event()

        def paused_search(index, query, limit, min_score=rag.MIN_SCORE):
            in_search.set()
            release.wait(timeout=5)
            return self.every_document(index, query, limit, min_score)

        found = []
        with mock.patch.object(rag.RagIndex, "dense_candidates", paused_search):
            searcher, search_errors = self.in_thread(
                lambda: found.extend(self.index.retrieve("topic", top_k=10))
            )
            self.assertTrue(in_search.wait(timeout=5))
            builder, build_errors = self.in_thread(
                lambda: self.index.ensure_curriculum_loaded(self.corpus)
            )
            # Long enough for the rebuild to swap, if it did not have to wait.
            builder.join(timeout=0.3)
            served_while_searching = len(self.index.documents)
            release.set()
            searcher.join(timeout=5)
            builder.join(timeout=5)

        self.assertFalse(searcher.is_alive() or builder.is_alive())
        self.assertEqual(build_errors + search_errors, [])
        self.assertEqual(served_while_searching, 3)
        self.assertEqual(sorted(chunk["text"] for chunk in found),
                         ["old topic 0", "old topic 1", "old topic 2"])
        self.assertEqual(len(self.index.documents), 10)

    def test_a_failed_rebuild_is_retried_by_the_next_call(self):
        def broken_build(scratch):
            scratch.documents.append(doc("half built"))
            raise RuntimeError("corrupt PDF")

        self.index.documents = [doc("old topic 0")]
        self.build = broken_build
        with self.assertRaises(RuntimeError):
            self.index.ensure_curriculum_loaded(self.corpus)

        # Nothing half-built is served, and the failure is not remembered as done.
        self.assertEqual(self.index.documents, [])
        self.assertIsNone(self.index.index)
        self.assertIsNone(self.index._loaded_manifest)
        self.assertEqual(self.saved_counts, [])

        self.build = self.default_build
        self.index.ensure_curriculum_loaded(self.corpus)

        self.assertEqual(self.loads, 2)
        self.assertEqual(len(self.index.documents), 10)
        self.assertEqual(self.saved_counts, [10])
        self.assertIsNotNone(self.index._loaded_manifest)

    def test_an_unchanged_corpus_is_not_rebuilt_by_a_later_call(self):
        self.index.ensure_curriculum_loaded(self.corpus)
        self.index.ensure_curriculum_loaded(self.corpus)

        self.assertEqual(self.loads, 1)

    def test_invalidate_makes_the_next_call_rebuild(self):
        self.index.ensure_curriculum_loaded(self.corpus)
        self.index.invalidate()
        self.index.ensure_curriculum_loaded(self.corpus)

        self.assertEqual(self.loads, 2)
        self.assertEqual(len(self.index.documents), 10)


# ─────────────────────────────────────────────────────────────────────────────
# Searching only some files, and one index per course
# ─────────────────────────────────────────────────────────────────────────────

def fdoc(text, file, idx=0, source=None):
    return {"text": text, "source": source or file, "chunk_idx": idx, "file": file}


class FileKeyTests(RagTestCase):
    """Every chunk records which file it came from, with "/" separators."""

    def load(self, folder):
        collected = []
        index = rag.RagIndex()
        index.add_documents = collected.extend
        index.load_curriculum_folder(folder)
        return collected

    def test_a_chunk_records_its_file_relative_to_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "baseline", "unit1"))
            with open(os.path.join(tmp, "baseline", "unit1", "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("Fractions divide a whole.")

            chunks = self.load(tmp)

        self.assertEqual({c["file"] for c in chunks}, {"baseline/unit1/a.txt"})

    def test_the_key_uses_forward_slashes_for_a_windows_style_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("Fractions divide a whole.")

            with mock.patch.object(rag, "_rel_source", return_value="sections\\4\\a.txt"):
                chunks = self.load(tmp)

        self.assertEqual({c["file"] for c in chunks}, {"sections/4/a.txt"})
        # The source label is what it always was.
        self.assertEqual({c["source"] for c in chunks}, {"sections\\4\\a.txt"})

    def test_a_json_files_records_share_the_files_key_not_their_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "quiz.json"), "w", encoding="utf-8") as handle:
                json.dump([{"title": "Week 1", "content": "Fractions divide a whole."}], handle)

            chunks = self.load(tmp)

        self.assertTrue(chunks)
        self.assertEqual({c["file"] for c in chunks}, {"quiz.json"})
        self.assertTrue(all(c["source"].startswith("quiz.json/") for c in chunks))


class DisplaySourceTests(RagTestCase):
    """The model sees a file's name, not the folders it is kept in."""

    def label(self, **chunk):
        message = rag.build_rag_system_message([{"text": "Body", "chunk_idx": 0, **chunk}])
        return message.split("[Source: ")[1].split(", chunk")[0]

    def test_folders_are_dropped_with_forward_slashes(self):
        self.assertEqual(
            self.label(source="baseline/ch1.txt", file="baseline/ch1.txt"), "ch1.txt"
        )

    def test_folders_are_dropped_with_backslashes(self):
        self.assertEqual(
            self.label(source="sections\\4\\notes.md", file="sections/4/notes.md"), "notes.md"
        )

    def test_a_json_title_is_kept(self):
        self.assertEqual(
            self.label(source="baseline/quiz.json/Week 1", file="baseline/quiz.json"),
            "quiz.json/Week 1",
        )
        self.assertEqual(
            self.label(source="baseline\\quiz.json/Week 1", file="baseline/quiz.json"),
            "quiz.json/Week 1",
        )

    def test_a_file_at_the_root_is_unchanged(self):
        self.assertEqual(self.label(source="ch1.txt", file="ch1.txt"), "ch1.txt")

    def test_a_chunk_without_a_file_shows_its_source_as_before(self):
        self.assertEqual(self.label(source="unit1/ch1.txt"), "unit1/ch1.txt")

    def test_chunks_are_still_deduplicated_on_source_and_index(self):
        chunk = {"text": "Body", "source": "baseline/a.txt", "file": "baseline/a.txt", "chunk_idx": 1}

        message = rag.build_rag_system_message([chunk, dict(chunk)])

        self.assertEqual(message.count("[Source: a.txt, chunk 1]"), 1)


class RecordingIndex(FakeIndex):
    """A FakeIndex that remembers how many neighbours it was asked for."""

    k = None

    def search(self, vec, k):
        self.k = k
        return super().search(vec, k)


class ExplodingEmbedder:
    def encode(self, *_args, **_kwargs):
        raise AssertionError("the query must not be encoded")


class FileRestrictedRetrievalTests(RagTestCase):
    """allowed_files is applied before the candidate limit and the floor."""

    def install(self, scores):
        rag.default_index.embedder = FakeEmbedder()
        rag.default_index.index = RecordingIndex([scores], [list(range(len(scores)))])
        import sys
        import types

        fake_faiss = types.ModuleType("faiss")
        fake_faiss.normalize_L2 = lambda _v: None
        sys.modules["faiss"] = fake_faiss
        self.addCleanup(sys.modules.pop, "faiss", None)
        return rag.default_index.index

    def files(self, query="q", **kwargs):
        return [chunk["file"] for chunk in rag.retrieve(query, **kwargs)]

    def test_no_restriction_is_the_old_behaviour(self):
        rag.default_index.documents = [fdoc("one", "a.txt"), fdoc("two", "b.txt")]
        self.install([0.9, 0.85])

        self.assertEqual(sorted(self.files()), ["a.txt", "b.txt"])
        self.assertEqual(rag.default_index.index.k, 2)

    def test_the_best_scoring_file_is_never_returned_when_it_is_not_allowed(self):
        rag.default_index.documents = [
            fdoc("forbidden best", "secret.txt"),
            fdoc("allowed second", "ok.txt"),
        ]
        self.install([0.99, 0.9])

        self.assertEqual(self.files(allowed_files={"ok.txt"}), ["ok.txt"])

    def test_disallowed_chunks_do_not_displace_allowed_ones(self):
        """Thirty strong chunks from another file must not fill the candidate pool."""
        rag.default_index.documents = (
            [fdoc(f"secret {n}", "secret.txt", n) for n in range(30)]
            + [fdoc(f"allowed {n}", "ok.txt", n) for n in range(3)]
        )
        index = self.install([0.99] * 30 + [0.9] * 3)

        results = rag.retrieve("q", allowed_files={"ok.txt"})

        self.assertEqual(index.k, 33)   # every vector, not just the pool
        self.assertEqual({c["file"] for c in results}, {"ok.txt"})
        self.assertEqual(len(results), 3)

    def test_the_floor_still_applies_to_what_is_left(self):
        rag.default_index.documents = [fdoc("secret", "secret.txt"), fdoc("weak", "ok.txt")]
        self.install([0.99, rag.MIN_SCORE - 0.1])

        self.assertEqual(self.files(allowed_files={"ok.txt"}), [])

    def test_the_relative_cutoff_is_measured_against_the_best_allowed_chunk(self):
        """A 0.99 chunk that may not be used must not make 0.6 look weak."""
        rag.default_index.documents = [fdoc("secret", "secret.txt"), fdoc("ok", "ok.txt")]
        self.install([0.99, 0.6])

        self.assertEqual(self.files(allowed_files={"ok.txt"}), ["ok.txt"])

    def test_the_sparse_leg_cannot_bring_in_a_disallowed_chunk(self):
        """The secret chunk is the best keyword match and clears the floor too."""
        rag.default_index.documents = [
            fdoc("the discriminant discriminant discriminant", "secret.txt"),
            fdoc("a note on the discriminant of a quadratic", "ok.txt"),
        ]
        self.install([0.9, 0.8])

        self.assertEqual(self.files("discriminant", allowed_files={"ok.txt"}), ["ok.txt"])

    def test_allowed_keyword_matches_are_not_crowded_out_of_the_sparse_pool(self):
        documents = [
            fdoc("discriminant " * 5, "secret.txt", n) for n in range(40)
        ] + [fdoc("the discriminant", "ok.txt")]
        rag.default_index.documents = documents
        self.install([0.9] * 40 + [0.5])

        results = rag.retrieve("discriminant", allowed_files={"ok.txt"})

        self.assertEqual([c["file"] for c in results], ["ok.txt"])

    def test_a_keyword_match_below_other_files_in_the_sparse_ranking_can_still_return(self):
        """The allowed keyword match only gets in through the sparse leg.

        It is pruned from the dense list by the relative cutoff (0.5 against a
        best of 0.9), and 25 stronger keyword matches from another file rank
        above it in BM25. Cutting the sparse list to the pool before the file
        filter would leave nothing of this class's in it.
        """
        rag.default_index.documents = (
            [fdoc("vertex " * 5, "secret.txt", n) for n in range(25)]
            + [fdoc("lorem ipsum dolor sit amet", "other.txt", n) for n in range(30)]
            + [fdoc("an unrelated passage", "a.txt"), fdoc("the vertex", "b.txt")]
        )
        self.install([0.99] * 25 + [0.1] * 30 + [0.9, 0.5])

        files = self.files("vertex", allowed_files={"a.txt", "b.txt"})

        self.assertIn("b.txt", files)
        self.assertNotIn("secret.txt", files)

    def test_an_empty_set_returns_nothing_without_encoding_or_searching(self):
        rag.default_index.documents = [fdoc("one", "a.txt")]
        rag.default_index.embedder = ExplodingEmbedder()
        rag.default_index.index = mock.Mock()

        self.assertEqual(rag.retrieve("q", allowed_files=set()), [])
        self.assertEqual(rag.retrieve("q", allowed_files=frozenset()), [])
        rag.default_index.index.search.assert_not_called()

    def test_any_collection_will_do(self):
        rag.default_index.documents = [fdoc("one", "a.txt"), fdoc("two", "b.txt")]
        self.install([0.9, 0.85])

        self.assertEqual(self.files(allowed_files=["b.txt"]), ["b.txt"])

    def test_chunks_from_an_older_index_without_a_file_are_never_allowed(self):
        rag.default_index.documents = [doc("old chunk")]
        self.install([0.9])

        self.assertEqual(rag.retrieve("q", allowed_files={"a.txt"}), [])


class DotfileTests(RagTestCase):
    """The library writes an upload to ".upload-*.part" before moving it into place."""

    def test_a_temporary_upload_file_does_not_change_the_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("Fractions divide a whole.")
            before = rag.scan_manifest(tmp)

            with open(os.path.join(tmp, ".upload-x.part"), "w", encoding="utf-8") as handle:
                handle.write("half an upload")

            self.assertEqual(rag.scan_manifest(tmp), before)
            self.assertEqual(list(before), ["a.txt"])

    def test_dotfiles_in_subfolders_are_skipped_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "baseline"))
            for name in ("ch1.txt", ".hidden.txt"):
                with open(os.path.join(tmp, "baseline", name), "w", encoding="utf-8") as handle:
                    handle.write("Fractions divide a whole.")

            self.assertEqual(list(rag.scan_manifest(tmp)), ["baseline/ch1.txt"])

    def test_a_dotfile_with_an_indexable_extension_is_not_indexed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("ch1.txt", ".hidden.txt"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write("Fractions divide a whole.")
            collected = []
            index = rag.RagIndex()
            index.add_documents = collected.extend

            index.load_curriculum_folder(tmp)

        self.assertEqual({c["file"] for c in collected}, {"ch1.txt"})


class IsLoadedTests(RagTestCase):
    def test_a_new_index_is_not_loaded(self):
        self.assertFalse(rag.RagIndex().is_loaded())

    def test_an_index_with_a_manifest_is_loaded_even_when_the_corpus_is_empty(self):
        index = rag.RagIndex()
        index._loaded_manifest = {}

        self.assertTrue(index.is_loaded())

    def test_invalidating_a_served_index_does_not_unload_it(self):
        """The old corpus keeps being served while the new one is built."""
        index = rag.RagIndex()
        index.documents = [doc("served")]
        index._loaded_manifest = {"a.txt": [1, 2]}

        index.invalidate()

        self.assertTrue(index.is_loaded())

    def test_an_index_whose_rebuild_failed_is_not_loaded(self):
        index = rag.RagIndex()
        index.documents = []
        index._loaded_manifest = None

        self.assertFalse(index.is_loaded())


class SidecarVersionTests(RagTestCase):
    """Chunks gained a "file", so an index written before that must be rebuilt."""

    def setUp(self):
        super().setUp()
        FakeFaiss().install(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.corpus = os.path.join(self.tmp.name, "corpus")
        os.makedirs(self.corpus)
        rag.default_index.index_path = os.path.join(self.tmp.name, "i.faiss")
        rag.default_index.docs_path = rag.sidecar_path_for(rag.default_index.index_path)
        rag.default_index.curriculum_path = self.corpus
        rag.default_index.documents = [fdoc("body", "a.txt")]
        rag.default_index.index = CountingIndex(1)

    def downgrade(self, version):
        with open(rag.default_index.docs_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        payload["version"] = version
        with open(rag.default_index.docs_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def test_the_version_is_three(self):
        self.assertEqual(rag.SIDECAR_VERSION, 3)

    def test_a_version_two_sidecar_is_rejected(self):
        rag.save_index()
        self.downgrade(2)

        with self.assertRaises(rag.IndexUnusable):
            rag.load_index()

    def test_a_version_two_sidecar_makes_the_corpus_stale_so_it_is_rebuilt(self):
        rag.save_index(rag.scan_manifest(self.corpus))
        self.assertFalse(rag.is_index_stale(self.corpus))

        self.downgrade(2)

        self.assertTrue(rag.is_index_stale(self.corpus))

    def test_saving_creates_a_missing_index_directory(self):
        nested = os.path.join(self.tmp.name, "rag_indexes", "deeper")
        rag.default_index.index_path = os.path.join(nested, "course_1.faiss")
        rag.default_index.docs_path = rag.sidecar_path_for(rag.default_index.index_path)

        rag.save_index()

        self.assertTrue(os.path.isfile(os.path.join(nested, "course_1_docs.json")))


class CourseIndexRegistryTests(RagTestCase):
    def setUp(self):
        super().setUp()
        rag._COURSE_INDEXES.clear()
        self.addCleanup(rag._COURSE_INDEXES.clear)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "rag_indexes")

    def test_the_same_key_gives_the_same_index(self):
        first = rag.course_index(5, "/corpus/5", self.dir)

        self.assertIs(rag.course_index(5, "/corpus/5", self.dir), first)

    def test_different_keys_give_separate_indexes(self):
        one = rag.course_index(1, "/corpus/1", self.dir)
        two = rag.course_index(2, "/corpus/2", self.dir)

        self.assertIsNot(one, two)
        self.assertEqual(one.curriculum_path, "/corpus/1")
        self.assertEqual(two.curriculum_path, "/corpus/2")

    def test_each_index_is_persisted_under_the_directory_by_key(self):
        index = rag.course_index(5, "/corpus/5", self.dir)

        self.assertEqual(index.index_path, os.path.join(self.dir, "course_5.faiss"))
        self.assertEqual(index.docs_path, os.path.join(self.dir, "course_5_docs.json"))

    def test_the_registry_is_safe_to_hit_from_many_threads(self):
        found = []
        threads = [
            threading.Thread(target=lambda: found.append(rag.course_index(9, "/c", self.dir)))
            for _ in range(20)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len({id(index) for index in found}), 1)

    def test_dropping_forgets_the_index_and_deletes_its_files(self):
        index = rag.course_index(5, "/corpus/5", self.dir)
        os.makedirs(self.dir)
        for path in (index.index_path, index.docs_path):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")

        rag.drop_course_index(5, self.dir)

        self.assertFalse(os.path.exists(index.index_path))
        self.assertFalse(os.path.exists(index.docs_path))
        self.assertIsNot(rag.course_index(5, "/corpus/5", self.dir), index)

    def test_dropping_leaves_other_courses_alone(self):
        other = rag.course_index(6, "/corpus/6", self.dir)
        os.makedirs(self.dir)
        with open(other.index_path, "w", encoding="utf-8") as handle:
            handle.write("x")

        rag.drop_course_index(5, self.dir)

        self.assertTrue(os.path.exists(other.index_path))
        self.assertIs(rag.course_index(6, "/corpus/6", self.dir), other)

    def test_dropping_an_unknown_course_with_no_files_is_fine(self):
        rag.drop_course_index(404, self.dir)
