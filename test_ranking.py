#!/usr/bin/env python3
"""Ranking of archive, logs and inbox, on a fake index. Run: python test_ranking.py"""
import tempfile
import unittest

import numpy as np

from server import DEMOTE_BY, SmartConnectionsDatabase

VALID, ARCHIVED, LOG = "03-Resources/a.md", "04-Archive/a.md", "00-Logs/Daily/2026-01-01.md"


def at(similarity):
    """Unit vector with this cosine similarity to the query (1, 0)."""
    return np.array([similarity, (1 - similarity ** 2) ** 0.5])


class FakeModel:
    def encode(self, text):
        return np.array([1.0, 0.0])


def database(kind, **similarities):
    db = SmartConnectionsDatabase(tempfile.gettempdir())
    db.load_embeddings = lambda: None
    db.ensure_model_loaded = lambda: None
    db.model = FakeModel()
    db._item_text = lambda item: ""
    db.embeddings_cache = {f"{kind}:{p}": {"path": p, "vector": at(s)} for p, s in similarities["notes"].items()}
    return db


class Ranking(unittest.TestCase):
    def paths(self, results):
        return [r["path"] for r in results]

    def test_a_slightly_better_archived_version_ranks_below_the_valid_note(self):
        notes = {ARCHIVED: 0.90, LOG: 0.89, VALID: 0.87}
        self.assertEqual(self.paths(database("smart_sources", notes=notes).semantic_search("q")), [VALID, ARCHIVED, LOG])
        self.assertEqual(self.paths(database("smart_blocks", notes=notes).get_context_blocks("q")), [VALID, ARCHIVED, LOG])
        db = database("smart_sources", notes={**notes, "query.md": 1.0})
        self.assertEqual(self.paths(db.find_related("query.md")), [VALID, ARCHIVED, LOG])

    def test_a_clearly_better_archived_note_stays_on_top(self):
        notes = {ARCHIVED: 0.87 + DEMOTE_BY + 0.02, VALID: 0.87}
        self.assertEqual(self.paths(database("smart_sources", notes=notes).semantic_search("q")), [ARCHIVED, VALID])

    def test_reported_similarity_and_threshold_do_not_change(self):
        db = database("smart_sources", notes={ARCHIVED: 0.52, VALID: 0.48})
        hits = db.semantic_search("q", min_similarity=0.5)
        self.assertEqual(self.paths(hits), [ARCHIVED])
        self.assertAlmostEqual(hits[0]["similarity"], 0.52)


if __name__ == "__main__":
    unittest.main()
